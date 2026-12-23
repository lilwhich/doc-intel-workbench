from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.services.retrieval.clients import EmbeddingProvider, RerankProvider
from app.services.retrieval.index_manager import (
    BM25ChunkRecord,
    IndexManager,
    build_retrieval_text,
)

StageCallback = Callable[[str], Awaitable[None]]


class RetrievedEvidence(BaseModel):
    cite_key: str
    chunk_id: uuid.UUID
    doc_id: uuid.UUID
    file_name: str
    doc_category: str
    chunk_type: str
    page_num: int
    section_title: str = ""
    context_prefix: str = ""
    content: str
    bbox: list[dict[str, Any]] = Field(default_factory=list)
    dense_rank: int | None = None
    dense_score: float | None = None
    bm25_rank: int | None = None
    bm25_score: float | None = None
    rrf_score: float = 0.0
    rerank_score: float = 0.0


class HybridRetrievalResult(BaseModel):
    evidences: list[RetrievedEvidence] = Field(default_factory=list)
    top_rerank_score: float | None = None
    layer1_refused: bool = False
    refusal_reason: str | None = None
    retrieval_debug: dict[str, Any] = Field(default_factory=dict)


def rrf_fuse(
    *,
    dense_hits: list[tuple[uuid.UUID, float]],
    bm25_hits: list[tuple[uuid.UUID, float]],
    rrf_k: int = 60,
    top_m: int = 15,
) -> list[dict[str, Any]]:
    """
    标准 RRF 倒数排名融合：score = sum(1 / (k + rank))（rank 为 1-based）。
    合并两路结果并保留各路排名、原始分与融合分。
    """
    fused: dict[uuid.UUID, dict[str, Any]] = {}

    for rank_idx, (cid, score) in enumerate(dense_hits, start=1):
        entry = fused.setdefault(
            cid,
            {
                "chunk_id": cid,
                "dense_rank": None,
                "dense_score": None,
                "bm25_rank": None,
                "bm25_score": None,
                "rrf_score": 0.0,
            },
        )
        entry["dense_rank"] = rank_idx
        entry["dense_score"] = round(float(score), 6)
        entry["rrf_score"] += 1.0 / (rrf_k + rank_idx)

    for rank_idx, (cid, score) in enumerate(bm25_hits, start=1):
        entry = fused.setdefault(
            cid,
            {
                "chunk_id": cid,
                "dense_rank": None,
                "dense_score": None,
                "bm25_rank": None,
                "bm25_score": None,
                "rrf_score": 0.0,
            },
        )
        entry["bm25_rank"] = rank_idx
        entry["bm25_score"] = round(float(score), 6)
        entry["rrf_score"] += 1.0 / (rrf_k + rank_idx)

    ordered = sorted(
        fused.values(),
        key=lambda item: (
            item["rrf_score"],
            -(item["bm25_rank"] or 999999),
            -(item["dense_rank"] or 999999),
        ),
        reverse=True,
    )
    for item in ordered:
        item["rrf_score"] = round(float(item["rrf_score"]), 6)
    return ordered[:top_m]


