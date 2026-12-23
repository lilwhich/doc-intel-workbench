from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import QueryTrace
from app.db.session import DatabaseManager
from app.errors import LLMClientError
from app.main import create_app
from app.services.ingestion.ocr_router import StubOCRProvider
from tests.test_agent_runner import (
    ScriptedToolClient,
    _fc_turn,
    _seed_cross_source_data,
    _text_turn,
)
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub
from tests.test_refusal_and_sse import StubChatClient, _parse_sse_stream


class FailingToolClient:
    async def generate_turn(self, **_kwargs):
        raise LLMClientError("模拟 Agent 模型接口超时")


def _build_agent_api_app(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
    *,
    tool_client,
    chat_client: StubChatClient | None = None,
):
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_min_rerank_score=0.35,
        rag_min_citation_fuzzy=0.55,
    )
    return create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.91),
        chat_client=chat_client or StubChatClient(),
        tool_client=tool_client,
        enable_extraction=False,
        enable_indexing=True,
    )


# ---------------- 正向集成用例 ----------------


@pytest.mark.asyncio
async def test_chat_sync_supports_both_rag_and_agent_modes_and_persists_traces(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": (
                        "SELECT contract_no, contract_amount, review_status "
                        "FROM contract_ledger WHERE contract_amount > 500000"
                    ),
                    "intent": "查超50万合同",
                },
            ),
            _fc_turn(
                "doc_search",
                {"query": "合同金额超过50万元审批权限", "doc_category": "policy"},
            ),
            _text_turn(
                "超 50 万元合同共 2 份（含 HT-2026-8002 待复核）。"
                "单笔合同金额超过 50 万元（含）至 200 万元"
                "须经财务总监复核并由分管副总裁审批后方可签署 [C1]。"
            ),
        ]
    )
    rag_chat_stub = StubChatClient(
        chunks=[
            "单笔合同金额超过 50 万元（含）至 200 万元的，须经财务总监复核并由分管副总裁审批 [C1]。"
        ]
    )
    app = _build_agent_api_app(
        tmp_path,
        pg_test_db_url,
        db_manager,
        tool_client=tool_client,
        chat_client=rag_chat_stub,
    )
    await _seed_cross_source_data(db_manager, app.state.index_manager)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. mode="rag"（默认兼容 M2）
        r_rag = await client.post(
            "/api/v1/chat",
            json={"question": "50万以上合同审批权限是什么？", "mode": "rag"},
        )
        assert r_rag.status_code == 200
        rag_body = r_rag.json()
        assert rag_body["mode"] == "rag"
        assert rag_body["route_type"] == "RAG_ONLY"
        assert rag_body["verified_count"] == 1

        # 2. mode="agent"（M3 跨源模式）
        r_agent = await client.post(
            "/api/v1/chat",
            json={
                "question": "查金额超50万合同并对照审批制度判断审批级别",
                "mode": "agent",
            },
        )
        assert r_agent.status_code == 200
        agent_body = r_agent.json()
        assert agent_body["mode"] == "agent"
        assert agent_body["route_type"] == "HYBRID_AGENT"
        assert len(agent_body["tool_calls"]) == 2
        assert len(agent_body["sql_results"]) == 1
        assert agent_body["verified_count"] == 1
        assert agent_body["citations"][0]["page_num"] == 2
        assert len(agent_body["citations"][0]["bbox"]) == 1

        # 3. GET /api/v1/traces/{trace_id} 完整读回 sql_debug + retrieval_debug + citation_debug
        tr_resp = await client.get(f"/api/v1/traces/{agent_body['trace_id']}")
        assert tr_resp.status_code == 200
        tr = tr_resp.json()
        assert tr["route_type"] == "HYBRID_AGENT"
        assert tr["sql_debug"]["mode"] == "agent"
        assert len(tr["sql_debug"]["sql_attempts"]) == 1
        assert len(tr["sql_debug"]["sql_results"]) == 1
        assert tr["retrieval_debug"]["doc_search_calls"] == 1
        assert tr["citation_debug"]["verified_count"] == 1


@pytest.mark.asyncio
async def test_agent_sse_stream_strict_event_sequence_with_tool_call_events(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": "SELECT contract_no, contract_amount FROM contract_ledger",
                    "intent": "查询合同台账",
                },
            ),
            _fc_turn(
                "doc_search",
                {"query": "合同金额超过50万元审批权限", "doc_category": "policy"},
            ),
            _text_turn(
                "台账查出 2 份超 50 万元合同；单笔合同金额超过 50 万元（含）至 200 万元的，"
                "须经财务总监复核并由分管副总裁审批后方可签署 [C1]。"
            ),
        ]
    )
    app = _build_agent_api_app(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, app.state.index_manager)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            "/api/v1/chat/stream",
            json={"question": "查超50万合同并对照审批权限制度", "mode": "agent"},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse_stream(resp.text)
        names = [e[0] for e in events]

        # 严格校验事件序：planning -> tool_calling -> tool_call -> generating -> delta* ->
        # verifying -> citations -> trace -> done
        assert names[0] == "stage"
        assert "tool_call" in names
        assert "delta" in names
        assert names[-3:] == ["citations", "trace", "done"]

        stages = [e[1]["stage"] for e in events if e[0] == "stage"]
        assert stages[0] == "planning"
        assert "tool_calling" in stages
        assert stages[-2:] == ["generating", "verifying"]

        tool_events = [e[1] for e in events if e[0] == "tool_call"]
        assert [t["tool_name"] for t in tool_events] == ["sql_query", "doc_search"]
        assert tool_events[0]["row_count"] == 2
        assert tool_events[0]["blocked_by_guard"] is False

        cit_ev = next(e[1] for e in events if e[0] == "citations")
        assert cit_ev["verified_count"] == 1
        assert len(cit_ev["sql_results"]) == 1

        trace_ev = next(e[1] for e in events if e[0] == "trace")
        assert trace_ev["route_type"] == "HYBRID_AGENT"
        assert trace_ev["steps_used"] == 2


# ---------------- 负面与边界用例 ----------------


@pytest.mark.asyncio
async def test_agent_sse_error_emits_clean_error_event_and_persists_trace(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    app = _build_agent_api_app(
        tmp_path, pg_test_db_url, db_manager, tool_client=FailingToolClient()
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            "/api/v1/chat/stream",
            json={"question": "查合同台账", "mode": "agent"},
        )
        assert resp.status_code == 200
        events = _parse_sse_stream(resp.text)
        assert events[-1][0] == "error"
        assert events[-1][1]["code"] == "LLM_CLIENT_ERROR"
        assert "Traceback" not in events[-1][1]["message"]

    async with db_manager.session_factory() as session:
        traces = (await session.execute(select(QueryTrace))).scalars().all()
        assert len(traces) == 1
        assert traces[0].route_type == "REFUSED"
        assert "error" in traces[0].sql_debug


@pytest.mark.asyncio
async def test_invalid_chat_mode_returns_422(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    app = _build_agent_api_app(
        tmp_path, pg_test_db_url, db_manager, tool_client=ScriptedToolClient([])
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            "/api/v1/chat",
            json={"question": "你好", "mode": "evil_mode"},
        )
        assert resp.status_code == 422
