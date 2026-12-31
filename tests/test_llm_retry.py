from __future__ import annotations

import uuid

import httpx
import pytest
from pydantic import BaseModel

from app.config import Settings
from app.services.agent.llm_tools_client import GeminiToolCallingClient
from app.services.agent.runner import AgentRunner, _AgentRunState
from app.services.extraction.llm_client import GeminiLLMClient
from app.services.llm_retry import compute_retry_delay_seconds
from app.services.retrieval.clients import (
    EmbeddingResult,
    GeminiChatClient,
    RerankResult,
    RerankScoreItem,
)
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.index_manager import BM25ChunkRecord


class _DummySchema(BaseModel):
    answer: str


def test_compute_retry_delay_respects_retry_after_and_widens_429_backoff() -> None:
    # 测试环境 base_delay=0 始终立即返回 0，避免拖慢单测
    assert compute_retry_delay_seconds(0, base_delay_seconds=0.0, status_code=429) == 0.0
    assert (
        compute_retry_delay_seconds(
            0, base_delay_seconds=0.0, status_code=429, retry_after_header="5"
        )
        == 0.0
    )

    # 429 尊重合法 Retry-After 头并钳位在 [0.5, 15.0]
    assert (
        compute_retry_delay_seconds(
            0,
            base_delay_seconds=0.5,
            status_code=429,
            retry_after_header="4",
            enable_jitter=False,
        )
        == 4.0
    )
    assert (
        compute_retry_delay_seconds(
            0,
            base_delay_seconds=0.5,
            status_code=429,
            retry_after_header="120",
            enable_jitter=False,
        )
        == 15.0
    )

    # 429 无 Retry-After 头时采用加宽退避（>= 1.5s * 2^attempt），显著宽于 5xx
    d429_0 = compute_retry_delay_seconds(
        0, base_delay_seconds=0.5, status_code=429, enable_jitter=False
    )
    d429_1 = compute_retry_delay_seconds(
        1, base_delay_seconds=0.5, status_code=429, enable_jitter=False
    )
    d503_0 = compute_retry_delay_seconds(
        0, base_delay_seconds=0.5, status_code=503, enable_jitter=False
    )
    assert d429_0 == pytest.approx(1.5)
    assert d429_1 == pytest.approx(3.0)
    assert d503_0 == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_all_gemini_clients_recover_after_transient_429_with_retry_after() -> None:
    calls = {"chat": 0, "extract": 0, "tools": 0}

    def _chat_handler(request: httpx.Request) -> httpx.Response:
        calls["chat"] += 1
        if calls["chat"] <= 2:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "恢复成功"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 5,
                    "candidatesTokenCount": 3,
                    "totalTokenCount": 8,
                },
            },
        )

    def _extract_handler(request: httpx.Request) -> httpx.Response:
        calls["extract"] += 1
        if calls["extract"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": '{"answer": "ok"}'}]}}],
                "usageMetadata": {
                    "promptTokenCount": 5,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 7,
                },
            },
        )

    def _tools_handler(request: httpx.Request) -> httpx.Response:
        calls["tools"] += 1
        if calls["tools"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": "done"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 4,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 6,
                },
            },
        )

    chat_client = GeminiChatClient(
        api_key="test-key",
        model="gemini-test",
        max_retries=3,
        retry_base_delay_seconds=0.0,
        transport=httpx.MockTransport(_chat_handler),
    )
    chat_res = await chat_client.generate_text(prompt="hi")
    assert chat_res.text == "恢复成功"
    assert calls["chat"] == 3

    extract_client = GeminiLLMClient(
        api_key="test-key",
        model="gemini-test",
        max_retries=3,
        retry_base_delay_seconds=0.0,
        transport=httpx.MockTransport(_extract_handler),
    )
    ext_res = await extract_client.generate_structured(prompt="hi", response_model=_DummySchema)
    assert ext_res.data.answer == "ok"
    assert calls["extract"] == 2

    tools_client = GeminiToolCallingClient(
        api_key="test-key",
        model="gemini-test",
        max_retries=3,
        retry_base_delay_seconds=0.0,
        transport=httpx.MockTransport(_tools_handler),
    )
    tool_res = await tools_client.generate_turn(
        contents=[{"role": "user", "parts": [{"text": "hi"}]}]
    )
    assert tool_res.text == "done"
    assert calls["tools"] == 2


def test_agent_doc_search_plus_safe_calc_classified_as_hybrid_agent() -> None:
    """调用 doc_search + safe_calc（未调 SQL）应记为 HYBRID_AGENT 而非纯 RAG_ONLY。"""
    runner = AgentRunner.__new__(AgentRunner)
    from app.services.retrieval.citation_verifier import CitationVerifier

    runner._verifier = CitationVerifier(min_fuzzy_score=0.55)
    state = _AgentRunState(start_ts=0.0)
    state.doc_search_called = True
    state.sql_called = False
    state.all_doc_searches_refused = False
    state.calc_results.append({"ok": True, "result": "2.24"})
    state.final_answer = "计算倍数为 2.24 倍。"

    _ans, route_type, _summary = runner._determine_route_and_verify(state=state)
    assert route_type == "HYBRID_AGENT"


