from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import chromadb
import jieba
from rank_bm25 import BM25Okapi
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.models import (
    AuditLog,
    ContractLedger,
    Document,
    DocumentChunk,
    FinancialMetricsLedger,
)
from app.errors import ConflictError, NotFoundError, RetrievalError
from app.schemas.chat import DocumentDeleteResponse, DocumentIndexResponse
from app.services.ingestion.file_validator import ensure_path_within_dir
from app.services.retrieval.clients import EmbeddingProvider, OpenAIEmbeddingClient

logger = logging.getLogger(__name__)

# 关闭 jieba 启动调试噪声
jieba.setLogLevel(logging.WARNING)

_STRUCTURED_CODE_RE = re.compile(
    r"[A-Za-z0-9]+(?:[.\-_/][A-Za-z0-9]+)+|\d+(?:,\d{3})+(?:\.\d+)?|\d+\.\d+%?|\d+%"
)
_PURE_PUNCT_RE = re.compile(r"^[\s\W_]+$", re.UNICODE)
_APPROVED_REVIEW_STATUSES = frozenset({"AUTO_APPROVED", "MANUALLY_APPROVED"})
_INDEXABLE_DOC_STATUSES = frozenset({"EXTRACTED", "INDEXED"})


def build_retrieval_text(context_prefix: str, content: str) -> str:
    """
    检索文本严格拼接 context_prefix + '\\n' + content，
    使文件名、章节标题与页码参与语义和词法召回。
    """
    prefix = (context_prefix or "").strip()
    body = (content or "").strip()
    if prefix:
        return f"{prefix}\n{body}"
    return body


def tokenize_for_bm25(text: str) -> list[str]:
    """
    BM25 中英文与结构化编码分词：
    - 保留精确条款号（如 4.2、4.2.1）、合同编号（HT-2026-001）、百分比与金额数字（去千分位）；
    - 结合 jieba 搜索引擎模式切分中文词汇。
    """
    if not text or not text.strip():
        return []

    tokens: list[str] = []
    # 1. 提取并保留结构化编号、小数条款号、千分位金额（避免被 jieba 拆碎）
    for match in _STRUCTURED_CODE_RE.finditer(text):
        raw = match.group(0).strip().lower()
        if not raw:
            continue
        tokens.append(raw)
        no_comma = raw.replace(",", "")
        if no_comma != raw:
            tokens.append(no_comma)

    # 2. jieba 搜索引擎模式切词
    for tok in jieba.lcut_for_search(text):
        cleaned = tok.strip().lower()
        if not cleaned or _PURE_PUNCT_RE.match(cleaned):
            continue
        tokens.append(cleaned)

    return tokens


@dataclass(slots=True)
class BM25ChunkRecord:
    chunk_id: uuid.UUID
    doc_id: uuid.UUID
    file_name: str
    doc_category: str
    chunk_type: str
    page_num: int
    section_title: str
    context_prefix: str
    content: str
    bbox: list[dict[str, Any]]
    tokens: list[str]


