from __future__ import annotations

import time
import uuid
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.documents import DocCategory
from app.services.retrieval.hybrid_retriever import HybridRetriever, RetrievedEvidence

_VALID_DOC_CATEGORIES: frozenset[str] = frozenset(
    {"contract", "policy", "financial_report", "other"}
)


class DocSearchToolResult(BaseModel):
    ok: bool = True
    query: str
    layer1_refused: bool = False
    refusal_reason: str | None = None
    top_rerank_score: float | None = None
    evidences: list[RetrievedEvidence] = Field(default_factory=list)
    formatted_context: str = ""
    latency_ms: int = 0
    retrieval_debug: dict[str, Any] = Field(default_factory=dict)


class SharedEvidencePool:
    """
    单次 Agent 请求内跨多次 doc_search 调用共享的证据池：
    - 按 chunk_id 去重；
    - 递增分配全局唯一角标 [C1], [C2], ...，确保最终由 CitationVerifier 统一核验。
    """

    def __init__(self) -> None:
        self._by_chunk_id: dict[uuid.UUID, RetrievedEvidence] = {}
        self._ordered: list[RetrievedEvidence] = []

    def add_evidences(self, items: list[RetrievedEvidence]) -> list[RetrievedEvidence]:
        assigned: list[RetrievedEvidence] = []
        for item in items:
            existing = self._by_chunk_id.get(item.chunk_id)
            if existing is not None:
                assigned.append(existing)
                continue
            global_key = f"C{len(self._ordered) + 1}"
            rebound = item.model_copy(update={"cite_key": global_key})
            self._by_chunk_id[item.chunk_id] = rebound
            self._ordered.append(rebound)
            assigned.append(rebound)
        return assigned

    def all_evidences(self) -> list[RetrievedEvidence]:
        return list(self._ordered)

    def __len__(self) -> int:
        return len(self._ordered)


class DocSearchTool:
    """封装 M2 HybridRetriever 供受控 Agent 按需调用。"""

    def __init__(self, retriever: HybridRetriever) -> None:
        self._retriever = retriever

    async def search(
        self,
        *,
        query: str,
        evidence_pool: SharedEvidencePool,
        doc_ids: list[uuid.UUID] | None = None,
        doc_category: str | None = None,
        top_k: int = 5,
    ) -> DocSearchToolResult:
        start_ts = time.perf_counter()
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return DocSearchToolResult(
                ok=False,
                query="",
                layer1_refused=True,
                refusal_reason="EMPTY_QUERY",
                formatted_context="检索关键词为空，无法执行文档检索。",
                latency_ms=0,
            )

        eff_category: DocCategory | None = None
        if doc_category and doc_category in _VALID_DOC_CATEGORIES:
            eff_category = doc_category  # type: ignore[assignment]

        bounded_top_k = max(1, min(int(top_k or 5), 10))
        res = await self._retriever.retrieve(
            cleaned_query,
            doc_ids=doc_ids,
            doc_category=eff_category,
            top_k=bounded_top_k,
        )
        elapsed = max(0, int((time.perf_counter() - start_ts) * 1000))

        if res.layer1_refused or not res.evidences:
            return DocSearchToolResult(
                ok=True,
                query=cleaned_query,
                layer1_refused=True,
                refusal_reason=res.refusal_reason,
                top_rerank_score=res.top_rerank_score,
                evidences=[],
                formatted_context="未检索到高相关性文档片段（低于相关性阈值或知识库无匹配文档）。",
                latency_ms=elapsed,
                retrieval_debug=res.retrieval_debug,
            )

        assigned = evidence_pool.add_evidences(res.evidences)
        blocks: list[str] = []
        for ev in assigned:
            header = (
                f"[{ev.cite_key}] 文件: {ev.file_name} | 章节: {ev.section_title or '正文'} "
                f"| 页码: P{ev.page_num}"
            )
            blocks.append(f"{header}\n{ev.content}")

        return DocSearchToolResult(
            ok=True,
            query=cleaned_query,
            layer1_refused=False,
            top_rerank_score=res.top_rerank_score,
            evidences=assigned,
            formatted_context="\n\n".join(blocks),
            latency_ms=elapsed,
            retrieval_debug=res.retrieval_debug,
        )
