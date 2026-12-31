from __future__ import annotations

import asyncio
import re
import statistics
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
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

# 常见财务与合同业务指标词表（仅用于 0-LLM 轻量多指标召回预算判定，按长度降序优先匹配）
_METRIC_ALIASES: dict[str, str] = {
    "经营活动产生的现金流量净额": "经营活动现金流量净额",
    "投资活动产生的现金流量净额": "投资活动现金流量净额",
    "筹资活动产生的现金流量净额": "筹资活动现金流量净额",
    "经营活动现金流量净额": "经营活动现金流量净额",
    "经营现金流": "经营活动现金流量净额",
    "现金流量净额": "现金流量净额",
    "归属于上市公司股东的净利润": "归母净利润",
    "归属于母公司所有者的净利润": "归母净利润",
    "归母净利润": "归母净利润",
    "扣非净利润": "扣非净利润",
    "归属于母公司所有者权益": "归母所有者权益",
    "加权平均净资产收益率": "净资产收益率",
    "净资产收益率": "净资产收益率",
    "基本每股收益": "每股收益",
    "稀释每股收益": "稀释每股收益",
    "每股收益": "每股收益",
    "货币资金": "货币资金",
    "应收票据": "应收票据",
    "应收账款": "应收账款",
    "预付款项": "预付款项",
    "其他应收款": "其他应收款",
    "存货": "存货",
    "合同资产": "合同资产",
    "流动资产合计": "流动资产合计",
    "长期股权投资": "长期股权投资",
    "固定资产": "固定资产",
    "在建工程": "在建工程",
    "无形资产": "无形资产",
    "商誉": "商誉",
    "资产总计": "资产总计",
    "总资产": "资产总计",
    "短期借款": "短期借款",
    "应付票据": "应付票据",
    "应付账款": "应付账款",
    "合同负债": "合同负债",
    "流动负债合计": "流动负债合计",
    "长期借款": "长期借款",
    "负债合计": "负债合计",
    "总负债": "负债合计",
    "所有者权益合计": "所有者权益",
    "股东权益合计": "所有者权益",
    "所有者权益": "所有者权益",
    "未分配利润": "未分配利润",
    "净资产": "净资产",
    "股本": "股本",
    "营业总收入": "营业收入",
    "营业收入": "营业收入",
    "营业总成本": "营业成本",
    "营业成本": "营业成本",
    "销售费用": "销售费用",
    "管理费用": "管理费用",
    "研发费用": "研发费用",
    "财务费用": "财务费用",
    "营业利润": "营业利润",
    "利润总额": "利润总额",
    "净利润": "净利润",
    "毛利率": "毛利率",
    "资产负债率": "资产负债率",
    "分部间抵销": "分部间抵销",
    "合同金额": "合同金额",
    "增值税税率": "税率",
    "税率": "税率",
    "违约金": "违约金",
    "住宿标准": "住宿标准",
    "伙食补助": "伙食补助",
    "市内交通费": "市内交通费",
}

_METRIC_PATTERN = re.compile(
    "|".join(re.escape(k) for k in sorted(_METRIC_ALIASES, key=len, reverse=True))
)
_ENUM_CUE_RE = re.compile(r"[、，,]|以及|分别|各自|同时|和|与|及|对比|比较")
_MULTI_SUBQ_MARKERS_RE = re.compile(r"、|以及|分别|各自|同时|是否")
_SUBQ_SPLIT_RE = re.compile(r"[？?]+")

_STATEMENT_SUFFIX = r"(?:资产负债表|利润表|现金流量表|所有者权益变动表|财务报表|报表|口径)?"
_CONJ_SEP = r"(?:以及|和|与|及|、|，|,)"

_DUAL_SCOPE_PAIRS: tuple[tuple[str, str], ...] = (
    ("合并", "母公司"),
    ("资产负债表", "利润表"),
    ("利润表", "现金流量表"),
    ("资产负债表", "现金流量表"),
)

# 跨页编号列表续段特征（规则 B：检查命中块末尾 150 字符）
_NUMBERED_LIST_TAIL_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+\.\d+|（[一二三四五六七八九十]+）|\([1-9]\)|[1-9][、.])"
)
_MAX_TABLE_SIBLING_EXPANSIONS = 2


