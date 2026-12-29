from __future__ import annotations

import asyncio
import logging
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import chromadb
import jieba
from rank_bm25 import BM25Okapi
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.models import (
    AuditLog,
    ContractLedger,
    Document,
    DocumentChunk,
    FinancialMetricsLedger,
)
from app.errors import AppError, ConflictError, NotFoundError, RetrievalError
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
_INDEXABLE_DOC_STATUSES = frozenset({"EXTRACTED", "INDEXED", "NEEDS_REVIEW"})
_STUCK_INFLIGHT_STATUSES = ("PARSING", "EXTRACTING", "INDEXING")
_CHROMA_DELETE_BATCH_SIZE = 500


def _searchable_chunks_where():
    """
    PG 中应与 Chroma / BM25 保持一致的可检索切片集合：
    1. 所有 INDEXED 文档的全部切片（含已核准 structured_summary）；
    2. 已完成纯正文建索引的 NEEDS_REVIEW 文档基础切片（chroma_id 非空且严禁含 structured_summary）。
    """
    return or_(
        Document.status == "INDEXED",
        and_(
            Document.status == "NEEDS_REVIEW",
            DocumentChunk.chroma_id.is_not(None),
            DocumentChunk.chunk_type != "structured_summary",
        ),
    )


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
    chunk_index: int = 0
    table_group_id: str | None = None


@dataclass(frozen=True, slots=True)
class _BM25Snapshot:
    """不可变只读 BM25 快照，供并发读无锁访问并在写完成时原子切换引用。"""

    records_by_chunk: dict[uuid.UUID, BM25ChunkRecord]
    ordered_records: tuple[BM25ChunkRecord, ...]
    bm25: BM25Okapi | None


@dataclass(slots=True)
class StartupReconciliationReport:
    """启动一致性对账与崩溃自愈报告。"""

    recovered_stuck_doc_ids: list[str] = field(default_factory=list)
    removed_ghost_vectors: int = 0
    removed_ghost_doc_ids: list[str] = field(default_factory=list)
    missing_vectors_detected: int = 0
    missing_vector_doc_ids: list[str] = field(default_factory=list)
    pg_indexed_chunks: int = 0
    chroma_count_after: int = 0
    bm25_loaded_chunks: int = 0


def _search_bm25_snapshot(
    snapshot: _BM25Snapshot,
    query: str,
    *,
    top_k: int,
    doc_ids: set[uuid.UUID] | None = None,
    doc_category: str | None = None,
) -> list[tuple[BM25ChunkRecord, float]]:
    if top_k <= 0 or not snapshot.ordered_records or snapshot.bm25 is None:
        return []

    query_tokens = tokenize_for_bm25(query)
    if not query_tokens:
        return []

    scores = snapshot.bm25.get_scores(query_tokens)
    query_token_set = set(query_tokens)
    tiny_corpus = len(snapshot.ordered_records) <= 2

    scored: list[tuple[BM25ChunkRecord, float]] = []
    for rec, raw_score in zip(snapshot.ordered_records, scores, strict=True):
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


def _build_bm25_records_from_raw(
    raw_items: list[dict[str, Any]],
) -> list[BM25ChunkRecord]:
    """在工作线程中批量执行 jieba 分词并构造 BM25ChunkRecord 列表。"""
    return [
        BM25ChunkRecord(
            chunk_id=item["chunk_id"],
            doc_id=item["doc_id"],
            file_name=item["file_name"],
            doc_category=item["doc_category"],
            chunk_type=item["chunk_type"],
            page_num=int(item["page_num"]),
            section_title=item["section_title"],
            context_prefix=item["context_prefix"],
            content=item["content"],
            bbox=list(item["bbox"]),
            tokens=tokenize_for_bm25(item["retrieval_text"]),
            chunk_index=int(item.get("chunk_index", 0)),
            table_group_id=item.get("table_group_id"),
        )
        for item in raw_items
    ]


