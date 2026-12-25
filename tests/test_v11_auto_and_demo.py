from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import QueryTrace
from app.db.session import DatabaseManager
from app.main import create_app
from app.services.agent.intent_router import decide_route
from app.services.ingestion.ocr_router import StubOCRProvider
from tests.test_agent_runner import (
    ScriptedToolClient,
    _fc_turn,
    _seed_cross_source_data,
    _text_turn,
)
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub
from tests.test_refusal_and_sse import StubChatClient, _parse_sse_stream

# ---------------- B2 路由器单测（含与标定集措辞不同的留出样本） ----------------

SLOW_QUESTIONS = [
    "查台账里2024年食品业和电商业的营业收入，用计算器算一下食品业营收占比",
    "在合同台账中统计所有已自动过审合同的总金额",
    "合同台账里哪份合同金额最高？并对照审批制度判断审批级别",
    "请计算2024年营业收入的同比变动率",
    "统计当前各状态文档的数量",
    "列出台账中尚未通过复核的合同",
    "查询金额超过80万元的合同有哪些，并对照制度说明审批流程",
    "一名员工出差5晚6天，按差旅办法最高可报销总计多少元？",
    "查财务台账中净利润的环比变化和差额",
]
FAST_QUESTIONS = [
    "南方黑芝麻2024年年报的审计机构是哪家？",
    "合同HT-2026-0101的保密期限有多长？",
    "根据条款2.3，合同台账处于PENDING_REVIEW状态时会触发什么流程控制？",
    "合同金额超过200万元时，最终审批权限是什么？",
    "Python 中 asyncio 的事件循环和 GIL 有什么区别？",
    "南方黑芝麻2024年的在职员工总数是多少？",
    "2024年末合并资产负债表中的货币资金期末余额是多少元？",
    "根据2026修订版办法，员工海外出差的住宿标准是多少美元？",
    "违约金计算比例和累计上限分别是多少？",
]


@pytest.mark.parametrize("question", SLOW_QUESTIONS)
def test_router_sends_stat_cross_source_calc_questions_to_slow_path(question: str) -> None:
    decision = decide_route(question)
    assert decision["path"] == "slow", decision
    assert decision["matched"] and decision["reason"]


@pytest.mark.parametrize("question", FAST_QUESTIONS)
def test_router_sends_lookup_offdomain_and_trap_questions_to_fast_path(question: str) -> None:
    decision = decide_route(question)
    assert decision["path"] == "fast", decision


def test_router_decision_shape_and_zero_llm_latency() -> None:
    decision = decide_route("查台账统计合同数量")
    assert {"path", "score", "matched", "reason", "router_version", "latency_us"} <= set(decision)
    assert decision["latency_us"] < 20_000  # 远小于 20ms（零 LLM 调用）


# ---------------- B2 API 集成：mode=auto ----------------


def _app(tmp_path: Path, url: str, mgr: DatabaseManager, tool_client, **extra):
    settings = Settings(
        _env_file=None,
        database_url=url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_min_rerank_score=0.35,
        rag_min_citation_fuzzy=0.55,
        **extra,
    )
    return create_app(
        settings=settings,
        db_manager=mgr,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.91),
        chat_client=StubChatClient(
            chunks=["单笔合同金额超过 50 万元（含）至 200 万元的，须经财务总监复核 [C1]。"]
        ),
        tool_client=tool_client,
        enable_extraction=False,
        enable_indexing=True,
    )


@pytest.mark.asyncio
async def test_auto_mode_routes_fast_to_rag_and_slow_to_agent_and_persists_decision(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": "SELECT contract_no, contract_amount FROM contract_ledger",
                    "intent": "查合同",
                },
            ),
            _text_turn("台账共有 2 份合同。"),
        ]
    )
    app = _app(tmp_path, pg_test_db_url, db_manager, tool_client)
    await _seed_cross_source_data(db_manager, app.state.index_manager)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        fast = await client.post(
            "/api/v1/chat",
            json={"question": "合同金额超过200万元时审批权限是什么？", "mode": "auto"},
        )
        assert fast.status_code == 200
        fb = fast.json()
        assert fb["mode"] == "rag"
        assert fb["router_decision"]["path"] == "fast"
        assert tool_client.calls == []  # 快路径不触发 Agent

        slow = await client.post(
            "/api/v1/chat",
            json={"question": "查询合同台账中所有合同并统计数量", "mode": "auto"},
        )
        assert slow.status_code == 200
        sb = slow.json()
        assert sb["mode"] == "agent"
        assert sb["router_decision"]["path"] == "slow"

        # 默认 mode 仍为 rag（向后兼容），且不产生 router_decision
        legacy = await client.post("/api/v1/chat", json={"question": "审批权限是什么？"})
        assert legacy.json()["router_decision"] is None

        bad = await client.post("/api/v1/chat", json={"question": "x", "mode": "bogus"})
        assert bad.status_code == 422

    async with db_manager.session_factory() as session:
        rows = (await session.execute(select(QueryTrace))).scalars().all()
    by_id = {str(r.trace_id): r for r in rows}
    assert by_id[fb["trace_id"]].sql_debug["router_decision"]["path"] == "fast"
    assert by_id[sb["trace_id"]].sql_debug["router_decision"]["path"] == "slow"