@dataclass(frozen=True, slots=True)
class AdaptiveRecallPlan:
    """确定性零 LLM 多口径/多指标/多子问自适应召回计划。"""

    triggered: bool = False
    reasons: tuple[str, ...] = ()
    sub_queries: tuple[str, ...] = ()
    matched_metrics: tuple[str, ...] = ()
    sub_clauses: tuple[str, ...] = ()


def _strip_scope_phrase(question: str, scope_to_remove: str, scope_to_keep: str) -> str:
    """从双口径问句中剔除对立口径短语，构造保留完整语义的聚焦子问句。"""
    if scope_to_remove in {"合并", "母公司"}:
        phrase = rf"{re.escape(scope_to_remove)}{_STATEMENT_SUFFIX}"
    else:
        phrase = re.escape(scope_to_remove)

    cleaned = re.sub(rf"{_CONJ_SEP}\s*{phrase}", "", question)
    cleaned = re.sub(rf"{phrase}\s*{_CONJ_SEP}", "", cleaned)
    if cleaned == question:
        cleaned = re.sub(phrase, "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ，,、；;")
    if not cleaned or scope_to_keep not in cleaned:
        return f"{scope_to_keep} {question}".strip()
    return cleaned


def _extract_sub_question_clauses(question: str) -> list[str]:
    """将多问号复合问句拆为子问供 0-LLM 本地 BM25 增强，短子问继承首句主体防跨文档串扰。"""
    parts = [
        p.strip(" ，,、；;")
        for p in _SUBQ_SPLIT_RE.split(question)
        if len(p.strip(" ，,、；;")) >= 4
    ]
    if len(parts) < 2:
        return []
    first = parts[0]
    subject_prefix = ""
    de_pos = first.find("的")
    if 4 <= de_pos <= 32:
        subject_prefix = first[:de_pos].strip()
    clauses: list[str] = []
    for idx, part in enumerate(parts[:4]):
        if idx > 0 and subject_prefix and len(part) < 20 and subject_prefix not in part:
            clauses.append(f"{subject_prefix} {part}")
        else:
            clauses.append(part)
    return clauses


def detect_adaptive_recall_plan(question: str) -> AdaptiveRecallPlan:
    """
    轻量确定性检测（0 LLM）：
    1. 双口径/跨表并列（如同时含“合并”与“母公司”，或跨资产负债表/利润表/现金流量表）：
       触发召回预算扩展并生成 2 个并行子问句；
    2. 多指标并列（顿号/逗号/和/以及/分别连接的 ≥ 2 个财务或合同指标）：
       触发召回预算扩展与指标级本地 BM25 增强；
    3. 复合多子问（>= 2 个问号、>= 2 个“是否”或 >= 3 个并列子项连接词）：
       触发召回预算扩展（top_k 5 -> 8）与子问本地 BM25 增强，防长文档局部条款漏召回。
    """
    q = (question or "").strip()
    if not q:
        return AdaptiveRecallPlan()

    reasons: list[str] = []
    sub_queries: list[str] = []
    sub_clauses: list[str] = []

    for scope_a, scope_b in _DUAL_SCOPE_PAIRS:
        if scope_a in q and scope_b in q:
            reasons.append(f"dual_scope:{scope_a}/{scope_b}")
            sub_a = _strip_scope_phrase(q, scope_b, scope_a)
            sub_b = _strip_scope_phrase(q, scope_a, scope_b)
            for sq in (sub_a, sub_b):
                if sq and sq != q and sq not in sub_queries:
                    sub_queries.append(sq)
            break

    matched_metrics: list[str] = []
    seen_canonical: set[str] = set()
    for match in _METRIC_PATTERN.finditer(q):
        raw_term = match.group(0)
        canonical = _METRIC_ALIASES.get(raw_term, raw_term)
        if canonical not in seen_canonical:
            seen_canonical.add(canonical)
            matched_metrics.append(raw_term)

    if len(matched_metrics) >= 2 and (
        _ENUM_CUE_RE.search(q) is not None or len(matched_metrics) >= 3
    ):
        reasons.append(f"multi_metric:{len(matched_metrics)}")

    qmark_count = q.count("？") + q.count("?")
    whether_count = len(re.findall(r"是否", q))
    subq_marker_count = len(_MULTI_SUBQ_MARKERS_RE.findall(q))
    if qmark_count >= 2:
        reasons.append(f"multi_subquestion:qmarks={qmark_count}")
        sub_clauses = _extract_sub_question_clauses(q)
    elif whether_count >= 2:
        reasons.append(f"multi_subquestion:whether={whether_count}")
    elif subq_marker_count >= 3:
        reasons.append(f"multi_subquestion:enum={subq_marker_count}")

    return AdaptiveRecallPlan(
        triggered=bool(reasons),
        reasons=tuple(reasons),
        sub_queries=tuple(sub_queries),
        matched_metrics=tuple(matched_metrics),
        sub_clauses=tuple(sub_clauses),
    )