class BM25MemoryIndex:
    """
    Copy-on-Write（写时复制）无锁读内存 BM25 词法索引，只存 INDEXED 文档切片：
    - 写路径（replace_all / upsert_doc_records / remove_doc）仅由 _write_lock 串行化，
      在后台工作线程构造全新不可变 _BM25Snapshot 后，执行微秒级原子引用切换；
    - 读路径（search / count / get_records_map）完全无锁读取只读快照，
      并将分词与打分卸载至工作线程，写索引期间绝不阻塞并发检索。
    """

    def __init__(self) -> None:
        self._write_lock = asyncio.Lock()
        self._snapshot: _BM25Snapshot = _BM25Snapshot(
            records_by_chunk={},
            ordered_records=(),
            bm25=None,
        )

    def _build_snapshot(
        self, records_map: dict[uuid.UUID, BM25ChunkRecord]
    ) -> _BM25Snapshot:
        ordered = tuple(records_map.values())
        if not ordered:
            return _BM25Snapshot(
                records_by_chunk=records_map,
                ordered_records=(),
                bm25=None,
            )
        corpus = [rec.tokens for rec in ordered]
        return _BM25Snapshot(
            records_by_chunk=records_map,
            ordered_records=ordered,
            bm25=BM25Okapi(corpus),
        )

    async def replace_all(self, records: list[BM25ChunkRecord]) -> None:
        async with self._write_lock:
            next_map = {r.chunk_id: r for r in records}
            new_snapshot = await asyncio.to_thread(self._build_snapshot, next_map)
            self._snapshot = new_snapshot

    async def upsert_doc_records(
        self, doc_id: uuid.UUID, records: list[BM25ChunkRecord]
    ) -> None:
        async with self._write_lock:
            current_map = self._snapshot.records_by_chunk
            next_map = {
                cid: rec for cid, rec in current_map.items() if rec.doc_id != doc_id
            }
            for rec in records:
                next_map[rec.chunk_id] = rec
            new_snapshot = await asyncio.to_thread(self._build_snapshot, next_map)
            self._snapshot = new_snapshot

    async def upsert_doc_summary(
        self, doc_id: uuid.UUID, summary_record: BM25ChunkRecord | None
    ) -> None:
        """CoW 局部刷新单文档 structured_summary 词条，绝对不改动或重分词正文切片。"""
        async with self._write_lock:
            current_map = self._snapshot.records_by_chunk
            next_map = {
                cid: rec
                for cid, rec in current_map.items()
                if not (rec.doc_id == doc_id and rec.chunk_type == "structured_summary")
            }
            if summary_record is not None:
                next_map[summary_record.chunk_id] = summary_record
            new_snapshot = await asyncio.to_thread(self._build_snapshot, next_map)
            self._snapshot = new_snapshot

    async def has_doc_chunks(
        self, doc_id: uuid.UUID, chunk_ids: set[uuid.UUID]
    ) -> bool:
        if not chunk_ids:
            return False
        records_map = self._snapshot.records_by_chunk
        return all(
            (rec := records_map.get(cid)) is not None and rec.doc_id == doc_id
            for cid in chunk_ids
        )

    async def remove_doc(self, doc_id: uuid.UUID) -> int:
        async with self._write_lock:
            current_map = self._snapshot.records_by_chunk
            next_map = {
                cid: rec for cid, rec in current_map.items() if rec.doc_id != doc_id
            }
            removed = len(current_map) - len(next_map)
            if removed == 0:
                return 0
            new_snapshot = await asyncio.to_thread(self._build_snapshot, next_map)
            self._snapshot = new_snapshot
            return removed

    async def count(self) -> int:
        return len(self._snapshot.ordered_records)

    async def get_records_map(
        self,
        *,
        doc_ids: set[uuid.UUID] | None = None,
        doc_category: str | None = None,
    ) -> dict[uuid.UUID, BM25ChunkRecord]:
        snap = self._snapshot
        if doc_ids is None and doc_category is None:
            return dict(snap.records_by_chunk)
        result: dict[uuid.UUID, BM25ChunkRecord] = {}
        for cid, rec in snap.records_by_chunk.items():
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
        snap = self._snapshot
        if top_k <= 0 or not snap.ordered_records or snap.bm25 is None:
            return []
        return await asyncio.to_thread(
            _search_bm25_snapshot,
            snap,
            query,
            top_k=top_k,
            doc_ids=doc_ids,
            doc_category=doc_category,
        )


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
        (
            "合同金额",
            f"{_fmt_val(ledger.contract_amount)} {ledger.currency or 'CNY'}".strip()
            if ledger.contract_amount is not None
            else None,
        ),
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
    三方存储一致性、原子建索引与启动崩溃自愈管理器：
    - PostgreSQL document_chunks 为唯一事实源；
    - ChromaDB 本地持久化向量库（全部同步调用卸载至工作线程）；
    - BM25MemoryIndex（Copy-on-Write 无锁读内存词法索引）。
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
        self._chroma_lock = threading.RLock()
        self._doc_locks: dict[uuid.UUID, asyncio.Lock] = {}
        self._reconcile_lock = asyncio.Lock()

    def _get_doc_lock(self, doc_id: uuid.UUID) -> asyncio.Lock:
        lock = self._doc_locks.get(doc_id)
        if lock is None:
            lock = asyncio.Lock()
            self._doc_locks[doc_id] = lock
        return lock

    @property
    def bm25_index(self) -> BM25MemoryIndex:
        return self._bm25

    def _get_collection(self):
        """线程安全的 ChromaDB 惰性初始化，仅在工作线程（asyncio.to_thread）内调用。"""
        with self._chroma_lock:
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
        def _count() -> int:
            with self._chroma_lock:
                return int(self._get_collection().count())

        return await asyncio.to_thread(_count)

    async def _cleanup_chroma_doc_safe(self, doc_id: uuid.UUID) -> None:
        def _delete_doc() -> None:
            with self._chroma_lock:
                collection = self._get_collection()
                collection.delete(where={"doc_id": str(doc_id)})

        try:
            await asyncio.to_thread(_delete_doc)
        except Exception:
            logger.warning("Failed to cleanup Chroma vectors for doc %s", doc_id)

    async def query_chroma(
        self,
        *,
        query_vector: list[float],
        top_k: int,
        doc_ids: set[uuid.UUID] | None = None,
        doc_category: str | None = None,
    ) -> list[tuple[uuid.UUID, float]]:
        if top_k <= 0:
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

        def _run_query() -> dict[str, Any] | None:
            with self._chroma_lock:
                collection = self._get_collection()
                total_in_chroma = int(collection.count())
                if total_in_chroma == 0:
                    return None
                n_results = min(top_k, total_in_chroma)
                kwargs: dict[str, Any] = {
                    "query_embeddings": [query_vector],
                    "n_results": n_results,
                    "include": ["distances", "metadatas"],
                }
                if where_filter is not None:
                    kwargs["where"] = where_filter
                return collection.query(**kwargs)

        raw = await asyncio.to_thread(_run_query)
        if not raw:
            return []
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
        """启动时从 PG 加载全部可检索切片（INDEXED + 已索引正文的 NEEDS_REVIEW），构建 BM25。"""
        async with self._session_factory() as session:
            stmt = (
                select(DocumentChunk, Document.file_name, Document.doc_category)
                .join(Document, DocumentChunk.doc_id == Document.id)
                .where(_searchable_chunks_where())
                .order_by(DocumentChunk.doc_id.asc(), DocumentChunk.chunk_index.asc())
            )
            rows = (await session.execute(stmt)).all()

        raw_items = [
            {
                "chunk_id": chunk.id,
                "doc_id": chunk.doc_id,
                "file_name": file_name,
                "doc_category": doc_category,
                "chunk_type": chunk.chunk_type,
                "page_num": chunk.page_num,
                "section_title": chunk.section_title,
                "context_prefix": chunk.context_prefix,
                "content": chunk.content,
                "bbox": list(chunk.bbox or []),
                "chunk_index": chunk.chunk_index,
                "table_group_id": chunk.table_group_id,
                "retrieval_text": build_retrieval_text(chunk.context_prefix, chunk.content),
            }
            for chunk, file_name, doc_category in rows
        ]
        records = await asyncio.to_thread(_build_bm25_records_from_raw, raw_items)
        await self._bm25.replace_all(records)
        return len(records)

    async def reconcile_on_startup(self) -> StartupReconciliationReport:
        """
        服务启动一致性对账与崩溃自愈：
        1. 将进程异常中断遗留在 PARSING/EXTRACTING/INDEXING 的文档标为 FAILED（支持 /retry）；
        2. 清理 ChromaDB 中不属于 PG INDEXED 有效切片的“幽灵向量”（stored - expected）；
        3. 同步检测 ChromaDB 中缺失的向量（expected - stored）：将缺失向量的 INDEXED 文档
           清理残余向量并降级回 EXTRACTED（可经 /index 重建），绝不再假报 clean；
        4. 从 PG INDEXED 切片原子重建 BM25MemoryIndex，确保 PG == ChromaDB == BM25 严格一致。
        """
        async with self._reconcile_lock:
            recovered_ids: list[str] = []
            async with self._session_factory() as session, session.begin():
                stuck_rows = (
                    await session.execute(
                        select(Document.id, Document.status).where(
                            Document.status.in_(_STUCK_INFLIGHT_STATUSES)
                        )
                    )
                ).all()
                for stuck_id, old_status in stuck_rows:
                    recovered_ids.append(str(stuck_id))
                    await session.execute(
                        update(Document)
                        .where(Document.id == stuck_id)
                        .values(
                            status="FAILED",
                            error_message=(
                                f"检测到上次进程异常中断（停留在 {old_status} 状态），"
                                "已自动标记为 FAILED，请使用 /retry 重试"
                            ),
                            updated_at=func.now(),
                        )
                    )
                if stuck_rows:
                    stuck_uuid_list = [sid for sid, _ in stuck_rows]
                    await session.execute(
                        update(DocumentChunk)
                        .where(DocumentChunk.doc_id.in_(stuck_uuid_list))
                        .values(chroma_id=None)
                    )

            async with self._session_factory() as session:
                indexed_chunk_pairs = (
                    await session.execute(
                        select(DocumentChunk.id, DocumentChunk.doc_id, Document.status)
                        .join(Document, DocumentChunk.doc_id == Document.id)
                        .where(_searchable_chunks_where())
                    )
                ).all()

            expected_chunk_to_doc: dict[str, uuid.UUID] = {
                str(cid): did for cid, did, _st in indexed_chunk_pairs
            }
            doc_status_by_id: dict[uuid.UUID, str] = {
                did: st for _cid, did, st in indexed_chunk_pairs
            }
            indexed_doc_ids = {str(did) for did in doc_status_by_id}
            indexed_chunk_ids = set(expected_chunk_to_doc.keys())

            def _reconcile_chroma() -> tuple[int, list[str], int, list[uuid.UUID], int]:
                with self._chroma_lock:
                    collection = self._get_collection()
                    total_before = int(collection.count())
                    stored_ids: list[str] = []
                    stored_metas: list[Any] = []
                    if total_before > 0:
                        stored = collection.get(include=["metadatas"])
                        stored_ids = [str(x) for x in (stored.get("ids") or [])]
                        stored_metas = stored.get("metadatas") or []

                    ghost_ids: list[str] = []
                    ghost_doc_ids: set[str] = set()
                    valid_stored_ids: set[str] = set()
                    for idx, vid in enumerate(stored_ids):
                        meta = stored_metas[idx] if idx < len(stored_metas) else None
                        meta_doc_id = (
                            str(meta.get("doc_id"))
                            if isinstance(meta, dict) and meta.get("doc_id") is not None
                            else None
                        )
                        is_ghost = (vid not in indexed_chunk_ids) or (
                            meta_doc_id is not None and meta_doc_id not in indexed_doc_ids
                        )
                        if is_ghost:
                            ghost_ids.append(vid)
                            if meta_doc_id:
                                ghost_doc_ids.add(meta_doc_id)
                        else:
                            valid_stored_ids.add(vid)

                    for start in range(0, len(ghost_ids), _CHROMA_DELETE_BATCH_SIZE):
                        collection.delete(
                            ids=ghost_ids[start : start + _CHROMA_DELETE_BATCH_SIZE]
                        )

                    # 双向对账：检测 expected - stored 缺失向量
                    missing_ids = indexed_chunk_ids - valid_stored_ids
                    missing_doc_uuids = sorted(
                        {expected_chunk_to_doc[cid] for cid in missing_ids},
                        key=str,
                    )
                    for m_doc_id in missing_doc_uuids:
                        collection.delete(where={"doc_id": str(m_doc_id)})

                    return (
                        len(ghost_ids),
                        sorted(ghost_doc_ids),
                        len(missing_ids),
                        missing_doc_uuids,
                        int(collection.count()),
                    )

            (
                removed_ghosts,
                ghost_doc_ids,
                missing_vectors_count,
                missing_doc_uuids,
                chroma_after,
            ) = await asyncio.to_thread(_reconcile_chroma)

            if missing_doc_uuids:
                missing_indexed_uuids = [
                    did for did in missing_doc_uuids if doc_status_by_id.get(did) == "INDEXED"
                ]
                missing_review_uuids = [
                    did for did in missing_doc_uuids if doc_status_by_id.get(did) == "NEEDS_REVIEW"
                ]
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        delete(DocumentChunk).where(
                            DocumentChunk.doc_id.in_(missing_doc_uuids),
                            DocumentChunk.chunk_type == "structured_summary",
                        )
                    )
                    await session.execute(
                        update(DocumentChunk)
                        .where(DocumentChunk.doc_id.in_(missing_doc_uuids))
                        .values(chroma_id=None)
                    )
                    if missing_indexed_uuids:
                        await session.execute(
                            update(Document)
                            .where(Document.id.in_(missing_indexed_uuids))
                            .values(
                                status="EXTRACTED",
                                error_message=(
                                    "启动对账检测到 ChromaDB 缺失向量，已自动降级为 EXTRACTED，"
                                    "请调用 /index 重建索引"
                                ),
                                updated_at=func.now(),
                            )
                        )
                    if missing_review_uuids:
                        await session.execute(
                            update(Document)
                            .where(Document.id.in_(missing_review_uuids))
                            .values(
                                error_message=(
                                    "启动对账检测到 ChromaDB 缺失正文向量，请调用 /index 重建索引"
                                ),
                                updated_at=func.now(),
                            )
                        )

            bm25_loaded = await self.startup_load_bm25()
            async with self._session_factory() as session:
                pg_indexed_after = int(
                    (
                        await session.execute(
                            select(func.count(DocumentChunk.id))
                            .join(Document, DocumentChunk.doc_id == Document.id)
                            .where(_searchable_chunks_where())
                        )
                    ).scalar_one()
                )

            missing_doc_id_strs = [str(did) for did in missing_doc_uuids]
            report = StartupReconciliationReport(
                recovered_stuck_doc_ids=recovered_ids,
                removed_ghost_vectors=removed_ghosts,
                removed_ghost_doc_ids=ghost_doc_ids,
                missing_vectors_detected=missing_vectors_count,
                missing_vector_doc_ids=missing_doc_id_strs,
                pg_indexed_chunks=pg_indexed_after,
                chroma_count_after=chroma_after,
                bm25_loaded_chunks=bm25_loaded,
            )
            if recovered_ids or removed_ghosts or missing_vectors_count:
                logger.warning(
                    "Startup reconciliation repaired %d stuck doc(s), purged %d ghost vector(s), "
                    "and demoted %d doc(s) with %d missing vector(s) "
                    "(pg=%d, chroma=%d, bm25=%d)",
                    len(recovered_ids),
                    removed_ghosts,
                    len(missing_doc_id_strs),
                    missing_vectors_count,
                    report.pg_indexed_chunks,
                    report.chroma_count_after,
                    report.bm25_loaded_chunks,
                )
            else:
                logger.info(
                    "Startup reconciliation clean (pg=%d, chroma=%d, bm25=%d)",
                    report.pg_indexed_chunks,
                    report.chroma_count_after,
                    report.bm25_loaded_chunks,
                )
            return report

    @staticmethod
    def _sanitize_index_error(exc: Exception) -> str:
        if isinstance(exc, AppError):
            return exc.message
        raw = str(exc).strip()
        return raw[:300] if raw else exc.__class__.__name__

    async def index_document(
        self,
        doc_id: uuid.UUID,
        *,
        mark_audit_ids: list[int] | None = None,
        failure_status: str = "FAILED",
    ) -> DocumentIndexResponse:
        """
        原子建索引管线（按 doc_id 细粒度加锁，外部 Embedding 请求不持有全局锁）：
        1. 快照读取基础切片、已核准台账摘要与此时刻待同步的精确 audit_log_ids；
        2. 若为首次建索引（非 INDEXED）则先置 INDEXING；若为已 INDEXED 文档重索引/热同步，
           在外部 Embedding 阶段保持旧健康索引与 INDEXED 状态不动，遇 429 严禁删掉旧向量；
        3. 有界并发拉取全部分批 Embedding 至内存（不阻塞其他 doc_id 并发建索引）；
        4. 全批成功后才通过 Chroma 写读互斥锁落盘 -> CoW 原子切换 BM25 -> PG 单事务提交，
           且仅对步骤 1 精确快照的 target_audit_ids 标 vector_synced=True；
        5. 若在改动索引后发生异常或首次建索引失败，立即回滚残余向量/BM25 并落盘失败状态。
        """
        async with self._get_doc_lock(doc_id):
            return await self._index_document_locked(
                doc_id,
                mark_audit_ids=mark_audit_ids,
                failure_status=failure_status,
            )

    async def _index_document_locked(
        self,
        doc_id: uuid.UUID,
        *,
        mark_audit_ids: list[int] | None = None,
        failure_status: str = "FAILED",
    ) -> DocumentIndexResponse:
        async with self._session_factory() as session:
            doc = (
                await session.execute(select(Document).where(Document.id == doc_id))
            ).scalar_one_or_none()
            if doc is None:
                raise NotFoundError(f"文档不存在：{doc_id}")
            if doc.status not in _INDEXABLE_DOC_STATUSES:
                raise ConflictError(
                    f"当前文档状态为 {doc.status}，"
                    "仅允许对 EXTRACTED、NEEDS_REVIEW 或 INDEXED 状态文档建索引"
                )
            is_needs_review = doc.status == "NEEDS_REVIEW"
            was_already_indexed = doc.status == "INDEXED"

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

            had_existing_index = was_already_indexed or (
                is_needs_review and any(c.chroma_id is not None for c in base_chunks)
            )

            # NEEDS_REVIEW 文档仅索引纯正文切片供 RAG 问答，严禁写入未复核台账摘要或误标审计同步
            summary_page_num = 1
            if is_needs_review:
                snapshot_audit_ids: list[int] = []
                summary_text: str | None = None
            else:
                # 在构造摘要同一快照点精确记录未同步审计 ID，杜绝误标并发新审计
                snapshot_audit_ids = list(
                    (
                        await session.execute(
                            select(AuditLog.id).where(
                                AuditLog.doc_id == doc_id,
                                AuditLog.vector_synced.is_(False),
                            )
                        )
                    ).scalars().all()
                )
                summary_text, summary_page_num = await self._build_approved_summary_with_page(
                    session, doc, base_chunks
                )

        target_audit_ids = (
            []
            if is_needs_review
            else sorted(set(snapshot_audit_ids) | set(mark_audit_ids or []))
        )

        # 准备待向量化的全量切片清单
        max_idx = max((c.chunk_index for c in base_chunks), default=-1)
        summary_chunk_id = uuid.uuid4()
        summary_prefix = (
            f"[文件: {doc.file_name} | 章节: 结构化台账摘要 | 页码: P{summary_page_num}]"
        )

        work_items: list[dict[str, Any]] = [
            {
                "chunk_id": c.id,
                "doc_id": doc_id,
                "file_name": doc.file_name,
                "doc_category": doc.doc_category,
                "is_summary": False,
                "chunk_index": c.chunk_index,
                "table_group_id": c.table_group_id,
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
                    "doc_id": doc_id,
                    "file_name": doc.file_name,
                    "doc_category": doc.doc_category,
                    "is_summary": True,
                    "chunk_index": max_idx + 1,
                    "section_title": "结构化台账摘要",
                    "chunk_type": "structured_summary",
                    "context_prefix": summary_prefix,
                    "content": summary_text,
                    "page_num": summary_page_num,
                    "bbox": [],
                    "retrieval_text": build_retrieval_text(summary_prefix, summary_text),
                }
            )

        if not work_items:
            raise ConflictError("文档无任何可索引切片")

        # 首次建索引先置 INDEXING；已建索引与 NEEDS_REVIEW 文档在 Embedding 阶段保持原状态不动
        index_mutated = False
        if not had_existing_index and not is_needs_review:
            async with self._session_factory() as session, session.begin():
                await session.execute(
                    update(Document)
                    .where(Document.id == doc_id)
                    .values(status="INDEXING", error_message=None, updated_at=func.now())
                )

        try:
            # 2. 分批有界并发调用外部 Embedding API（不持全局锁，全暂存在内存）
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
            all_vectors: list[list[float]] = [
                vec for group in batch_vectors for vec in group
            ]

            # 3. 后台线程批量分词准备 BM25 记录（不阻塞事件循环）
            bm25_records = await asyncio.to_thread(_build_bm25_records_from_raw, work_items)

            # 4. 全部批次成功后才进入落盘临界区（若为已 INDEXED 文档此时才标 INDEXING）
            if was_already_indexed:
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        update(Document)
                        .where(Document.id == doc_id)
                        .values(status="INDEXING", error_message=None, updated_at=func.now())
                    )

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
                with self._chroma_lock:
                    collection = self._get_collection()
                    collection.delete(where={"doc_id": str(doc_id)})
                    collection.upsert(
                        ids=chroma_ids,
                        embeddings=all_vectors,
                        documents=chroma_docs,
                        metadatas=chroma_metas,
                    )

            index_mutated = True
            try:
                await asyncio.to_thread(_sync_chroma)
            except Exception as exc:
                raise RetrievalError(f"Chroma 向量写入失败：{exc}") from exc

            # 5. Copy-on-Write 原子切换内存 BM25 快照
            await self._bm25.upsert_doc_records(doc_id, bm25_records)

            # 6. 最后单事务提交 PG（替换摘要、回填 chroma_id、置 INDEXED 与精确审计同步）
            synced_audits = 0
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
                            page_num=summary_page_num,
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

                final_doc_status = "NEEDS_REVIEW" if is_needs_review else "INDEXED"
                await session.execute(
                    update(Document)
                    .where(Document.id == doc_id)
                    .values(status=final_doc_status, error_message=None, updated_at=func.now())
                )

                if target_audit_ids:
                    audit_upd = await session.execute(
                        update(AuditLog)
                        .where(
                            AuditLog.doc_id == doc_id,
                            AuditLog.id.in_(target_audit_ids),
                            AuditLog.vector_synced.is_(False),
                        )
                        .values(vector_synced=True)
                    )
                    synced_audits = int(audit_upd.rowcount or 0)

            return DocumentIndexResponse(
                doc_id=doc_id,
                status=final_doc_status,
                indexed_chunks=len(work_items),
                has_structured_summary=bool(summary_text),
                vector_synced_audits=synced_audits,
            )
        except Exception as exc:
            # 重索引/热同步在 Embedding 阶段（尚未改动旧索引）失败时，严禁删掉健康旧向量
            if had_existing_index and not index_mutated:
                logger.warning(
                    "Re-index failed before mutating existing healthy index for doc %s: %s",
                    doc_id,
                    self._sanitize_index_error(exc),
                )
                raise

            # 首次建索引或写入半失败：清除残余向量与 BM25，置失败态（NEEDS_REVIEW 维持待复核态）
            await self._cleanup_chroma_doc_safe(doc_id)
            await self._bm25.remove_doc(doc_id)
            err_msg = f"向量建索引失败：{self._sanitize_index_error(exc)}"[:500]
            target_fail_status = "NEEDS_REVIEW" if is_needs_review else failure_status
            try:
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        delete(DocumentChunk).where(
                            DocumentChunk.doc_id == doc_id,
                            DocumentChunk.chunk_type == "structured_summary",
                        )
                    )
                    await session.execute(
                        update(DocumentChunk)
                        .where(DocumentChunk.doc_id == doc_id)
                        .values(chroma_id=None)
                    )
                    await session.execute(
                        update(Document)
                        .where(Document.id == doc_id)
                        .values(
                            status=target_fail_status,
                            error_message=err_msg,
                            updated_at=func.now(),
                        )
                    )
            except Exception:
                logger.exception("Failed to record indexing failure state for doc %s", doc_id)
            raise

    async def sync_structured_summary(
        self,
        doc_id: uuid.UUID,
        summary_chunk: dict[str, Any] | DocumentChunk | None = None,
        audit_log_ids: list[int] | None = None,
    ) -> DocumentIndexResponse:
        """
        HITL 复核闭环专用 Chunk 级增量热同步：
        - 若基础正文切片已全部存在于 PG/Chroma，则仅针对单条 structured_summary 调用 1 次
          Embedding（不持 Chroma 全局锁），局部替换 Chroma/BM25 摘要块并回写 vector_synced；
        - 若 Embedding 遇 429 或超时，直接中止且严禁删掉正文或旧摘要向量，保持 vector_synced=FALSE；
        - 若基础正文切片尚未建立向量（例如首次入库时 Embedding 故障），自动安全回退到全量建索引。
        """
        async with self._get_doc_lock(doc_id):
            async with self._session_factory() as session:
                doc = (
                    await session.execute(select(Document).where(Document.id == doc_id))
                ).scalar_one_or_none()
                if doc is None:
                    raise NotFoundError(f"文档不存在：{doc_id}")
                if doc.status not in _INDEXABLE_DOC_STATUSES:
                    raise ConflictError(
                        f"当前文档状态为 {doc.status}，"
                        "仅允许对 EXTRACTED 或 INDEXED 状态文档增量热同步"
                    )
                if doc.status == "NEEDS_REVIEW":
                    raise ConflictError("NEEDS_REVIEW 文档尚未完成复核，禁止写入结构化台账摘要")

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
                if not base_chunks:
                    raise ConflictError("文档无任何可索引切片")

                snapshot_audit_ids = list(
                    (
                        await session.execute(
                            select(AuditLog.id).where(
                                AuditLog.doc_id == doc_id,
                                AuditLog.vector_synced.is_(False),
                            )
                        )
                    ).scalars().all()
                )
                target_audit_ids = sorted(set(snapshot_audit_ids) | set(audit_log_ids or []))

                max_idx = max((c.chunk_index for c in base_chunks), default=-1)
                summary_item: dict[str, Any] | None = None
                if summary_chunk is not None:
                    if isinstance(summary_chunk, DocumentChunk):
                        s_content = (summary_chunk.content or "").strip()
                        s_page = int(summary_chunk.page_num or 1)
                        s_title = summary_chunk.section_title or "结构化台账摘要"
                        s_prefix = summary_chunk.context_prefix or (
                            f"[文件: {doc.file_name} | 章节: {s_title} | 页码: P{s_page}]"
                        )
                        s_id = summary_chunk.id or uuid.uuid4()
                        s_idx = (
                            int(summary_chunk.chunk_index)
                            if summary_chunk.chunk_index is not None
                            else max_idx + 1
                        )
                    else:
                        s_content = str(summary_chunk.get("content") or "").strip()
                        s_page = int(summary_chunk.get("page_num") or 1)
                        s_title = str(summary_chunk.get("section_title") or "结构化台账摘要")
                        s_prefix = str(
                            summary_chunk.get("context_prefix")
                            or f"[文件: {doc.file_name} | 章节: {s_title} | 页码: P{s_page}]"
                        )
                        raw_id = summary_chunk.get("chunk_id") or summary_chunk.get("id")
                        s_id = (
                            raw_id
                            if isinstance(raw_id, uuid.UUID)
                            else (uuid.UUID(str(raw_id)) if raw_id else uuid.uuid4())
                        )
                        s_idx = int(summary_chunk.get("chunk_index", max_idx + 1))

                    if s_content:
                        summary_item = {
                            "chunk_id": s_id,
                            "doc_id": doc_id,
                            "file_name": doc.file_name,
                            "doc_category": doc.doc_category,
                            "chunk_index": s_idx,
                            "section_title": s_title,
                            "chunk_type": "structured_summary",
                            "context_prefix": s_prefix,
                            "content": s_content,
                            "page_num": s_page,
                            "bbox": [],
                            "retrieval_text": build_retrieval_text(s_prefix, s_content),
                        }
                else:
                    summary_text, summary_page_num = (
                        await self._build_approved_summary_with_page(
                            session, doc, list(base_chunks)
                        )
                    )
                    if summary_text:
                        s_id = uuid.uuid4()
                        s_prefix = (
                            f"[文件: {doc.file_name} | 章节: 结构化台账摘要 "
                            f"| 页码: P{summary_page_num}]"
                        )
                        summary_item = {
                            "chunk_id": s_id,
                            "doc_id": doc_id,
                            "file_name": doc.file_name,
                            "doc_category": doc.doc_category,
                            "chunk_index": max_idx + 1,
                            "section_title": "结构化台账摘要",
                            "chunk_type": "structured_summary",
                            "context_prefix": s_prefix,
                            "content": summary_text,
                            "page_num": summary_page_num,
                            "bbox": [],
                            "retrieval_text": build_retrieval_text(s_prefix, summary_text),
                        }

            # 校验正文切片是否均已建立 Chroma 向量；若缺失则安全回退全量建索引
            all_base_have_chroma_id = all(c.chroma_id is not None for c in base_chunks)
            expected_base_ids = [str(c.id) for c in base_chunks]
            base_present_in_chroma = False
            if all_base_have_chroma_id:

                def _check_base_in_chroma() -> bool:
                    with self._chroma_lock:
                        collection = self._get_collection()
                        if int(collection.count()) == 0:
                            return False
                        got = collection.get(ids=expected_base_ids, include=[])
                        found = {str(x) for x in (got.get("ids") or [])}
                        return set(expected_base_ids).issubset(found)

                base_present_in_chroma = await asyncio.to_thread(_check_base_in_chroma)

            if not base_present_in_chroma:
                return await self._index_document_locked(
                    doc_id,
                    mark_audit_ids=target_audit_ids,
                    failure_status="EXTRACTED",
                )

            # 第 1 步（锁外网络 I/O）：仅对单条 structured_summary 调用 1 次 Embedding API
            summary_vector: list[float] | None = None
            summary_bm25_record: BM25ChunkRecord | None = None
            if summary_item is not None:
                emb_res = await self._embedding_provider.embed_texts(
                    [summary_item["retrieval_text"]]
                )
                if len(emb_res.vectors) != 1:
                    raise RetrievalError("摘要增量 Embedding 返回向量条数异常")
                summary_vector = emb_res.vectors[0]
                summary_bm25_record = (
                    await asyncio.to_thread(_build_bm25_records_from_raw, [summary_item])
                )[0]

            # 第 2 步（细粒度锁内局部更新 Chroma）：仅替换 structured_summary，严禁触碰正文向量
            def _sync_summary_chroma() -> None:
                with self._chroma_lock:
                    collection = self._get_collection()
                    existing = collection.get(
                        where={
                            "$and": [
                                {"doc_id": str(doc_id)},
                                {"chunk_type": "structured_summary"},
                            ]
                        },
                        include=[],
                    )
                    old_summary_ids = [str(x) for x in (existing.get("ids") or [])]
                    if old_summary_ids:
                        collection.delete(ids=old_summary_ids)
                    if summary_item is not None and summary_vector is not None:
                        collection.upsert(
                            ids=[str(summary_item["chunk_id"])],
                            embeddings=[summary_vector],
                            documents=[summary_item["retrieval_text"]],
                            metadatas=[
                                {
                                    "doc_id": str(doc_id),
                                    "chunk_id": str(summary_item["chunk_id"]),
                                    "doc_category": doc.doc_category,
                                    "chunk_type": "structured_summary",
                                    "page_num": int(summary_item["page_num"]),
                                }
                            ],
                        )

            try:
                await asyncio.to_thread(_sync_summary_chroma)
            except Exception as exc:
                raise RetrievalError(f"Chroma 摘要增量写入失败：{exc}") from exc

            # 第 3 步（CoW 局部刷新 BM25）：仅替换摘要词条（若正文不在内存则补齐，零重嵌）
            base_uuid_set = {c.id for c in base_chunks}
            if await self._bm25.has_doc_chunks(doc_id, base_uuid_set):
                await self._bm25.upsert_doc_summary(doc_id, summary_bm25_record)
            else:
                raw_base_items = [
                    {
                        "chunk_id": c.id,
                        "doc_id": doc_id,
                        "file_name": doc.file_name,
                        "doc_category": doc.doc_category,
                        "chunk_type": c.chunk_type,
                        "page_num": c.page_num,
                        "section_title": c.section_title,
                        "context_prefix": c.context_prefix,
                        "content": c.content,
                        "bbox": list(c.bbox or []),
                        "chunk_index": c.chunk_index,
                        "table_group_id": c.table_group_id,
                        "retrieval_text": build_retrieval_text(c.context_prefix, c.content),
                    }
                    for c in base_chunks
                ]
                base_bm25_records = await asyncio.to_thread(
                    _build_bm25_records_from_raw, raw_base_items
                )
                if summary_bm25_record is not None:
                    base_bm25_records.append(summary_bm25_record)
                await self._bm25.upsert_doc_records(doc_id, base_bm25_records)

            # 第 4 步（精确回写 PG 摘要切片、文档状态与审计 vector_synced）
            synced_audits = 0
            async with self._session_factory() as session, session.begin():
                await session.execute(
                    delete(DocumentChunk).where(
                        DocumentChunk.doc_id == doc_id,
                        DocumentChunk.chunk_type == "structured_summary",
                    )
                )
                if summary_item is not None:
                    session.add(
                        DocumentChunk(
                            id=summary_item["chunk_id"],
                            doc_id=doc_id,
                            chunk_index=summary_item["chunk_index"],
                            section_title=summary_item["section_title"],
                            chunk_type="structured_summary",
                            context_prefix=summary_item["context_prefix"],
                            content=summary_item["content"],
                            page_num=summary_item["page_num"],
                            bbox=[],
                            chroma_id=str(summary_item["chunk_id"]),
                        )
                    )

                await session.execute(
                    update(Document)
                    .where(Document.id == doc_id)
                    .values(status="INDEXED", error_message=None, updated_at=func.now())
                )

                if target_audit_ids:
                    audit_upd = await session.execute(
                        update(AuditLog)
                        .where(
                            AuditLog.doc_id == doc_id,
                            AuditLog.id.in_(target_audit_ids),
                            AuditLog.vector_synced.is_(False),
                        )
                        .values(vector_synced=True)
                    )
                    synced_audits = int(audit_upd.rowcount or 0)

            return DocumentIndexResponse(
                doc_id=doc_id,
                status="INDEXED",
                indexed_chunks=len(base_chunks) + (1 if summary_item is not None else 0),
                has_structured_summary=summary_item is not None,
                vector_synced_audits=synced_audits,
            )

    async def fetch_table_group_siblings(
        self,
        doc_id: uuid.UUID,
        table_group_id: str,
    ) -> list[BM25ChunkRecord]:
        """从 PG 补拉同一 (doc_id, table_group_id) 的拆分表格兄弟块（按 chunk_index 升序）。"""
        if not table_group_id:
            return []
        async with self._session_factory() as session:
            stmt = (
                select(DocumentChunk, Document.file_name, Document.doc_category)
                .join(Document, DocumentChunk.doc_id == Document.id)
                .where(
                    DocumentChunk.doc_id == doc_id,
                    DocumentChunk.table_group_id == table_group_id,
                    DocumentChunk.chunk_type == "table",
                )
                .order_by(DocumentChunk.chunk_index.asc())
            )
            rows = (await session.execute(stmt)).all()
        return [
            BM25ChunkRecord(
                chunk_id=chunk.id,
                doc_id=chunk.doc_id,
                file_name=file_name,
                doc_category=doc_category,
                chunk_type=chunk.chunk_type,
                page_num=int(chunk.page_num),
                section_title=chunk.section_title,
                context_prefix=chunk.context_prefix,
                content=chunk.content,
                bbox=list(chunk.bbox or []),
                tokens=[],
                chunk_index=int(chunk.chunk_index),
                table_group_id=chunk.table_group_id,
            )
            for chunk, file_name, doc_category in rows
        ]

    async def fetch_chunk_by_index(
        self,
        doc_id: uuid.UUID,
        chunk_index: int,
    ) -> BM25ChunkRecord | None:
        """从 PG 按 (doc_id, chunk_index) 精确补拉相邻正文/表格块（排除 structured_summary）。"""
        if chunk_index < 0:
            return None
        async with self._session_factory() as session:
            stmt = (
                select(DocumentChunk, Document.file_name, Document.doc_category)
                .join(Document, DocumentChunk.doc_id == Document.id)
                .where(
                    DocumentChunk.doc_id == doc_id,
                    DocumentChunk.chunk_index == chunk_index,
                    DocumentChunk.chunk_type != "structured_summary",
                )
            )
            row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None
        chunk, file_name, doc_category = row
        return BM25ChunkRecord(
            chunk_id=chunk.id,
            doc_id=chunk.doc_id,
            file_name=file_name,
            doc_category=doc_category,
            chunk_type=chunk.chunk_type,
            page_num=int(chunk.page_num),
            section_title=chunk.section_title,
            context_prefix=chunk.context_prefix,
            content=chunk.content,
            bbox=list(chunk.bbox or []),
            tokens=[],
            chunk_index=int(chunk.chunk_index),
            table_group_id=chunk.table_group_id,
        )

    async def sync_after_review(self, doc_id: uuid.UUID, audit_id: int) -> None:
        """
        接入 02 预留的 post_review_sync_hook：
        - 优先通过 Chunk 级增量热同步（sync_structured_summary）仅嵌入 structured_summary
          并置 vector_synced=TRUE；
        - 若外部 Embedding API 故障，不回滚已提交的人工复核台账，不删除已有正文或旧摘要向量，
          保持 EXTRACTED 与 vector_synced=FALSE 以便手动 /index 补偿。
        """
        try:
            await self.sync_structured_summary(
                doc_id,
                audit_log_ids=[audit_id],
            )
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
        若 Embedding API 失败，自动清理残余向量并置为 FAILED（可经 /retry 恢复）。
        """
        try:
            await self.index_document(doc_id)
        except Exception as exc:
            logger.warning(
                "Auto-index after extraction failed for doc=%s (marked FAILED): %s",
                doc_id,
                exc,
            )

    async def delete_document(self, doc_id: uuid.UUID) -> DocumentDeleteResponse:
        """原子清理文档：Chroma 向量 -> BM25 内存词条 -> PostgreSQL 级联删 -> 本地文件清理。"""
        async with self._get_doc_lock(doc_id):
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

            # 1. 删除 Chroma 向量（卸载至工作线程并持有写读互斥锁）
            def _delete_chroma() -> None:
                with self._chroma_lock:
                    self._get_collection().delete(where={"doc_id": str(doc_id)})

            await asyncio.to_thread(_delete_chroma)

            # 2. 移除 BM25 词条（CoW 原子切换）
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
                    await asyncio.to_thread(safe_path.unlink, missing_ok=True)
            except Exception:
                logger.warning("Could not unlink local file for deleted doc %s", doc_id)

            return DocumentDeleteResponse(
                doc_id=doc_id,
                deleted=True,
                removed_chunks=chunk_count,
            )

    @staticmethod
    def _extract_source_page_from_evidence(
        field_evidence: dict[str, Any] | None,
        chunk_page_by_idx: dict[int, int],
    ) -> int | None:
        if not isinstance(field_evidence, dict):
            return None
        pages: list[int] = []
        for ev in field_evidence.values():
            if not isinstance(ev, dict):
                continue
            bboxes = ev.get("evidence_bbox")
            if isinstance(bboxes, list):
                for box in bboxes:
                    if (
                        isinstance(box, dict)
                        and isinstance(box.get("page"), int)
                        and box["page"] >= 1
                    ):
                        pages.append(int(box["page"]))
            src_idx = ev.get("source_chunk_index")
            if isinstance(src_idx, int) and src_idx in chunk_page_by_idx:
                pages.append(chunk_page_by_idx[src_idx])
        return min(pages) if pages else None

    async def _build_approved_summary_with_page(
        self,
        session: AsyncSession,
        doc: Document,
        base_chunks: list[DocumentChunk],
    ) -> tuple[str | None, int]:
        chunk_page_by_idx = {c.chunk_index: int(c.page_num) for c in base_chunks}
        if doc.doc_category == "contract":
            ledger = (
                await session.execute(
                    select(ContractLedger).where(ContractLedger.source_doc_id == doc.id)
                )
            ).scalar_one_or_none()
            if ledger is not None and ledger.review_status in _APPROVED_REVIEW_STATUSES:
                page = (
                    self._extract_source_page_from_evidence(
                        ledger.field_evidence, chunk_page_by_idx
                    )
                    or 1
                )
                return build_contract_summary_text(doc, ledger), page
            return None, 1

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
                pages = [
                    p
                    for m in metrics
                    if (
                        p := self._extract_source_page_from_evidence(
                            m.field_evidence, chunk_page_by_idx
                        )
                    )
                    is not None
                ]
                return build_report_summary_text(doc, list(metrics)), (min(pages) if pages else 1)
            return None, 1

        return None, 1

    async def _build_approved_summary_text(
        self, session: AsyncSession, doc: Document
    ) -> str | None:
        text_val, _page = await self._build_approved_summary_with_page(session, doc, [])
        return text_val
