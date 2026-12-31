from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.models import Document, DocumentChunk
from app.errors import AppError, DocumentParseError
from app.schemas.parsing import ParsedDocument
from app.services.ingestion.chunker import chunk_document
from app.services.ingestion.file_validator import ensure_path_within_dir
from app.services.ingestion.ocr_router import OCRProvider, create_ocr_provider
from app.services.ingestion.office_parser import parse_docx, parse_xlsx
from app.services.ingestion.pdf_parser import parse_pdf, sanitize_control_chars

logger = logging.getLogger(__name__)

PostParseHook = Callable[[uuid.UUID], Awaitable[None]]


class IngestionPipeline:
    """
    M1 异步入库状态机：
    PENDING -> PARSING -> PARSED（失败转 FAILED）
    预留 post_parse_hook 供 M2 承接 PARSED -> EXTRACTING -> NEEDS_REVIEW / INDEXED。
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings | None = None,
        ocr_provider: OCRProvider | None = None,
        post_parse_hook: PostParseHook | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._ocr_provider = ocr_provider or create_ocr_provider(self._settings)
        self._post_parse_hook = post_parse_hook
        self._semaphore = asyncio.Semaphore(self._settings.ingestion_max_concurrency)

    def set_post_parse_hook(self, hook: PostParseHook | None) -> None:
        self._post_parse_hook = hook

    async def process_document(self, doc_id: uuid.UUID) -> None:
        """受并发信号量保护的后台文档解析与原子入库入口。"""
        async with self._semaphore:
            doc_info = await self._mark_parsing(doc_id)
            if doc_info is None:
                return

            file_name, file_type, storage_path_str, doc_category = doc_info
            try:
                safe_path = ensure_path_within_dir(
                    Path(storage_path_str),
                    self._settings.resolved_upload_dir,
                )
                parsed = await self._parse_by_type(
                    safe_path,
                    file_type,
                    doc_category=doc_category,
                )
                chunk_drafts = await asyncio.to_thread(
                    chunk_document,
                    parsed,
                    file_name,
                    settings=self._settings,
                )

                # 单一数据库事务内原子提交 document_chunks 写入与 documents.status -> PARSED
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        delete(DocumentChunk).where(DocumentChunk.doc_id == doc_id)
                    )
                    for draft in chunk_drafts:
                        clean_section = sanitize_control_chars(draft.section_title)
                        clean_prefix = sanitize_control_chars(draft.context_prefix)
                        clean_content = sanitize_control_chars(draft.content)
                        clean_group = (
                            sanitize_control_chars(draft.table_group_id)
                            if draft.table_group_id is not None
                            else None
                        )
                        session.add(
                            DocumentChunk(
                                doc_id=doc_id,
                                chunk_index=draft.chunk_index,
                                section_title=clean_section,
                                chunk_type=draft.chunk_type,
                                context_prefix=clean_prefix,
                                content=clean_content,
                                page_num=draft.page_num,
                                bbox=[b.to_dict() for b in draft.bbox],
                                ocr_confidence=draft.ocr_confidence,
                                table_group_id=clean_group,
                            )
                        )
                    await session.execute(
                        update(Document)
                        .where(Document.id == doc_id)
                        .values(
                            status="PARSED",
                            page_count=parsed.page_count,
                            is_scanned=parsed.is_scanned,
                            error_message=None,
                            updated_at=func.now(),
                        )
                    )
            except Exception as exc:
                safe_error = self._sanitize_error_message(exc)
                logger.warning("Document %s ingestion failed: %s", doc_id, safe_error)
                await self._mark_failed(doc_id, safe_error)
                return

            if self._post_parse_hook is not None:
                try:
                    await self._post_parse_hook(doc_id)
                except Exception:
                    logger.exception("Post-parse hook failed for document %s", doc_id)

    async def _mark_parsing(
        self, doc_id: uuid.UUID
    ) -> tuple[str, str, str, str] | None:
        async with self._session_factory() as session, session.begin():
            result = await session.execute(select(Document).where(Document.id == doc_id))
            doc = result.scalar_one_or_none()
            if doc is None:
                return None
            doc.status = "PARSING"
            doc.error_message = None
            doc.updated_at = func.now()  # type: ignore[assignment]
            return doc.file_name, doc.file_type, doc.storage_path, doc.doc_category

    async def _mark_failed(self, doc_id: uuid.UUID, error_message: str) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(
                update(Document)
                .where(Document.id == doc_id)
                .values(
                    status="FAILED",
                    error_message=error_message[:500],
                    updated_at=func.now(),
                )
            )

    async def _parse_by_type(
        self,
        file_path: Path,
        file_type: str,
        *,
        doc_category: str | None = None,
    ) -> ParsedDocument:
        if file_type == "pdf":
            return await parse_pdf(
                file_path,
                ocr_provider=self._ocr_provider,
                settings=self._settings,
                doc_category=doc_category,
            )
        if file_type == "docx":
            return await asyncio.to_thread(parse_docx, file_path)
        if file_type == "xlsx":
            return await asyncio.to_thread(
                parse_xlsx,
                file_path,
                max_rows_per_sheet=self._settings.excel_max_rows_per_sheet,
                max_cols_per_sheet=self._settings.excel_max_cols_per_sheet,
            )
        raise DocumentParseError(f"不支持的文件类型：{file_type}")

    @staticmethod
    def _sanitize_error_message(exc: Exception) -> str:
        if isinstance(exc, AppError):
            return exc.message
        return "文档解析与切片处理失败，请检查文档格式完整性"
