from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.models import Document, DocumentChunk
from app.db.session import get_db_session
from app.errors import ConflictError, NotFoundError, ValidationFailedError
from app.schemas.chat import DocumentDeleteResponse, DocumentIndexResponse
from app.schemas.documents import (
    DocCategory,
    DocStatus,
    DocumentChunkResponse,
    DocumentChunksListResponse,
    DocumentListResponse,
    DocumentRetryResponse,
    DocumentSummary,
    DocumentUploadResponse,
)
from app.services.demo_guard import enforce_upload_limits, forbid_public_delete
from app.services.ingestion.file_validator import (
    build_safe_storage_path,
    ensure_path_within_dir,
    validate_upload_bytes,
)
from app.services.ingestion.pdf_parser import render_pdf_page_png
from app.services.ingestion.pipeline import IngestionPipeline
from app.services.retrieval.index_manager import IndexManager

router = APIRouter(prefix="/documents", tags=["documents"])


def _get_pipeline(request: Request) -> IngestionPipeline:
    return request.app.state.ingestion_pipeline


def _get_index_manager(request: Request) -> IndexManager:
    return request.app.state.index_manager


def _get_app_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


@router.post(
    "/upload",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(enforce_upload_limits)],
)
async def upload_document(
    request: Request,
    background_tasks: BackgroundTasks,
    file: Annotated[UploadFile, File(...)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    doc_category: Annotated[DocCategory, Form()] = "other",
) -> JSONResponse:
    settings = _get_app_settings(request)
    pipeline = _get_pipeline(request)

    content = await file.read()
    validated = validate_upload_bytes(
        file.filename,
        content,
        max_size_bytes=settings.max_upload_size_bytes,
    )

    existing_stmt = select(Document).where(Document.file_hash == validated.file_hash)
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()

    if existing is not None and existing.status != "FAILED":
        payload = DocumentUploadResponse(
            doc_id=existing.id,
            file_name=existing.file_name,
            file_type=existing.file_type,  # type: ignore[arg-type]
            file_hash=existing.file_hash,
            doc_category=existing.doc_category,  # type: ignore[arg-type]
            status=existing.status,  # type: ignore[arg-type]
            deduplicated=True,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=payload.model_dump(mode="json"))

    if existing is not None and existing.status == "FAILED":
        storage_path = build_safe_storage_path(
            settings.resolved_upload_dir, existing.id, validated.file_type
        )
        await asyncio.to_thread(storage_path.write_bytes, validated.content)
        existing.file_name = validated.display_name
        existing.doc_category = doc_category
        existing.storage_path = str(storage_path)
        existing.status = "PENDING"
        existing.error_message = None
        existing.version += 1
        existing.updated_at = func.now()  # type: ignore[assignment]
        await session.commit()
        background_tasks.add_task(pipeline.process_document, existing.id)
        payload = DocumentUploadResponse(
            doc_id=existing.id,
            file_name=existing.file_name,
            file_type=existing.file_type,  # type: ignore[arg-type]
            file_hash=existing.file_hash,
            doc_category=existing.doc_category,  # type: ignore[arg-type]
            status="PENDING",
            deduplicated=False,
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED, content=payload.model_dump(mode="json")
        )

    doc_id = uuid.uuid4()
    storage_path = build_safe_storage_path(
        settings.resolved_upload_dir, doc_id, validated.file_type
    )
    await asyncio.to_thread(storage_path.write_bytes, validated.content)

    new_doc = Document(
        id=doc_id,
        file_name=validated.display_name,
        file_type=validated.file_type,
        file_hash=validated.file_hash,
        doc_category=doc_category,
        file_size_bytes=validated.file_size_bytes,
        page_count=0,
        is_scanned=False,
        status="PENDING",
        error_message=None,
        storage_path=str(storage_path),
        version=1,
    )
    session.add(new_doc)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if storage_path.exists():
            storage_path.unlink(missing_ok=True)
        existing_after = (await session.execute(existing_stmt)).scalar_one()
        payload = DocumentUploadResponse(
            doc_id=existing_after.id,
            file_name=existing_after.file_name,
            file_type=existing_after.file_type,  # type: ignore[arg-type]
            file_hash=existing_after.file_hash,
            doc_category=existing_after.doc_category,  # type: ignore[arg-type]
            status=existing_after.status,  # type: ignore[arg-type]
            deduplicated=True,
        )
        return JSONResponse(status_code=status.HTTP_200_OK, content=payload.model_dump(mode="json"))

    background_tasks.add_task(pipeline.process_document, doc_id)
    payload = DocumentUploadResponse(
        doc_id=doc_id,
        file_name=new_doc.file_name,
        file_type=new_doc.file_type,  # type: ignore[arg-type]
        file_hash=new_doc.file_hash,
        doc_category=new_doc.doc_category,  # type: ignore[arg-type]
        status="PENDING",
        deduplicated=False,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED, content=payload.model_dump(mode="json")
    )


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    doc_status: Annotated[DocStatus | None, Query(alias="status")] = None,
    doc_category: Annotated[DocCategory | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DocumentListResponse:
    filters = []
    if doc_status is not None:
        filters.append(Document.status == doc_status)
    if doc_category is not None:
        filters.append(Document.doc_category == doc_category)

    total_stmt = select(func.count(Document.id)).where(*filters)
    total = int((await session.execute(total_stmt)).scalar_one())

    chunk_counts_sq = (
        select(DocumentChunk.doc_id, func.count(DocumentChunk.id).label("chunk_count"))
        .group_by(DocumentChunk.doc_id)
        .subquery()
    )

    items_stmt = (
        select(Document, func.coalesce(chunk_counts_sq.c.chunk_count, 0).label("chunk_count"))
        .outerjoin(chunk_counts_sq, Document.id == chunk_counts_sq.c.doc_id)
        .where(*filters)
        .order_by(Document.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(items_stmt)).all()
    items = [
        DocumentSummary(
            id=doc.id,
            file_name=doc.file_name,
            file_type=doc.file_type,  # type: ignore[arg-type]
            file_hash=doc.file_hash,
            doc_category=doc.doc_category,  # type: ignore[arg-type]
            file_size_bytes=doc.file_size_bytes,
            page_count=doc.page_count,
            is_scanned=doc.is_scanned,
            status=doc.status,  # type: ignore[arg-type]
            error_message=doc.error_message,
            version=doc.version,
            chunk_count=int(chunk_count),
            created_at=doc.created_at,
            updated_at=doc.updated_at,
        )
        for doc, chunk_count in rows
    ]
    return DocumentListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/{doc_id}", response_model=DocumentSummary)
async def get_document(
    doc_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentSummary:
    result = await session.execute(select(Document).where(Document.id == doc_id))
    doc = result.scalar_one_or_none()
    if doc is None:
        raise NotFoundError(f"文档不存在：{doc_id}")

    chunk_count = int(
        (
            await session.execute(
                select(func.count(DocumentChunk.id)).where(DocumentChunk.doc_id == doc_id)
            )
        ).scalar_one()
    )
    return DocumentSummary(
        id=doc.id,
        file_name=doc.file_name,
        file_type=doc.file_type,  # type: ignore[arg-type]
        file_hash=doc.file_hash,
        doc_category=doc.doc_category,  # type: ignore[arg-type]
        file_size_bytes=doc.file_size_bytes,
        page_count=doc.page_count,
        is_scanned=doc.is_scanned,
        status=doc.status,  # type: ignore[arg-type]
        error_message=doc.error_message,
        version=doc.version,
        chunk_count=chunk_count,
        created_at=doc.created_at,
        updated_at=doc.updated_at,
    )


@router.get("/{doc_id}/chunks", response_model=DocumentChunksListResponse)
async def get_document_chunks(
    doc_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentChunksListResponse:
    exists = (
        await session.execute(select(Document.id).where(Document.id == doc_id))
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError(f"文档不存在：{doc_id}")

    rows = (
        await session.execute(
            select(DocumentChunk)
            .where(DocumentChunk.doc_id == doc_id)
            .order_by(DocumentChunk.chunk_index.asc())
        )
    ).scalars().all()

    items = [DocumentChunkResponse.model_validate(row) for row in rows]
    return DocumentChunksListResponse(doc_id=doc_id, total=len(items), items=items)


@router.post(
    "/{doc_id}/retry",
    response_model=DocumentRetryResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(enforce_upload_limits)],
)
async def retry_document(
    doc_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> DocumentRetryResponse:
    pipeline = _get_pipeline(request)
    result = await session.execute(select(Document).where(Document.id == doc_id))
    doc = result.scalar_one_or_none()
    if doc is None:
        raise NotFoundError(f"文档不存在：{doc_id}")

    if doc.status != "FAILED":
        raise ConflictError(
            f"当前文档状态为 {doc.status}，仅允许对 FAILED 状态文档触发重试"
        )

    doc.status = "PENDING"
    doc.error_message = None
    doc.version += 1
    doc.updated_at = func.now()  # type: ignore[assignment]
    await session.commit()

    background_tasks.add_task(pipeline.process_document, doc_id)
    return DocumentRetryResponse(doc_id=doc.id, status="PENDING", version=doc.version)


@router.get("/{doc_id}/pages/{page_num}/image")
async def get_document_page_image(
    doc_id: uuid.UUID,
    page_num: int,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    if page_num < 1:
        raise ValidationFailedError("页码必须为大于等于 1 的整数")

    settings = _get_app_settings(request)
    result = await session.execute(select(Document).where(Document.id == doc_id))
    doc = result.scalar_one_or_none()
    if doc is None:
        raise NotFoundError(f"文档不存在：{doc_id}")

    if doc.file_type != "pdf":
        raise ValidationFailedError("仅 PDF 文档支持页面图像渲染")

    safe_path = ensure_path_within_dir(Path(doc.storage_path), settings.resolved_upload_dir)
    if not safe_path.exists():
        raise NotFoundError("文档原始文件不存在")

    png_bytes = await asyncio.to_thread(
        render_pdf_page_png,
        safe_path,
        page_num,
        dpi=settings.pdf_render_dpi,
    )
    return Response(content=png_bytes, media_type="image/png")


@router.post(
    "/{doc_id}/index",
    response_model=DocumentIndexResponse,
    dependencies=[Depends(enforce_upload_limits)],
)
async def index_document(
    doc_id: uuid.UUID,
    request: Request,
) -> DocumentIndexResponse:
    manager = _get_index_manager(request)
    return await manager.index_document(doc_id)


@router.delete(
    "/{doc_id}",
    response_model=DocumentDeleteResponse,
    dependencies=[Depends(forbid_public_delete)],
)
async def delete_document(
    doc_id: uuid.UUID,
    request: Request,
) -> DocumentDeleteResponse:
    manager = _get_index_manager(request)
    return await manager.delete_document(doc_id)
