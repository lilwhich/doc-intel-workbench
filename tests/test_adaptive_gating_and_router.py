from __future__ import annotations

import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import QueryTrace
from app.db.session import DatabaseManager
from app.main import create_app
from app.schemas.chat import ChatRequest
from app.services.agent.intent_router import decide_route
from app.services.chat_dispatch import resolve_path
from app.services.ingestion.ocr_router import StubOCRProvider
from app.services.retrieval.clients import RerankResult, RerankScoreItem
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.index_manager import IndexManager
from app.services.retrieval.rag_service import RAGService
from tests.test_agent_runner import (
    ScriptedToolClient,
    _fc_turn,
    _seed_cross_source_data,
    _text_turn,
)
from tests.test_hybrid_retriever import (
    DeterministicEmbeddingStub,
    KeywordRerankStub,
    _seed_doc_with_chunks,
)
from tests.test_refusal_and_sse import StubChatClient


class ScriptedScoreRerankStub:
    """按给定降序分数列表回放真实 Rerank 分数分布（仅替代外部 Rerank HTTP）。"""

    def __init__(self, scores: list[float]) -> None:
        self._scores = list(scores)
        self.calls: int = 0

    async def rerank(
        self,
        *,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> RerankResult:
        self.calls += 1
        limit = min(top_n, len(documents), len(self._scores))
        items = [
            RerankScoreItem(index=idx, relevance_score=self._scores[idx])
            for idx in range(limit)
        ]
        items.sort(key=lambda item: item.relevance_score, reverse=True)
        return RerankResult(items=items, latency_ms=5, model="stub-rerank-dist")


async def _seed_large_corpus(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
    *,
    num_chunks: int,
) -> tuple[Settings, IndexManager, DeterministicEmbeddingStub]:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_min_rerank_score=0.55,
        rag_flat_gate_corpus_threshold=200,
        rag_flat_gate_upper_score=0.72,
        rag_flat_gate_min_margin=0.08,
    )
    emb = DeterministicEmbeddingStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    chunks = [
        (
            f"年报章节{i}",
            f"南方黑芝麻2024年年度报告第{i}段：营业收入与合并报表财务附注说明，合同违约条款参考。",
            (i // 3) + 1,
        )
        for i in range(num_chunks)
    ]
    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name=f"large_report_{num_chunks}.pdf",
        doc_category="financial_report",
        status="EXTRACTED",
        chunks=chunks,
    )
    await idx_mgr.index_document(doc_id)
    assert await idx_mgr.bm25_index.count() == num_chunks
    return settings, idx_mgr, emb


# ---------------- 正向用例 ----------------