@pytest.mark.asyncio
async def test_flat_gate_skips_multi_doc_candidates_but_still_refuses_single_doc_ood() -> None:
    """
    大文档平坦门控解耦验证：
    - 当 Top-5 命中来自 >=2 份不同文档时（跨文档对比/多主体查询），跳过平坦门控放行；
    - 当 Top-5 全部来自同一份大文档且分数平坦（同主体 OOD 漂移）时，仍 100% Layer 1 短路拒答。
    """

    class _FakeEmb:
        async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
            return EmbeddingResult(vectors=[[0.1, 0.2] for _ in texts], latency_ms=1, model="stub")

    class _FakeRerank:
        async def rerank(self, *, query: str, documents: list[str], top_n: int) -> RerankResult:
            scores = [0.64, 0.62, 0.61, 0.60, 0.59]
            items = [
                RerankScoreItem(index=i, relevance_score=scores[i])
                for i in range(min(top_n, len(documents), len(scores)))
            ]
            return RerankResult(items=items, latency_ms=1, model="stub")

    class _FakeBM25:
        def __init__(self, records: list[BM25ChunkRecord]) -> None:
            self._records = records
            self._map = {r.chunk_id: r for r in records}

        async def count(self) -> int:
            return 250

        async def get_records_map(self, *, doc_ids=None, doc_category=None):
            return dict(self._map)

        async def search(self, query: str, *, top_k: int = 15, doc_ids=None, doc_category=None):
            return [
                (rec, 10.0 - idx * 0.1)
                for idx, rec in enumerate(self._records[:top_k])
            ]

    class _FakeIndexManager:
        def __init__(self, records: list[BM25ChunkRecord]) -> None:
            self.bm25_index = _FakeBM25(records)
            self._map = {r.chunk_id: r for r in records}

        async def query_chroma(
            self, query_vector, *, top_k: int = 15, doc_ids=None, doc_category=None
        ):
            return [(cid, 0.8) for cid in list(self._map.keys())[:top_k]]

    def _make_record(doc_id: uuid.UUID, idx: int) -> BM25ChunkRecord:
        return BM25ChunkRecord(
            chunk_id=uuid.uuid4(),
            doc_id=doc_id,
            file_name=f"doc_{doc_id.hex[:6]}.pdf",
            doc_category="financial_report",
            chunk_type="text",
            page_num=idx + 1,
            section_title="财务摘要",
            context_prefix="[doc]",
            content=f"财务数据段落 {idx}",
            bbox=[],
            tokens=["财务", "数据"],
            chunk_index=idx,
            table_group_id=None,
        )

    cfg = Settings(
        _env_file=None,
        rag_min_rerank_score=0.55,
        rag_flat_gate_corpus_threshold=200,
        rag_flat_gate_upper_score=0.72,
        rag_flat_gate_min_margin=0.08,
    )

    # 1. 多文档命中（3 份不同文档）-> 跳过平坦门控，不误拒答
    multi_records = [_make_record(uuid.uuid4(), i) for i in range(5)]
    retriever_multi = HybridRetriever(
        index_manager=_FakeIndexManager(multi_records),  # type: ignore[arg-type]
        embedding_provider=_FakeEmb(),
        rerank_provider=_FakeRerank(),
        settings=cfg,
    )
    res_multi = await retriever_multi.retrieve("对比几家公司营收")
    assert res_multi.layer1_refused is False
    assert res_multi.retrieval_debug["flat_gate_triggered"] is False
    assert res_multi.retrieval_debug["flat_gate_skip_reason"] == "MULTI_DOC_CANDIDATES(5)"

    # 2. 单文档大语料平坦漂移（5 块均来自同一 doc_id）-> 仍 100% Layer 1 短路拒答
    same_doc = uuid.uuid4()
    single_records = [_make_record(same_doc, i) for i in range(5)]
    retriever_single = HybridRetriever(
        index_manager=_FakeIndexManager(single_records),  # type: ignore[arg-type]
        embedding_provider=_FakeEmb(),
        rerank_provider=_FakeRerank(),
        settings=cfg,
    )
    res_single = await retriever_single.retrieve("查询未披露的细分指标")
    assert res_single.layer1_refused is True
    assert res_single.refusal_reason == "FLAT_SCORE_DISTRIBUTION_LARGE_CORPUS"
    assert res_single.retrieval_debug["flat_gate_triggered"] is True
    assert res_single.retrieval_debug["distinct_top_docs"] == 1