def merge_rrf_candidate_lists(
    candidate_lists: list[list[dict[str, Any]]],
    *,
    top_m: int,
) -> list[dict[str, Any]]:
    """
    多路/双口径 RRF 候选轮询归并去重：
    1. 同一 chunk_id 跨多路命中时保留最优 dense/bm25 排名与最高分、聚合 RRF 分；
    2. 采用各子路轮询保底（interleaving）+ 最高分补齐，防止单一路径挤占全部候选名额。
    """
    if not candidate_lists or top_m <= 0:
        return []

    aggregated: dict[uuid.UUID, dict[str, Any]] = {}
    for cand_list in candidate_lists:
        for item in cand_list:
            cid = item["chunk_id"]
            existing = aggregated.get(cid)
            if existing is None:
                aggregated[cid] = dict(item)
                continue
            if item["dense_rank"] is not None and (
                existing["dense_rank"] is None or item["dense_rank"] < existing["dense_rank"]
            ):
                existing["dense_rank"] = item["dense_rank"]
            if item["dense_score"] is not None and (
                existing["dense_score"] is None or item["dense_score"] > existing["dense_score"]
            ):
                existing["dense_score"] = item["dense_score"]
            if item["bm25_rank"] is not None and (
                existing["bm25_rank"] is None or item["bm25_rank"] < existing["bm25_rank"]
            ):
                existing["bm25_rank"] = item["bm25_rank"]
            if item["bm25_score"] is not None and (
                existing["bm25_score"] is None or item["bm25_score"] > existing["bm25_score"]
            ):
                existing["bm25_score"] = item["bm25_score"]
            existing["rrf_score"] = round(
                max(float(existing["rrf_score"]), float(item["rrf_score"])),
                6,
            )

    selected: list[dict[str, Any]] = []
    seen: set[uuid.UUID] = set()
    max_len = max((len(lst) for lst in candidate_lists), default=0)

    for rank_pos in range(max_len):
        for cand_list in candidate_lists:
            if rank_pos >= len(cand_list):
                continue
            cid = cand_list[rank_pos]["chunk_id"]
            if cid in seen:
                continue
            seen.add(cid)
            selected.append(aggregated[cid])
            if len(selected) >= top_m:
                return selected

    return selected