class HybridRetriever:
    """
    双路混合检索 + RRF 融合 + Rerank API 重排 + Layer 1 拒答门控：
    - 仅检索 status='INDEXED' 文档（天然隔离 NEEDS_REVIEW / PARSING / FAILED）；
    - Dense（Chroma）与 Sparse（BM25+jieba）召回文本均为 context_prefix + content；
    - 候选为空或最高 rerank_score < rag_min_rerank_score 时直接 Layer 1 短路拒答。
    """

    def __init__(
        self,
        *,
        index_manager: IndexManager,
        embedding_provider: EmbeddingProvider,
        rerank_provider: RerankProvider,
        settings: Settings | None = None,
    ) -> None:
        self._index_manager = index_manager
        self._embedding_provider = embedding_provider
        self._rerank_provider = rerank_provider
        self._settings = settings or get_settings()

    async def retrieve(
        self,
        question: str,
        *,
        doc_ids: list[uuid.UUID] | None = None,
        doc_category: str | None = None,
        top_k: int | None = None,
        stage_callback: StageCallback | None = None,
        enable_bm25: bool = True,
        enable_rerank: bool = True,
        enable_layer1_refusal: bool = True,
    ) -> HybridRetrievalResult:
        effective_top_k = top_k or self._settings.rag_rerank_top_k
        doc_id_set = set(doc_ids) if doc_ids else None

        if stage_callback is not None:
            await stage_callback("retrieving")

        # 检查当前已索引（status='INDEXED'）的可用切片池；若为空直接 Layer 1 拒答
        indexed_map: dict[uuid.UUID, BM25ChunkRecord] = (
            await self._index_manager.bm25_index.get_records_map(
                doc_ids=doc_id_set,
                doc_category=doc_category,
            )
        )
        if not indexed_map:
            return HybridRetrievalResult(
                evidences=[],
                top_rerank_score=None,
                layer1_refused=True,
                refusal_reason="EMPTY_INDEXED_CORPUS",
                retrieval_debug={
                    "indexed_pool_size": 0,
                    "dense_hits": 0,
                    "bm25_hits": 0,
                    "rrf_candidates": 0,
                    "top_rerank_score": None,
                    "min_rerank_score": self._settings.rag_min_rerank_score,
                    "refusal_reason": "EMPTY_INDEXED_CORPUS",
                },
            )

        # 1. Dense 路：query 向量化 + Chroma 检索（并与 INDEXED 事实源取交集防越权）
        emb_res = await self._embedding_provider.embed_texts([question])
        query_vector = emb_res.vectors[0] if emb_res.vectors else []
        raw_dense_hits = (
            await self._index_manager.query_chroma(
                query_vector=query_vector,
                top_k=self._settings.rag_dense_top_k,
                doc_ids=doc_id_set,
                doc_category=doc_category,
            )
            if query_vector
            else []
        )
        dense_hits = [(cid, sc) for cid, sc in raw_dense_hits if cid in indexed_map]

        # 2. Sparse 路：BM25 + jieba 检索（已过滤 0 分无关块；消融 V1 可显式关闭）
        if enable_bm25:
            bm25_raw = await self._index_manager.bm25_index.search(
                question,
                top_k=self._settings.rag_bm25_top_k,
                doc_ids=doc_id_set,
                doc_category=doc_category,
            )
            bm25_hits = [(rec.chunk_id, sc) for rec, sc in bm25_raw]
        else:
            bm25_hits = []

        # 3. RRF 倒数排名融合
        rrf_candidates = rrf_fuse(
            dense_hits=dense_hits,
            bm25_hits=bm25_hits,
            rrf_k=self._settings.rag_rrf_k,
            top_m=self._settings.rag_rrf_top_m,
        )

        if not rrf_candidates:
            return HybridRetrievalResult(
                evidences=[],
                top_rerank_score=None,
                layer1_refused=True,
                refusal_reason="NO_CANDIDATES_RETRIEVED",
                retrieval_debug={
                    "indexed_pool_size": len(indexed_map),
                    "dense_hits": len(dense_hits),
                    "bm25_hits": len(bm25_hits),
                    "rrf_candidates": 0,
                    "embedding_latency_ms": emb_res.latency_ms,
                    "top_rerank_score": None,
                    "min_rerank_score": self._settings.rag_min_rerank_score,
                    "refusal_reason": "NO_CANDIDATES_RETRIEVED",
                },
            )

        # 4. Rerank API 重排（送入 context_prefix + content；消融 V1/V2 可显式关闭）
        candidate_records = [indexed_map[item["chunk_id"]] for item in rrf_candidates]
        evidences: list[RetrievedEvidence] = []
        rerank_latency_ms = 0

        if enable_rerank:
            if stage_callback is not None:
                await stage_callback("reranking")

            rerank_docs = [
                build_retrieval_text(rec.context_prefix, rec.content) for rec in candidate_records
            ]
            rerank_res = await self._rerank_provider.rerank(
                query=question,
                documents=rerank_docs,
                top_n=min(effective_top_k, len(rerank_docs)),
            )
            rerank_latency_ms = rerank_res.latency_ms

            for rank_idx, rr_item in enumerate(rerank_res.items[:effective_top_k], start=1):
                rec = candidate_records[rr_item.index]
                rrf_info = rrf_candidates[rr_item.index]
                evidences.append(
                    RetrievedEvidence(
                        cite_key=f"C{rank_idx}",
                        chunk_id=rec.chunk_id,
                        doc_id=rec.doc_id,
                        file_name=rec.file_name,
                        doc_category=rec.doc_category,
                        chunk_type=rec.chunk_type,
                        page_num=rec.page_num,
                        section_title=rec.section_title,
                        context_prefix=rec.context_prefix,
                        content=rec.content,
                        bbox=rec.bbox,
                        dense_rank=rrf_info["dense_rank"],
                        dense_score=rrf_info["dense_score"],
                        bm25_rank=rrf_info["bm25_rank"],
                        bm25_score=rrf_info["bm25_score"],
                        rrf_score=rrf_info["rrf_score"],
                        rerank_score=round(float(rr_item.relevance_score), 6),
                    )
                )
        else:
            paired = zip(
                candidate_records[:effective_top_k],
                rrf_candidates[:effective_top_k],
                strict=True,
            )
            for rank_idx, (rec, rrf_info) in enumerate(paired, start=1):
                fallback_score = (
                    float(rrf_info["dense_score"])
                    if (not enable_bm25 and rrf_info["dense_score"] is not None)
                    else float(rrf_info["rrf_score"])
                )
                evidences.append(
                    RetrievedEvidence(
                        cite_key=f"C{rank_idx}",
                        chunk_id=rec.chunk_id,
                        doc_id=rec.doc_id,
                        file_name=rec.file_name,
                        doc_category=rec.doc_category,
                        chunk_type=rec.chunk_type,
                        page_num=rec.page_num,
                        section_title=rec.section_title,
                        context_prefix=rec.context_prefix,
                        content=rec.content,
                        bbox=rec.bbox,
                        dense_rank=rrf_info["dense_rank"],
                        dense_score=rrf_info["dense_score"],
                        bm25_rank=rrf_info["bm25_rank"],
                        bm25_score=rrf_info["bm25_score"],
                        rrf_score=rrf_info["rrf_score"],
                        rerank_score=round(fallback_score, 6),
                    )
                )

        top_rerank = max((ev.rerank_score for ev in evidences), default=None)
        if enable_layer1_refusal:
            layer1_refused = (
                not evidences
                or top_rerank is None
                or top_rerank < self._settings.rag_min_rerank_score
            )
        else:
            layer1_refused = not evidences

        refusal_reason = None
        if layer1_refused:
            min_sc = self._settings.rag_min_rerank_score
            refusal_reason = (
                "RERANK_EMPTY"
                if top_rerank is None
                else f"TOP_RERANK_BELOW_THRESHOLD({top_rerank:.4f}<{min_sc:.4f})"
            )

        debug_payload: dict[str, Any] = {
            "indexed_pool_size": len(indexed_map),
            "dense_hits": len(dense_hits),
            "bm25_hits": len(bm25_hits),
            "rrf_candidates": len(rrf_candidates),
            "rerank_returned": len(evidences),
            "embedding_latency_ms": emb_res.latency_ms,
            "rerank_latency_ms": rerank_latency_ms,
            "enable_bm25": enable_bm25,
            "enable_rerank": enable_rerank,
            "enable_layer1_refusal": enable_layer1_refusal,
            "top_rerank_score": top_rerank,
            "min_rerank_score": self._settings.rag_min_rerank_score,
            "layer1_refused": layer1_refused,
            "refusal_reason": refusal_reason,
            "candidates": [
                {
                    "cite_key": ev.cite_key,
                    "chunk_id": str(ev.chunk_id),
                    "doc_id": str(ev.doc_id),
                    "file_name": ev.file_name,
                    "page_num": ev.page_num,
                    "chunk_type": ev.chunk_type,
                    "dense_rank": ev.dense_rank,
                    "dense_score": ev.dense_score,
                    "bm25_rank": ev.bm25_rank,
                    "bm25_score": ev.bm25_score,
                    "rrf_score": ev.rrf_score,
                    "rerank_score": ev.rerank_score,
                }
                for ev in evidences
            ],
        }

        return HybridRetrievalResult(
            evidences=evidences,
            top_rerank_score=top_rerank,
            layer1_refused=layer1_refused,
            refusal_reason=refusal_reason,
            retrieval_debug=debug_payload,
        )