@pytest.mark.asyncio
async def test_auto_stream_trace_event_carries_router_decision(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    app = _app(tmp_path, pg_test_db_url, db_manager, ScriptedToolClient([]))
    await _seed_cross_source_data(db_manager, app.state.index_manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            "/api/v1/chat/stream",
            json={"question": "合同金额超过200万元时审批权限是什么？", "mode": "auto"},
        )
    events = _parse_sse_stream(resp.text)
    trace = next(e for e in events if e[0] == "trace")[1]
    assert trace["router_decision"]["path"] == "fast"


# ---------------- B1 Agent：真实工具派生值豁免 / 编造仍拦截 ----------------


@pytest.mark.asyncio
async def test_agent_tool_derived_number_exempt_but_fabricated_still_blocked(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    def _script(total: str) -> list:
        return [
            _fc_turn("safe_calc", {"expression": "800000 + 650000"}),
            _fc_turn("doc_search", {"query": "合同金额审批权限", "doc_category": "policy"}),
            _text_turn(
                f"两份合同金额合计 {total} 元，单笔合同金额超过 50 万元（含）至 200 万元的，"
                "须经财务总监复核并由分管副总裁审批后方可签署 [C1]。"
            ),
        ]

    for total, expect_verified in (("1,450,000", 1), ("1,460,000", 0)):
        app = _app(
            tmp_path / total.replace(",", ""),
            pg_test_db_url,
            db_manager,
            ScriptedToolClient(_script(total)),
        )
        await _seed_cross_source_data(db_manager, app.state.index_manager)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r = await client.post(
                "/api/v1/chat", json={"question": "统计合同金额合计", "mode": "agent"}
            )
        body = r.json()
        assert body["verified_count"] == expect_verified, body["citations"]


# ---------------- B3 DEMO_MODE 防刷护栏 ----------------


@pytest.mark.asyncio
async def test_demo_mode_rate_limits_chat_blocks_delete_and_limits_upload(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    app = _app(
        tmp_path,
        pg_test_db_url,
        db_manager,
        ScriptedToolClient([]),
        demo_mode=True,
        trust_proxy_headers=True,
        demo_chat_rpm_per_ip=2,
        demo_chat_daily_per_ip=40,
        demo_upload_daily_per_ip=2,
    )
    await _seed_cross_source_data(db_manager, app.state.index_manager)
    q = {"question": "合同金额超过200万元时审批权限是什么？", "mode": "rag"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        h1 = {"X-Forwarded-For": "203.0.113.7"}
        assert (await client.post("/api/v1/chat", json=q, headers=h1)).status_code == 200
        assert (await client.post("/api/v1/chat", json=q, headers=h1)).status_code == 200
        third = await client.post("/api/v1/chat", json=q, headers=h1)
        assert third.status_code == 429
        assert third.json()["error"]["code"] == "DEMO_RATE_LIMITED"
        assert "每分钟" in third.json()["error"]["message"]
        # 其它 IP 不受影响
        other = {"X-Forwarded-For": "198.51.100.9"}
        assert (await client.post("/api/v1/chat", json=q, headers=other)).status_code == 200

        # 公网 DELETE 一律 403
        import uuid

        d = await client.delete(f"/api/v1/documents/{uuid.uuid4()}")
        assert d.status_code == 403
        assert d.json()["error"]["code"] == "DEMO_DELETE_FORBIDDEN"

        # 上传限频：第 3 次起 429（前两次因文件非法返回 4xx，但已计数）
        for _ in range(2):
            r = await client.post(
                "/api/v1/documents/upload",
                files={"file": ("x.txt", b"hello", "text/plain")},
                headers=h1,
            )
            assert r.status_code != 429
        r3 = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("x.txt", b"hello", "text/plain")},
            headers=h1,
        )
        assert r3.status_code == 429


@pytest.mark.asyncio
async def test_demo_mode_off_by_default_does_not_limit_or_block(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    import uuid

    app = _app(tmp_path, pg_test_db_url, db_manager, ScriptedToolClient([]))
    await _seed_cross_source_data(db_manager, app.state.index_manager)
    assert Settings(_env_file=None).demo_mode is False
    q = {"question": "合同金额超过200万元时审批权限是什么？", "mode": "rag"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for _ in range(10):
            assert (await client.post("/api/v1/chat", json=q)).status_code == 200
        d = await client.delete(f"/api/v1/documents/{uuid.uuid4()}")
        assert d.status_code == 404