class BM25MemoryIndex:
    """受 asyncio.Lock 保护的内存 BM25 词法索引，只存 INDEXED 文档切片。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records_by_chunk: dict[uuid.UUID, BM25ChunkRecord] = {}
        self._ordered_records: list[BM25ChunkRecord] = []
        self._bm25: BM25Okapi | None = None

    def _rebuild_unlocked(self) -> None:
        self._ordered_records = list(self._records_by_chunk.values())
        if not self._ordered_records:
            self._bm25 = None
            return
        corpus = [rec.tokens for rec in self._ordered_records]
        self._bm25 = BM25Okapi(corpus)

    async def replace_all(self, records: list[BM25ChunkRecord]) -> None:
        async with self._lock:
            self._records_by_chunk = {r.chunk_id: r for r in records}
            self._rebuild_unlocked()

    async def upsert_doc_records(
        self, doc_id: uuid.UUID, records: list[BM25ChunkRecord]
    ) -> None:
        async with self._lock:
            self._records_by_chunk = {
                cid: rec
                for cid, rec in self._records_by_chunk.items()
                if rec.doc_id != doc_id
            }
            for rec in records:
                self._records_by_chunk[rec.chunk_id] = rec
            self._rebuild_unlocked()

    async def remove_doc(self, doc_id: uuid.UUID) -> int:
        async with self._lock:
            before = len(self._records_by_chunk)
            self._records_by_chunk = {
                cid: rec
                for cid, rec in self._records_by_chunk.items()
                if rec.doc_id != doc_id
            }
            removed = before - len(self._records_by_chunk)
            self._rebuild_unlocked()
            return removed

    async def count(self) -> int:
        async with self._lock:
            return len(self._ordered_records)

    async def get_records_map(
        self,
        *,
        doc_ids: set[uuid.UUID] | None = None,
        doc_category: str | None = None,
    ) -> dict[uuid.UUID, BM25ChunkRecord]:
        async with self._lock:
            result: dict[uuid.UUID, BM25ChunkRecord] = {}
            for cid, rec in self._records_by_chunk.items():
                if doc_ids is not None and rec.doc_id not in doc_ids:
                    continue
                if doc_category is not None and rec.doc_category != doc_category:
                    continue
                result[cid] = rec
            return result

    async def search(
        self,
        query: str,
        *,
        top_k: int = 15,
        doc_ids: set[uuid.UUID] | None = None,
        doc_category: str | None = None,
    ) -> list[tuple[BM25ChunkRecord, float]]:
        query_tokens = tokenize_for_bm25(query)
        if not query_tokens or top_k <= 0:
            return []

        async with self._lock:
            if not self._ordered_records or self._bm25 is None:
                return []

            scores = self._bm25.get_scores(query_tokens)
            query_token_set = set(query_tokens)
            tiny_corpus = len(self._ordered_records) <= 2

            scored: list[tuple[BM25ChunkRecord, float]] = []
            for rec, raw_score in zip(self._ordered_records, scores, strict=True):
                if doc_ids is not None and rec.doc_id not in doc_ids:
                    continue
                if doc_category is not None and rec.doc_category != doc_category:
                    continue
                score = float(raw_score)
                # 极小语料（1~2 块）下 BM25Okapi IDF 可能退化为 0，仅在确有词面重合时给正分
                if score <= 0.0 and tiny_corpus:
                    overlap = len(query_token_set.intersection(rec.tokens))
                    if overlap > 0:
                        score = overlap / max(1, len(query_token_set))
                # 严格过滤 0 分无关块，不强行凑进融合池
                if score > 0.0:
                    scored.append((rec, score))

            scored.sort(key=lambda item: item[1], reverse=True)
            return scored[:top_k]


def _fmt_val(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def build_contract_summary_text(doc: Document, ledger: ContractLedger) -> str:
    lines = [
        f"结构化合同台账摘要（复核状态：{ledger.review_status}）",
        f"源文档：{doc.file_name}",
    ]
    fields = [
        ("合同编号", ledger.contract_no),
        ("合同名称", ledger.contract_name),
        ("甲方", ledger.party_a),
        ("乙方", ledger.party_b),
        ("合同金额", f"{_fmt_val(ledger.contract_amount)} {ledger.currency or 'CNY'}".strip()
         if ledger.contract_amount is not None else None),
        ("增值税税率", _fmt_val(ledger.tax_rate) if ledger.tax_rate is not None else None),
        ("生效日期", _fmt_val(ledger.start_date) if ledger.start_date is not None else None),
        ("到期日期", _fmt_val(ledger.end_date) if ledger.end_date is not None else None),
        ("付款条款", ledger.payment_terms),
    ]
    for label, val in fields:
        if val:
            lines.append(f"{label}：{val}")
    return "\n".join(lines)


def build_report_summary_text(
    doc: Document, metrics: list[FinancialMetricsLedger]
) -> str:
    lines = [
        f"结构化财务指标台账摘要（共 {len(metrics)} 项已核准指标）",
        f"源文档：{doc.file_name}",
        "| 报告主体 | 会计期间 | 指标名称 | 标准化数值 | 单位 | 复核状态 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for m in metrics:
        lines.append(
            f"| {m.entity_name} | {m.fiscal_period} | {m.metric_name} "
            f"| {_fmt_val(m.metric_value)} | {m.metric_unit or 'CNY'} | {m.review_status} |"
        )
    return "\n".join(lines)


class IndexManager:
    """
    三方存储一致性与热同步管理器：
    - PostgreSQL document_chunks 为唯一事实源；
    - ChromaDB 本地持久化向量库；
    - BM25MemoryIndex（rank_bm25 + jieba）内存词法索引。
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings | None = None,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._embedding_provider = embedding_provider or OpenAIEmbeddingClient.from_settings(
            self._settings
        )
        self._bm25 = BM25MemoryIndex()
        self._chroma_client: Any = None
        self._chroma_collection: Any = None
        self._index_lock = asyncio.Lock()

    @property
    def bm25_index(self) -> BM25MemoryIndex:
        return self._bm25

    def _get_collection(self):
        if self._chroma_collection is None:
            persist_dir = self._settings.resolved_chroma_dir
            persist_dir.mkdir(parents=True, exist_ok=True)
            self._chroma_client = chromadb.PersistentClient(path=str(persist_dir))
            self._chroma_collection = self._chroma_client.get_or_create_collection(
                name=self._settings.chroma_collection_name,
                metadata={"hnsw:space": "cosine"},
            )
        return self._chroma_collection

    async def chroma_count(self) -> int:
        collection = self._get_collection()
        return int(await asyncio.to_thread(collection.count))

    async def query_chroma(
        self,
        *,
        query_vector: list[float],
        top_k: int,
        doc_ids: set[uuid.UUID] | None = None,
        doc_category: str | None = None,
    ) -> list[tuple[uuid.UUID, float]]:
        collection = self._get_collection()
        total_in_chroma = int(await asyncio.to_thread(collection.count))
        if total_in_chroma == 0 or top_k <= 0:
            return []

        where_conditions: list[dict[str, Any]] = []
        if doc_ids is not None:
            id_strs = [str(d) for d in doc_ids]
            if not id_strs:
                return []
            if len(id_strs) == 1:
                where_conditions.append({"doc_id": id_strs[0]})
            else:
                where_conditions.append({"doc_id": {"$in": id_strs}})
        if doc_category is not None:
            where_conditions.append({"doc_category": doc_category})

        where_filter: dict[str, Any] | None = None
        if len(where_conditions) == 1:
            where_filter = where_conditions[0]
        elif len(where_conditions) > 1:
            where_filter = {"$and": where_conditions}

        n_results = min(top_k, total_in_chroma)

        def _run_query() -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                "query_embeddings": [query_vector],
                "n_results": n_results,
                "include": ["distances", "metadatas"],
            }
            if where_filter is not None:
                kwargs["where"] = where_filter
            return collection.query(**kwargs)

        raw = await asyncio.to_thread(_run_query)
        ids_outer = raw.get("ids") or [[]]
        dists_outer = raw.get("distances") or [[]]
        ids = ids_outer[0] if ids_outer else []
        dists = dists_outer[0] if dists_outer else []

        hits: list[tuple[uuid.UUID, float]] = []
        for raw_id, dist in zip(ids, dists, strict=False):
            try:
                cid = uuid.UUID(str(raw_id))
            except ValueError:
                continue
            # Chroma cosine space 返回 distance = 1 - cosine_similarity
            sim = max(0.0, 1.0 - float(dist))
            hits.append((cid, sim))
        return hits

    async def startup_load_bm25(self) -> int:
        """启动时从 PostgreSQL 加载全部 status='INDEXED' 文档切片构建内存 BM25。"""
        async with self._session_factory() as session:
            stmt = (
                select(DocumentChunk, Document.file_name, Document.doc_category)
                .join(Document, DocumentChunk.doc_id == Document.id)
                .where(Document.status == "INDEXED")
                .order_by(DocumentChunk.doc_id.asc(), DocumentChunk.chunk_index.asc())
            )
            rows = (await session.execute(stmt)).all()

        records = [
            BM25ChunkRecord(
                chunk_id=chunk.id,
                doc_id=chunk.doc_id,
                file_name=file_name,
                doc_category=doc_category,
                chunk_type=chunk.chunk_type,
                page_num=chunk.page_num,
                section_title=chunk.section_title,
                context_prefix=chunk.context_prefix,
                content=chunk.content,
                bbox=list(chunk.bbox or []),
                tokens=tokenize_for_bm25(build_retrieval_text(chunk.context_prefix, chunk.content)),
            )
            for chunk, file_name, doc_category in rows
        ]
        await self._bm25.replace_all(records)
        return len(records)

    async def index_document(
        self,
        doc_id: uuid.UUID,
        *,
        mark_audit_ids: list[int] | None = None,
    ) -> DocumentIndexResponse:
        """
        将 EXTRACTED / INDEXED 文档原子写入 Chroma + BM25 并推进 status='INDEXED'。
        NEEDS_REVIEW / FAILED / PARSING 等状态严禁进入检索池（抛 409 ConflictError）。
        """
        async with self._index_lock:
            async with self._session_factory() as session:
                doc = (
                    await session.execute(select(Document).where(Document.id == doc_id))
                ).scalar_one_or_none()
                if doc is None:
                    raise NotFoundError(f"文档不存在：{doc_id}")
                if doc.status not in _INDEXABLE_DOC_STATUSES:
                    raise ConflictError(
                        f"当前文档状态为 {doc.status}，仅允许对 EXTRACTED 或 INDEXED 状态文档建索引"
                    )

                base_chunks = (
                    await session.execute(
                        select(DocumentChunk)
                        .where(
                            DocumentChunk.doc_id == doc_id,
                            DocumentChunk.chunk_type != "structured_summary",
                        )
                        .order_by(DocumentChunk.chunk_index.asc())
                    )
                ).scalars().all()

                summary_text = await self._build_approved_summary_text(session, doc)

            # 准备待向量化的全量切片清单（Embedding 全成功后再落库）
            max_idx = max((c.chunk_index for c in base_chunks), default=-1)
            summary_chunk_id = uuid.uuid4()
            summary_prefix = f"[文件: {doc.file_name} | 章节: 结构化台账摘要 | 页码: P1]"

            work_items: list[dict[str, Any]] = [
                {
                    "chunk_id": c.id,
                    "is_summary": False,
                    "chunk_index": c.chunk_index,
                    "section_title": c.section_title,
                    "chunk_type": c.chunk_type,
                    "context_prefix": c.context_prefix,
                    "content": c.content,
                    "page_num": c.page_num,
                    "bbox": list(c.bbox or []),
                    "retrieval_text": build_retrieval_text(c.context_prefix, c.content),
                }
                for c in base_chunks
            ]
            if summary_text:
                work_items.append(
                    {
                        "chunk_id": summary_chunk_id,
                        "is_summary": True,
                        "chunk_index": max_idx + 1,
                        "section_title": "结构化台账摘要",
                        "chunk_type": "structured_summary",
                        "context_prefix": summary_prefix,
                        "content": summary_text,
                        "page_num": 1,
                        "bbox": [],
                        "retrieval_text": build_retrieval_text(summary_prefix, summary_text),
                    }
                )

            if not work_items:
                raise ConflictError("文档无任何可索引切片")

            # 分批有界并发调用外部 Embedding API（保序聚合；任意批失败则保持 EXTRACTED）
            batch_size = self._settings.embedding_batch_size
            batches = [
                [item["retrieval_text"] for item in work_items[start : start + batch_size]]
                for start in range(0, len(work_items), batch_size)
            ]
            sem = asyncio.Semaphore(4)

            async def _embed_one(batch_texts: list[str]) -> list[list[float]]:
                async with sem:
                    emb_res = await self._embedding_provider.embed_texts(batch_texts)
                    if len(emb_res.vectors) != len(batch_texts):
                        raise RetrievalError("Embedding 返回向量条数与分批输入不一致")
                    return emb_res.vectors

            batch_vectors = await asyncio.gather(*(_embed_one(b) for b in batches))
            all_vectors: list[list[float]] = [vec for group in batch_vectors for vec in group]

            # 先清旧向量再 upsert 新向量（若 PG 落库失败则补偿清理 Chroma）
            collection = self._get_collection()
            chroma_ids = [str(item["chunk_id"]) for item in work_items]
            chroma_docs = [item["retrieval_text"] for item in work_items]
            chroma_metas = [
                {
                    "doc_id": str(doc_id),
                    "chunk_id": str(item["chunk_id"]),
                    "doc_category": doc.doc_category,
                    "chunk_type": item["chunk_type"],
                    "page_num": int(item["page_num"]),
                }
                for item in work_items
            ]

            def _sync_chroma() -> None:
                collection.delete(where={"doc_id": str(doc_id)})
                collection.upsert(
                    ids=chroma_ids,
                    embeddings=all_vectors,
                    documents=chroma_docs,
                    metadatas=chroma_metas,
                )

            try:
                await asyncio.to_thread(_sync_chroma)
            except Exception as exc:
                # 清理可能半残的向量
                try:
                    await asyncio.to_thread(collection.delete, where={"doc_id": str(doc_id)})
                except Exception:
                    logger.warning("Failed to cleanup partial Chroma vectors for doc %s", doc_id)
                raise RetrievalError(f"Chroma 向量写入失败：{exc}") from exc

            # 单事务更新 PG（替换摘要、回填 chroma_id、置 INDEXED、置 vector_synced=TRUE）
            synced_audits = 0
            try:
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        delete(DocumentChunk).where(
                            DocumentChunk.doc_id == doc_id,
                            DocumentChunk.chunk_type == "structured_summary",
                        )
                    )
                    if summary_text:
                        session.add(
                            DocumentChunk(
                                id=summary_chunk_id,
                                doc_id=doc_id,
                                chunk_index=max_idx + 1,
                                section_title="结构化台账摘要",
                                chunk_type="structured_summary",
                                context_prefix=summary_prefix,
                                content=summary_text,
                                page_num=1,
                                bbox=[],
                                chroma_id=str(summary_chunk_id),
                            )
                        )

                    for item in work_items:
                        if not item["is_summary"]:
                            await session.execute(
                                update(DocumentChunk)
                                .where(DocumentChunk.id == item["chunk_id"])
                                .values(chroma_id=str(item["chunk_id"]))
                            )

                    await session.execute(
                        update(Document)
                        .where(Document.id == doc_id)
                        .values(status="INDEXED", error_message=None, updated_at=func.now())
                    )

                    audit_filter = [AuditLog.doc_id == doc_id, AuditLog.vector_synced.is_(False)]
                    if mark_audit_ids:
                        audit_filter = [
                            AuditLog.doc_id == doc_id,
                            (AuditLog.vector_synced.is_(False))
                            | (AuditLog.id.in_(mark_audit_ids)),
                        ]
                    audit_upd = await session.execute(
                        update(AuditLog).where(*audit_filter).values(vector_synced=True)
                    )
                    synced_audits = int(audit_upd.rowcount or 0)
            except Exception:
                try:
                    await asyncio.to_thread(collection.delete, where={"doc_id": str(doc_id)})
                except Exception:
                    logger.warning("Rollback Chroma cleanup failed for doc %s", doc_id)
                raise

            # 刷新内存 BM25 索引
            bm25_records = [
                BM25ChunkRecord(
                    chunk_id=item["chunk_id"],
                    doc_id=doc_id,
                    file_name=doc.file_name,
                    doc_category=doc.doc_category,
                    chunk_type=item["chunk_type"],
                    page_num=int(item["page_num"]),
                    section_title=item["section_title"],
                    context_prefix=item["context_prefix"],
                    content=item["content"],
                    bbox=item["bbox"],
                    tokens=tokenize_for_bm25(item["retrieval_text"]),
                )
                for item in work_items
            ]
            await self._bm25.upsert_doc_records(doc_id, bm25_records)

            return DocumentIndexResponse(
                doc_id=doc_id,
                status="INDEXED",
                indexed_chunks=len(work_items),
                has_structured_summary=bool(summary_text),
                vector_synced_audits=synced_audits,
            )

    async def sync_after_review(self, doc_id: uuid.UUID, audit_id: int) -> None:
        """
        接入 02 预留的 post_review_sync_hook：
        - 成功后重建 structured_summary 并热同步三方存储，置 audit_logs.vector_synced=TRUE；
        - 若外部 Embedding API 故障，不回滚已提交的人工复核台账，保留 vector_synced=FALSE 以便补偿。
        """
        try:
            await self.index_document(doc_id, mark_audit_ids=[audit_id])
        except Exception as exc:
            logger.warning(
                "Hot-sync after review failed for doc=%s audit_id=%s (ledger kept committed): %s",
                doc_id,
                audit_id,
                exc,
            )

    async def auto_index_after_extract(self, doc_id: uuid.UUID) -> None:
        """
        文档由抽取推进至 EXTRACTED 后的自动建索引钩子：
        若 Embedding API 失败，绝不标为 INDEXED，保留 EXTRACTED 状态以便后续手动重建。
        """
        try:
            await self.index_document(doc_id)
        except Exception as exc:
            logger.warning(
                "Auto-index after extraction failed for doc=%s (keeping EXTRACTED): %s",
                doc_id,
                exc,
            )

    async def delete_document(self, doc_id: uuid.UUID) -> DocumentDeleteResponse:
        """原子清理文档：Chroma 向量 -> BM25 内存词条 -> PostgreSQL 级联删 -> 本地文件清理。"""
        async with self._index_lock:
            async with self._session_factory() as session:
                doc = (
                    await session.execute(select(Document).where(Document.id == doc_id))
                ).scalar_one_or_none()
                if doc is None:
                    raise NotFoundError(f"文档不存在：{doc_id}")
                storage_path_str = doc.storage_path
                chunk_count = int(
                    (
                        await session.execute(
                            select(func.count(DocumentChunk.id)).where(
                                DocumentChunk.doc_id == doc_id
                            )
                        )
                    ).scalar_one()
                )

            # 1. 删除 Chroma 向量
            collection = self._get_collection()
            await asyncio.to_thread(collection.delete, where={"doc_id": str(doc_id)})

            # 2. 移除 BM25 词条
            await self._bm25.remove_doc(doc_id)

            # 3. 删除 PostgreSQL 主记录（级联删 chunks / ledger / lineage / review / audit）
            async with self._session_factory() as session, session.begin():
                await session.execute(delete(Document).where(Document.id == doc_id))

            # 4. 安全清理本地落盘文件
            try:
                safe_path = ensure_path_within_dir(
                    Path(storage_path_str),
                    self._settings.resolved_upload_dir,
                )
                if safe_path.exists():
                    safe_path.unlink(missing_ok=True)
            except Exception:
                logger.warning("Could not unlink local file for deleted doc %s", doc_id)

            return DocumentDeleteResponse(
                doc_id=doc_id,
                deleted=True,
                removed_chunks=chunk_count,
            )

    async def _build_approved_summary_text(
        self, session: AsyncSession, doc: Document
    ) -> str | None:
        if doc.doc_category == "contract":
            ledger = (
                await session.execute(
                    select(ContractLedger).where(ContractLedger.source_doc_id == doc.id)
                )
            ).scalar_one_or_none()
            if ledger is not None and ledger.review_status in _APPROVED_REVIEW_STATUSES:
                return build_contract_summary_text(doc, ledger)
            return None

        if doc.doc_category == "financial_report":
            metrics = (
                await session.execute(
                    select(FinancialMetricsLedger)
                    .where(
                        FinancialMetricsLedger.source_doc_id == doc.id,
                        FinancialMetricsLedger.review_status.in_(_APPROVED_REVIEW_STATUSES),
                    )
                    .order_by(
                        FinancialMetricsLedger.fiscal_period.desc(),
                        FinancialMetricsLedger.metric_name.asc(),
                    )
                )
            ).scalars().all()
            if metrics:
                return build_report_summary_text(doc, list(metrics))
            return None

        return None