@pytest.mark.asyncio
async def test_large_corpus_peaked_gray_zone_passes_flat_gate(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings, idx_mgr, emb = await _seed_large_corpus(
        tmp_path, pg_test_db_url, db_manager, num_chunks=210
    )
    # top1=0.66，median(0.55, 0.54, 0.52, 0.50)=0.53 -> margin=0.13 >= 0.08 -> 放行
    rr = ScriptedScoreRerankStub([0.66, 0.55, 0.54, 0.52, 0.50])
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    res = await retriever.retrieve("南方黑芝麻2024年营业收入附注")
    assert res.layer1_refused is False
    assert res.refusal_reason is None
    assert res.retrieval_debug["bm25_chunks"] == 210
    assert res.retrieval_debug["flat_gate_evaluated"] is True
    assert res.retrieval_debug["flat_gate_triggered"] is False
    assert res.retrieval_debug["rerank_tail_median"] == pytest.approx(0.53)
    assert res.retrieval_debug["rerank_margin"] == pytest.approx(0.13)


@pytest.mark.asyncio
async def test_large_corpus_high_confidence_above_072_bypasses_flat_gate(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings, idx_mgr, emb = await _seed_large_corpus(
        tmp_path, pg_test_db_url, db_manager, num_chunks=205
    )
    # top1=0.84 >= 0.72，即使平坦也不应触发灰区平坦门控
    rr = ScriptedScoreRerankStub([0.84, 0.83, 0.82, 0.81, 0.80])
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    res = await retriever.retrieve("南方黑芝麻营业收入")
    assert res.layer1_refused is False
    assert res.retrieval_debug["flat_gate_evaluated"] is False
    assert res.retrieval_debug["flat_gate_triggered"] is False


@pytest.mark.asyncio
async def test_small_corpus_at_or_below_200_chunks_does_not_trigger_flat_gate(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings, idx_mgr, emb = await _seed_large_corpus(
        tmp_path, pg_test_db_url, db_manager, num_chunks=12
    )
    rr = ScriptedScoreRerankStub([0.62, 0.61, 0.60, 0.59, 0.58])
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    res = await retriever.retrieve("南方黑芝麻营业收入")
    assert res.layer1_refused is False
    assert res.retrieval_debug["bm25_chunks"] == 12
    assert res.retrieval_debug["flat_gate_evaluated"] is False
    assert res.retrieval_debug["flat_gate_triggered"] is False


def test_router_default_policy_is_conservative_slow_and_emits_full_audit_fields() -> None:
    default_cfg = Settings(_env_file=None)
    assert default_cfg.router_borderline_policy == "conservative_slow"

    # 灰区样本：fast 策略保持 fast，conservative_slow 策略升级 slow
    borderline_q = "有没有哪几家供应商的单子现在还卡在人工确认环节没放行？"
    d_fast = decide_route(borderline_q, borderline_policy="fast")
    d_cons = decide_route(borderline_q, borderline_policy="conservative_slow")

    assert d_fast["raw_decision"] == "fast"
    assert d_fast["borderline"] is True
    assert d_fast["policy_applied"] == "fast"
    assert d_fast["final_route"] == "fast"
    assert d_fast["path"] == "fast"

    assert d_cons["raw_decision"] == "fast"
    assert d_cons["borderline"] is True
    assert d_cons["policy_applied"] == "conservative_slow"
    assert d_cons["final_route"] == "slow"
    assert d_cons["path"] == "slow"

    # 非灰区快路径样本在两种策略下均保持 fast
    clear_fast_q = "南方黑芝麻2024年年报的审计机构是哪家？"
    d_cf = decide_route(clear_fast_q, borderline_policy="conservative_slow")
    assert d_cf["raw_decision"] == "fast"
    assert d_cf["borderline"] is False
    assert d_cf["final_route"] == "fast"


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_large_corpus_flat_gray_zone_refuses_with_zero_llm_calls_and_persists_debug(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    """bm25_chunks > 200 且 top1 在 [0.55, 0.72) 且 margin < 0.08 -> Layer 1 零 LLM 短路拒答。"""
    settings, idx_mgr, emb = await _seed_large_corpus(
        tmp_path, pg_test_db_url, db_manager, num_chunks=210
    )
    # top1=0.64，median(0.62, 0.61, 0.60, 0.59)=0.605 -> margin=0.035 < 0.08 -> 短路拒答
    rr = ScriptedScoreRerankStub([0.64, 0.62, 0.61, 0.60, 0.59])
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    chat_client = StubChatClient(chunks=["不应被调用"])
    rag = RAGService(
        session_factory=db_manager.session_factory,
        retriever=retriever,
        chat_client=chat_client,
        settings=settings,
    )

    resp = await rag.answer(ChatRequest(question="南方黑芝麻2024年营业收入附注", mode="rag"))
    assert resp.is_refused is True
    assert resp.refusal_layer == "LAYER1_RERANK_GATE"
    assert resp.route_type == "REFUSED"
    assert chat_client.generate_calls == 0

    async with db_manager.session_factory() as session:
        trace = (
            await session.execute(select(QueryTrace).where(QueryTrace.trace_id == resp.trace_id))
        ).scalar_one()
        dbg = trace.retrieval_debug
        assert dbg["refusal_reason"] == "FLAT_SCORE_DISTRIBUTION_LARGE_CORPUS"
        assert dbg["bm25_chunks"] == 210
        assert dbg["flat_gate_evaluated"] is True
        assert dbg["flat_gate_triggered"] is True
        assert dbg["top_rerank_score"] == pytest.approx(0.64)
        assert dbg["rerank_tail_median"] == pytest.approx(0.605)
        assert dbg["rerank_margin"] == pytest.approx(0.035)


@pytest.mark.asyncio
async def test_large_corpus_exact_margin_boundary_008_vs_0079(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings, idx_mgr, emb = await _seed_large_corpus(
        tmp_path, pg_test_db_url, db_manager, num_chunks=201
    )

    # 精确等于 0.08 -> 不触发（严格 < 0.08 才拒答）
    r_pass = await HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=ScriptedScoreRerankStub([0.64, 0.56, 0.56, 0.56, 0.56]),
        settings=settings,
    ).retrieve("南方黑芝麻营业收入")
    assert r_pass.layer1_refused is False
    assert r_pass.retrieval_debug["flat_gate_evaluated"] is True
    assert r_pass.retrieval_debug["flat_gate_triggered"] is False

    # 0.079 < 0.08 -> 触发短路拒答
    r_block = await HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=ScriptedScoreRerankStub([0.639, 0.56, 0.56, 0.56, 0.56]),
        settings=settings,
    ).retrieve("南方黑芝麻营业收入")
    assert r_block.layer1_refused is True
    assert r_block.refusal_reason == "FLAT_SCORE_DISTRIBUTION_LARGE_CORPUS"
    assert r_block.retrieval_debug["flat_gate_triggered"] is True


@pytest.mark.asyncio
async def test_large_corpus_below_hard_floor_055_triggers_threshold_not_flat_gate(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings, idx_mgr, emb = await _seed_large_corpus(
        tmp_path, pg_test_db_url, db_manager, num_chunks=205
    )
    rr = ScriptedScoreRerankStub([0.54, 0.53, 0.52, 0.51, 0.50])
    res = await HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    ).retrieve("南方黑芝麻营业收入")
    assert res.layer1_refused is True
    assert res.refusal_reason is not None
    assert res.refusal_reason.startswith("TOP_RERANK_BELOW_THRESHOLD")
    assert res.retrieval_debug["flat_gate_evaluated"] is False
    assert res.retrieval_debug["flat_gate_triggered"] is False


@pytest.mark.asyncio
async def test_large_corpus_single_candidate_top_k_1_does_not_crash_flat_gate(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings, idx_mgr, emb = await _seed_large_corpus(
        tmp_path, pg_test_db_url, db_manager, num_chunks=205
    )
    rr = ScriptedScoreRerankStub([0.62])
    res = await HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    ).retrieve("南方黑芝麻营业收入", top_k=1)
    assert res.layer1_refused is False
    assert res.retrieval_debug["rerank_tail_median"] is None
    assert res.retrieval_debug["rerank_margin"] is None
    assert res.retrieval_debug["flat_gate_evaluated"] is False


@pytest.mark.asyncio
async def test_api_dispatch_applies_router_borderline_policy_and_persists_trace(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    borderline_q = "有没有哪几家供应商的单子现在还卡在人工确认环节没放行？"

    # 1. conservative_slow：灰区题升级 Agent 慢路径并完整落盘审计字段
    tool_client_cons = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": (
                        "SELECT contract_no, party_b, review_status "
                        "FROM contract_ledger WHERE review_status = 'PENDING_REVIEW'"
                    ),
                    "intent": "查待复核合同",
                },
            ),
            _text_turn("当前有 1 家供应商合同 HT-2026-8002 处于 PENDING_REVIEW 状态。"),
        ]
    )
    cfg_cons = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "c_cons",
        upload_dir=tmp_path / "u_cons",
        rag_min_rerank_score=0.35,
        router_borderline_policy="conservative_slow",
    )
    app_cons = create_app(
        settings=cfg_cons,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.90),
        chat_client=StubChatClient(chunks=["不应该走 RAG"]),
        tool_client=tool_client_cons,
        enable_extraction=False,
        enable_indexing=True,
    )
    await _seed_cross_source_data(db_manager, app_cons.state.index_manager)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_cons), base_url="http://testserver"
    ) as client:
        r_cons = await client.post(
            "/api/v1/chat", json={"question": borderline_q, "mode": "auto"}
        )
    assert r_cons.status_code == 200
    body_cons = r_cons.json()
    assert body_cons["mode"] == "agent"
    assert body_cons["router_decision"]["raw_decision"] == "fast"
    assert body_cons["router_decision"]["borderline"] is True
    assert body_cons["router_decision"]["policy_applied"] == "conservative_slow"
    assert body_cons["router_decision"]["final_route"] == "slow"

    # 2. fast 对照策略：同一灰区题留在 RAG 快路径，Agent 不调用
    tool_client_fast = ScriptedToolClient([])
    cfg_fast = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "c_fast",
        upload_dir=tmp_path / "u_fast",
        rag_min_rerank_score=0.35,
        router_borderline_policy="fast",
    )
    app_fast = create_app(
        settings=cfg_fast,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.90),
        chat_client=StubChatClient(
            chunks=["单笔合同金额超过 50 万元（含）至 200 万元的，须经财务总监复核 [C1]。"]
        ),
        tool_client=tool_client_fast,
        enable_extraction=False,
        enable_indexing=True,
    )
    await _seed_cross_source_data(db_manager, app_fast.state.index_manager)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_fast), base_url="http://testserver"
    ) as client:
        r_fast = await client.post(
            "/api/v1/chat", json={"question": borderline_q, "mode": "auto"}
        )
    assert r_fast.status_code == 200
    body_fast = r_fast.json()
    assert body_fast["mode"] == "rag"
    assert tool_client_fast.calls == []
    assert body_fast["router_decision"]["raw_decision"] == "fast"
    assert body_fast["router_decision"]["borderline"] is True
    assert body_fast["router_decision"]["policy_applied"] == "fast"
    assert body_fast["router_decision"]["final_route"] == "fast"

    async with db_manager.session_factory() as session:
        t_cons = (
            await session.execute(
                select(QueryTrace).where(QueryTrace.trace_id == uuid.UUID(body_cons["trace_id"]))
            )
        ).scalar_one()
        t_fast = (
            await session.execute(
                select(QueryTrace).where(QueryTrace.trace_id == uuid.UUID(body_fast["trace_id"]))
            )
        ).scalar_one()
    assert t_cons.sql_debug["router_decision"]["final_route"] == "slow"
    assert t_cons.sql_debug["router_decision"]["policy_applied"] == "conservative_slow"
    assert t_fast.sql_debug["router_decision"]["final_route"] == "fast"
    assert t_fast.sql_debug["router_decision"]["policy_applied"] == "fast"


def test_resolve_path_explicit_rag_and_agent_modes_skip_router() -> None:
    cfg = Settings(_env_file=None, router_borderline_policy="conservative_slow")
    p_rag, d_rag = resolve_path(
        ChatRequest(question="有没有哪几家供应商的单子还卡在人工确认环节？", mode="rag"),
        settings=cfg,
    )
    p_agent, d_agent = resolve_path(
        ChatRequest(question="审计机构是谁？", mode="agent"),
        settings=cfg,
    )
    assert p_rag == "rag" and d_rag is None
    assert p_agent == "agent" and d_agent is None