def merge_sparse_hits(
    hit_lists: list[list[tuple[uuid.UUID, float]]],
    *,
    top_k: int,
) -> list[tuple[uuid.UUID, float]]:
    """合并多指标本地 BM25 命中列表并按 chunk_id 去重（轮询保底 + 分数去重）。"""
    if not hit_lists or top_k <= 0:
        return []
    best_score: dict[uuid.UUID, float] = {}
    for hits in hit_lists:
        for cid, sc in hits:
            if cid not in best_score or sc > best_score[cid]:
                best_score[cid] = sc

    merged: list[tuple[uuid.UUID, float]] = []
    seen: set[uuid.UUID] = set()
    max_len = max((len(lst) for lst in hit_lists), default=0)
    for pos in range(max_len):
        for hits in hit_lists:
            if pos >= len(hits):
                continue
            cid, _sc = hits[pos]
            if cid in seen:
                continue
            seen.add(cid)
            merged.append((cid, best_score[cid]))
            if len(merged) >= top_k:
                return merged
    return merged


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
    chunk_index: int | None = None
    table_group_id: str | None = None
    expanded: bool = False
    expansion_reason: str | None = None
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
    双路混合检索 + 多口径/多指标自适应扩展 + RRF 融合 + Rerank API 重排 + Layer 1 拒答门控：
    - 仅检索 status='INDEXED' 文档（天然隔离 NEEDS_REVIEW / PARSING / FAILED）；
    - Dense（Chroma）与 Sparse（BM25+jieba）召回文本均为 context_prefix + content；
    - 大规模索引库（> rag_adaptive_pool_threshold）遇双口径或多指标问句时自动放宽 top_k
      并支持双口径拆分并行召回合并去重；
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
        base_top_k = top_k or self._settings.rag_rerank_top_k
        doc_id_set = set(doc_ids) if doc_ids else None

        if stage_callback is not None:
            await stage_callback("retrieving")

        # 检查当前已索引（status='INDEXED'）的可用切片池；若为空直接 Layer 1 拒答
        bm25_chunks = await self._index_manager.bm25_index.count()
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
                    "bm25_chunks": bm25_chunks,
                    "indexed_pool_size": 0,
                    "base_top_k": base_top_k,
                    "effective_top_k": base_top_k,
                    "adaptive_expansion_triggered": False,
                    "adaptive_expansion_reasons": [],
                    "adaptive_sub_queries": [],
                    "adaptive_pool_threshold": self._settings.rag_adaptive_pool_threshold,
                    "dense_hits": 0,
                    "bm25_hits": 0,
                    "rrf_candidates": 0,
                    "top_rerank_score": None,
                    "rerank_tail_scores": [],
                    "rerank_tail_median": None,
                    "rerank_margin": None,
                    "min_rerank_score": self._settings.rag_min_rerank_score,
                    "flat_gate_corpus_threshold": self._settings.rag_flat_gate_corpus_threshold,
                    "flat_gate_upper_score": self._settings.rag_flat_gate_upper_score,
                    "flat_gate_min_margin": self._settings.rag_flat_gate_min_margin,
                    "flat_gate_evaluated": False,
                    "flat_gate_triggered": False,
                    "refusal_reason": "EMPTY_INDEXED_CORPUS",
                },
            )

        # 确定性 0-LLM 多口径/多指标自适应召回预算判定
        plan = detect_adaptive_recall_plan(question)
        can_expand = (
            self._settings.rag_adaptive_recall_enabled
            and len(indexed_map) > self._settings.rag_adaptive_pool_threshold
            and (top_k is None or top_k == self._settings.rag_rerank_top_k)
        )
        adaptive_triggered = bool(can_expand and plan.triggered)
        if adaptive_triggered:
            effective_top_k = max(base_top_k, self._settings.rag_adaptive_expanded_top_k)
            effective_rrf_top_m = max(self._settings.rag_rrf_top_m, effective_top_k * 3)
            effective_dense_top_k = max(self._settings.rag_dense_top_k, effective_rrf_top_m)
            effective_bm25_top_k = max(self._settings.rag_bm25_top_k, effective_rrf_top_m)
        else:
            effective_top_k = base_top_k
            effective_rrf_top_m = self._settings.rag_rrf_top_m
            effective_dense_top_k = self._settings.rag_dense_top_k
            effective_bm25_top_k = self._settings.rag_bm25_top_k

        active_sub_queries = list(plan.sub_queries) if adaptive_triggered else []

        # 1 & 2 & 3. 混合召回与 RRF 融合（双口径并行拆分合并去重 vs 单问句/多指标本地 BM25 增强）
        if active_sub_queries:
            queries_to_run = [question, *active_sub_queries]
            emb_res = await self._embedding_provider.embed_texts(queries_to_run)
            query_vectors = emb_res.vectors

            async def _recall_one(
                q_text: str, q_vec: list[float] | None
            ) -> tuple[
                list[tuple[uuid.UUID, float]],
                list[tuple[uuid.UUID, float]],
                list[dict[str, Any]],
            ]:
                dense_coro = (
                    self._index_manager.query_chroma(
                        query_vector=q_vec,
                        top_k=effective_dense_top_k,
                        doc_ids=doc_id_set,
                        doc_category=doc_category,
                    )
                    if q_vec
                    else asyncio.sleep(0, result=[])
                )
                bm25_coro = (
                    self._index_manager.bm25_index.search(
                        q_text,
                        top_k=effective_bm25_top_k,
                        doc_ids=doc_id_set,
                        doc_category=doc_category,
                    )
                    if enable_bm25
                    else asyncio.sleep(0, result=[])
                )
                raw_dense, raw_bm25 = await asyncio.gather(dense_coro, bm25_coro)
                d_hits = [(cid, sc) for cid, sc in raw_dense if cid in indexed_map]
                b_hits = [(rec.chunk_id, sc) for rec, sc in raw_bm25]
                fused = rrf_fuse(
                    dense_hits=d_hits,
                    bm25_hits=b_hits,
                    rrf_k=self._settings.rag_rrf_k,
                    top_m=effective_rrf_top_m,
                )
                return d_hits, b_hits, fused

            branch_results = await asyncio.gather(
                *(
                    _recall_one(
                        q_text,
                        query_vectors[idx] if idx < len(query_vectors) else None,
                    )
                    for idx, q_text in enumerate(queries_to_run)
                )
            )
            dense_union_ids = {cid for d_hits, _, _ in branch_results for cid, _ in d_hits}
            bm25_union_ids = {cid for _, b_hits, _ in branch_results for cid, _ in b_hits}
            dense_hits_count = len(dense_union_ids)
            bm25_hits_count = len(bm25_union_ids)
            # 子口径优先轮询归并，再由完整问句补齐，确保双口径切片均进入重排池
            ordered_lists = [res[2] for res in branch_results[1:]] + [branch_results[0][2]]
            rrf_candidates = merge_rrf_candidate_lists(
                ordered_lists,
                top_m=effective_rrf_top_m,
            )
        else:
            emb_res = await self._embedding_provider.embed_texts([question])
            query_vector = emb_res.vectors[0] if emb_res.vectors else []
            raw_dense_hits = (
                await self._index_manager.query_chroma(
                    query_vector=query_vector,
                    top_k=effective_dense_top_k,
                    doc_ids=doc_id_set,
                    doc_category=doc_category,
                )
                if query_vector
                else []
            )
            dense_hits = [(cid, sc) for cid, sc in raw_dense_hits if cid in indexed_map]

            if enable_bm25:
                extra_sparse_queries: list[str] = []
                if adaptive_triggered:
                    if len(plan.sub_clauses) >= 2:
                        extra_sparse_queries.extend(plan.sub_clauses[:4])
                    if len(plan.matched_metrics) >= 2:
                        extra_sparse_queries.extend(plan.matched_metrics[:4])
                dedup_extra = list(dict.fromkeys(extra_sparse_queries))[:5]
                if dedup_extra:
                    sparse_queries = [question, *dedup_extra]
                    bm25_lists = await asyncio.gather(
                        *(
                            self._index_manager.bm25_index.search(
                                sq,
                                top_k=effective_bm25_top_k,
                                doc_ids=doc_id_set,
                                doc_category=doc_category,
                            )
                            for sq in sparse_queries
                        )
                    )
                    bm25_hits = merge_sparse_hits(
                        [[(rec.chunk_id, sc) for rec, sc in lst] for lst in bm25_lists],
                        top_k=effective_bm25_top_k,
                    )
                else:
                    bm25_raw = await self._index_manager.bm25_index.search(
                        question,
                        top_k=effective_bm25_top_k,
                        doc_ids=doc_id_set,
                        doc_category=doc_category,
                    )
                    bm25_hits = [(rec.chunk_id, sc) for rec, sc in bm25_raw]
            else:
                bm25_hits = []

            dense_hits_count = len(dense_hits)
            bm25_hits_count = len(bm25_hits)
            rrf_candidates = rrf_fuse(
                dense_hits=dense_hits,
                bm25_hits=bm25_hits,
                rrf_k=self._settings.rag_rrf_k,
                top_m=effective_rrf_top_m,
            )

        if not rrf_candidates:
            return HybridRetrievalResult(
                evidences=[],
                top_rerank_score=None,
                layer1_refused=True,
                refusal_reason="NO_CANDIDATES_RETRIEVED",
                retrieval_debug={
                    "bm25_chunks": bm25_chunks,
                    "indexed_pool_size": len(indexed_map),
                    "base_top_k": base_top_k,
                    "effective_top_k": effective_top_k,
                    "adaptive_expansion_triggered": adaptive_triggered,
                    "adaptive_expansion_reasons": list(plan.reasons) if adaptive_triggered else [],
                    "adaptive_sub_queries": active_sub_queries,
                    "adaptive_pool_threshold": self._settings.rag_adaptive_pool_threshold,
                    "dense_hits": dense_hits_count,
                    "bm25_hits": bm25_hits_count,
                    "rrf_candidates": 0,
                    "embedding_latency_ms": emb_res.latency_ms,
                    "top_rerank_score": None,
                    "rerank_tail_scores": [],
                    "rerank_tail_median": None,
                    "rerank_margin": None,
                    "min_rerank_score": self._settings.rag_min_rerank_score,
                    "flat_gate_corpus_threshold": self._settings.rag_flat_gate_corpus_threshold,
                    "flat_gate_upper_score": self._settings.rag_flat_gate_upper_score,
                    "flat_gate_min_margin": self._settings.rag_flat_gate_min_margin,
                    "flat_gate_evaluated": False,
                    "flat_gate_triggered": False,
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
                        chunk_index=rec.chunk_index,
                        table_group_id=rec.table_group_id,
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
                        chunk_index=rec.chunk_index,
                        table_group_id=rec.table_group_id,
                        dense_rank=rrf_info["dense_rank"],
                        dense_score=rrf_info["dense_score"],
                        bm25_rank=rrf_info["bm25_rank"],
                        bm25_score=rrf_info["bm25_score"],
                        rrf_score=rrf_info["rrf_score"],
                        rerank_score=round(fallback_score, 6),
                    )
                )

        sorted_scores = sorted((ev.rerank_score for ev in evidences), reverse=True)
        top_rerank = sorted_scores[0] if sorted_scores else None
        tail_scores = sorted_scores[1:5]
        rerank_tail_median = (
            round(float(statistics.median(tail_scores)), 6) if tail_scores else None
        )
        rerank_margin = (
            round(float(top_rerank - rerank_tail_median), 6)
            if (top_rerank is not None and rerank_tail_median is not None)
            else None
        )

        flat_gate_evaluated = False
        flat_gate_triggered = False
        flat_gate_skip_reason: str | None = None
        refusal_reason: str | None = None
        distinct_top_docs = len({ev.doc_id for ev in evidences[:5]})

        if enable_layer1_refusal:
            min_sc = self._settings.rag_min_rerank_score
            if not evidences or top_rerank is None:
                layer1_refused = True
                refusal_reason = "RERANK_EMPTY"
            elif top_rerank < min_sc:
                layer1_refused = True
                refusal_reason = f"TOP_RERANK_BELOW_THRESHOLD({top_rerank:.4f}<{min_sc:.4f})"
            else:
                layer1_refused = False
                # v1.5 大文档分布感知 Layer 1 门控（v1.5.5 解除多文档/多指标误杀耦合）：
                # 该门控专为“单份大年报同主体库外题（全部 Top-5 均来自同一文档且分数平坦）”设计；
                # 若 Top-5 命中跨越 >=2 份不同文档或已触发多指标/双口径自适应召回，则平坦分布反映
                # 跨文档/多子项并列命中，放行交由 Layer 2 LLM 严格核证而非 Layer 1 盲目短路。
                if (
                    enable_rerank
                    and bm25_chunks > self._settings.rag_flat_gate_corpus_threshold
                    and min_sc <= top_rerank < self._settings.rag_flat_gate_upper_score
                    and rerank_margin is not None
                ):
                    if distinct_top_docs >= 2:
                        flat_gate_skip_reason = f"MULTI_DOC_CANDIDATES({distinct_top_docs})"
                    elif adaptive_triggered:
                        flat_gate_skip_reason = "ADAPTIVE_MULTI_QUERY"
                    else:
                        flat_gate_evaluated = True
                        if rerank_margin < self._settings.rag_flat_gate_min_margin:
                            flat_gate_triggered = True
                            layer1_refused = True
                            refusal_reason = "FLAT_SCORE_DISTRIBUTION_LARGE_CORPUS"
        else:
            layer1_refused = not evidences
            if layer1_refused:
                refusal_reason = "RERANK_EMPTY"

        # 5. 受控上下文扩展（严格在 Rerank 与 Layer 1 拒答门控通过之后执行；拒答路径 0 扩展）
        expanded_debug: list[dict[str, Any]] = []
        if not layer1_refused and evidences:
            evidences, expanded_debug = await self._expand_context_evidences(evidences)

        debug_payload: dict[str, Any] = {
            "bm25_chunks": bm25_chunks,
            "indexed_pool_size": len(indexed_map),
            "base_top_k": base_top_k,
            "effective_top_k": effective_top_k,
            "adaptive_expansion_triggered": adaptive_triggered,
            "adaptive_expansion_reasons": list(plan.reasons) if adaptive_triggered else [],
            "adaptive_sub_queries": active_sub_queries,
            "adaptive_pool_threshold": self._settings.rag_adaptive_pool_threshold,
            "dense_hits": dense_hits_count,
            "bm25_hits": bm25_hits_count,
            "rrf_candidates": len(rrf_candidates),
            "rerank_returned": len(evidences) - len(expanded_debug),
            "expanded_chunks": expanded_debug,
            "embedding_latency_ms": emb_res.latency_ms,
            "rerank_latency_ms": rerank_latency_ms,
            "enable_bm25": enable_bm25,
            "enable_rerank": enable_rerank,
            "enable_layer1_refusal": enable_layer1_refusal,
            "top_rerank_score": top_rerank,
            "rerank_tail_scores": tail_scores,
            "rerank_tail_median": rerank_tail_median,
            "rerank_margin": rerank_margin,
            "min_rerank_score": self._settings.rag_min_rerank_score,
            "flat_gate_corpus_threshold": self._settings.rag_flat_gate_corpus_threshold,
            "flat_gate_upper_score": self._settings.rag_flat_gate_upper_score,
            "flat_gate_min_margin": self._settings.rag_flat_gate_min_margin,
            "flat_gate_evaluated": flat_gate_evaluated,
            "flat_gate_triggered": flat_gate_triggered,
            "flat_gate_skip_reason": flat_gate_skip_reason,
            "distinct_top_docs": distinct_top_docs,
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

    async def _expand_context_evidences(
        self,
        base_evidences: list[RetrievedEvidence],
    ) -> tuple[list[RetrievedEvidence], list[dict[str, Any]]]:
        """
        检索后受控上下文扩展（保持按页封口 0 错页，每个扩展块独立分配 [C#] 与原始 page_num/bbox）：
        - 规则 A：命中拆分表格块（table_group_id 非空）时，优先补拉同表第 1 块及相邻 ±1 块，
          单表最多 2 块；
        - 规则 B：命中页尾块（chunk_index+1 位于 page_num+1）且末尾 150 字含编号列表特征时，
          自动补拉同文档 chunk_index+1（下一页首块）；
        - 严格受 rag_context_expansion_max_chars（默认 2500）总字符硬预算约束，按原命中块
          rerank_score 从高到低分配，超限即停。
        """
        max_chars = int(self._settings.rag_context_expansion_max_chars)
        if max_chars <= 0 or not base_evidences:
            return base_evidences, []

        fetch_siblings = getattr(self._index_manager, "fetch_table_group_siblings", None)
        fetch_by_index = getattr(self._index_manager, "fetch_chunk_by_index", None)
        if fetch_siblings is None and fetch_by_index is None:
            return base_evidences, []

        seen_ids: set[uuid.UUID] = {ev.chunk_id for ev in base_evidences}
        ordered_hits = sorted(base_evidences, key=lambda e: e.rerank_score, reverse=True)
        expanded_evidences: list[RetrievedEvidence] = []
        expanded_debug: list[dict[str, Any]] = []
        added_chars = 0
        budget_exhausted = False
        table_added_cnt: dict[tuple[uuid.UUID, str], int] = {}

        def _try_append(
            rec: BM25ChunkRecord,
            *,
            reason: str,
            source_cite_key: str,
        ) -> bool:
            nonlocal added_chars, budget_exhausted
            if rec.chunk_id in seen_ids:
                return False
            content_len = len(rec.content)
            if added_chars + content_len > max_chars:
                budget_exhausted = True
                return False
            next_cite_key = f"C{len(base_evidences) + len(expanded_evidences) + 1}"
            seen_ids.add(rec.chunk_id)
            added_chars += content_len
            expanded_evidences.append(
                RetrievedEvidence(
                    cite_key=next_cite_key,
                    chunk_id=rec.chunk_id,
                    doc_id=rec.doc_id,
                    file_name=rec.file_name,
                    doc_category=rec.doc_category,
                    chunk_type=rec.chunk_type,
                    page_num=rec.page_num,
                    section_title=rec.section_title,
                    context_prefix=rec.context_prefix,
                    content=rec.content,
                    bbox=list(rec.bbox),
                    chunk_index=rec.chunk_index,
                    table_group_id=rec.table_group_id,
                    expanded=True,
                    expansion_reason=reason,
                    rerank_score=0.0,
                )
            )
            expanded_debug.append(
                {
                    "cite_key": next_cite_key,
                    "chunk_id": str(rec.chunk_id),
                    "doc_id": str(rec.doc_id),
                    "file_name": rec.file_name,
                    "page_num": rec.page_num,
                    "chunk_index": rec.chunk_index,
                    "table_group_id": rec.table_group_id,
                    "reason": reason,
                    "source_cite_key": source_cite_key,
                    "chars": content_len,
                }
            )
            return True

        for hit in ordered_hits:
            if budget_exhausted:
                break

            # 规则 A：同表兄弟块扩展（优先表第 1 块，再 chunk_index ± 1，单表最多 2 块）
            if hit.table_group_id and fetch_siblings is not None:
                group_key = (hit.doc_id, hit.table_group_id)
                already_for_table = table_added_cnt.get(group_key, 0)
                if already_for_table < _MAX_TABLE_SIBLING_EXPANSIONS:
                    siblings: list[BM25ChunkRecord] = await fetch_siblings(
                        hit.doc_id, hit.table_group_id
                    )
                    if siblings:
                        prioritized: list[BM25ChunkRecord] = []
                        first_sib = siblings[0]
                        if first_sib.chunk_id != hit.chunk_id:
                            prioritized.append(first_sib)
                        if hit.chunk_index is not None:
                            for target_idx in (hit.chunk_index - 1, hit.chunk_index + 1):
                                for sib in siblings:
                                    if (
                                        sib.chunk_index == target_idx
                                        and sib.chunk_id not in {p.chunk_id for p in prioritized}
                                        and sib.chunk_id != hit.chunk_id
                                    ):
                                        prioritized.append(sib)
                        for sib in prioritized:
                            if table_added_cnt.get(group_key, 0) >= _MAX_TABLE_SIBLING_EXPANSIONS:
                                break
                            if _try_append(
                                sib,
                                reason="table_sibling",
                                source_cite_key=hit.cite_key,
                            ):
                                table_added_cnt[group_key] = (
                                    table_added_cnt.get(group_key, 0) + 1
                                )
                            if budget_exhausted:
                                break

            if budget_exhausted:
                break

            # 规则 B：跨页编号列表续段扩展（仅当 chunk_index + 1 位于 page_num + 1）
            if (
                fetch_by_index is not None
                and hit.chunk_index is not None
                and hit.chunk_type != "structured_summary"
                and _NUMBERED_LIST_TAIL_RE.search(hit.content[-150:])
            ):
                next_rec: BM25ChunkRecord | None = await fetch_by_index(
                    hit.doc_id, hit.chunk_index + 1
                )
                if next_rec is not None and next_rec.page_num == hit.page_num + 1:
                    _try_append(
                        next_rec,
                        reason="cross_page_list_continuation",
                        source_cite_key=hit.cite_key,
                    )

        if not expanded_evidences:
            return base_evidences, []
        return [*base_evidences, *expanded_evidences], expanded_debug
