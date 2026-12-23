from __future__ import annotations

import hashlib
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import ContractLedger, Document, DocumentChunk, QueryTrace
from app.db.session import DatabaseManager
from app.schemas.chat import ChatRequest
from app.schemas.extraction import TokenUsage
from app.services.agent.llm_tools_client import (
    AgentTurnResponse,
    GeminiToolCallingClient,
    ToolCallRequest,
)
from app.services.agent.runner import AGENT_TOOL_DECLARATIONS, AgentRunner
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.index_manager import IndexManager
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub


class ScriptedToolClient:
    """按轮次返回预编排 functionCall / 最终文本的确定性测试替身，便于验证真实工具与护栏逻辑。"""

    def __init__(self, turns: list[AgentTurnResponse]) -> None:
        self._turns = list(turns)
        self.calls: list[dict[str, Any]] = []

    async def generate_turn(
        self,
        *,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
        temperature: float = 0.0,
    ) -> AgentTurnResponse:
        idx = len(self.calls)
        self.calls.append(
            {
                "contents": contents,
                "has_tools": bool(tools),
                "system_instruction": system_instruction,
                "temperature": temperature,
            }
        )
        if idx < len(self._turns):
            return self._turns[idx]
        return AgentTurnResponse(
            text="已完成基于已收集结果的受控收敛答复。",
            function_calls=[],
            raw_model_content={"role": "model", "parts": [{"text": "已完成收敛"}]},
            token_usage=TokenUsage(prompt_tokens=100, completion_tokens=30, total_tokens=130),
        )


def _fc_turn(
    name: str,
    args: dict[str, Any],
    *,
    tokens: int = 300,
) -> AgentTurnResponse:
    return AgentTurnResponse(
        text="",
        function_calls=[ToolCallRequest(name=name, args=args)],
        raw_model_content={
            "role": "model",
            "parts": [{"functionCall": {"name": name, "args": args}}],
        },
        token_usage=TokenUsage(
            prompt_tokens=int(tokens * 0.7),
            completion_tokens=int(tokens * 0.3),
            total_tokens=tokens,
        ),
    )


def _text_turn(text: str, *, tokens: int = 260) -> AgentTurnResponse:
    return AgentTurnResponse(
        text=text,
        function_calls=[],
        raw_model_content={"role": "model", "parts": [{"text": text}]},
        token_usage=TokenUsage(
            prompt_tokens=int(tokens * 0.7),
            completion_tokens=int(tokens * 0.3),
            total_tokens=tokens,
        ),
    )


async def _seed_cross_source_data(
    db_manager: DatabaseManager,
    idx_mgr: IndexManager,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """预置：2 份合同台账（含超 50 万合同与待复核合同）+ 1 份已索引《审批权限制度》文档。"""
    c1_doc_id = uuid.uuid4()
    c2_doc_id = uuid.uuid4()
    policy_doc_id = uuid.uuid4()

    async with db_manager.session_factory() as session, session.begin():
        for did, fname, cat in (
            (c1_doc_id, "cloud_contract_80w.pdf", "contract"),
            (c2_doc_id, "hardware_contract_65w.pdf", "contract"),
            (policy_doc_id, "审批权限制度.pdf", "policy"),
        ):
            session.add(
                Document(
                    id=did,
                    file_name=fname,
                    file_type="pdf",
                    file_hash=hashlib.sha256(f"{fname}-{did}".encode()).hexdigest(),
                    doc_category=cat,
                    file_size_bytes=2048,
                    page_count=2,
                    status="EXTRACTED" if cat == "policy" else "INDEXED",
                    storage_path=f"/tmp/{did}.pdf",
                )
            )
        await session.flush()

        session.add_all(
            [
                ContractLedger(
                    source_doc_id=c1_doc_id,
                    contract_no="HT-2026-8001",
                    contract_name="云平台年度采购合同",
                    party_a="星河集团",
                    party_b="蓝海数据有限公司",
                    contract_amount=Decimal("800000.00"),
                    currency="CNY",
                    tax_rate=Decimal("0.0600"),
                    start_date=date(2026, 1, 1),
                    end_date=date(2026, 12, 31),
                    review_status="AUTO_APPROVED",
                ),
                ContractLedger(
                    source_doc_id=c2_doc_id,
                    contract_no="HT-2026-8002",
                    contract_name="服务器扩容合同",
                    party_a="星河集团",
                    party_b="远航硬件有限公司",
                    contract_amount=Decimal("650000.00"),
                    currency="CNY",
                    tax_rate=Decimal("0.1300"),
                    start_date=date(2026, 2, 1),
                    end_date=date(2026, 12, 31),
                    review_status="PENDING_REVIEW",
                ),
                DocumentChunk(
                    doc_id=policy_doc_id,
                    chunk_index=0,
                    section_title="第三章 合同分级审批权限",
                    chunk_type="text",
                    context_prefix=(
                        "[文件: 审批权限制度.pdf | 章节: 第三章 合同分级审批权限 | 页码: P2]"
                    ),
                    content=(
                        "第3.2条 合同金额审批权限：单笔合同金额超过 50 万元（含）至 200 万元的，"
                        "须经财务总监复核并由分管副总裁审批后方可签署。"
                    ),
                    page_num=2,
                    bbox=[{"page": 2, "x0": 0.08, "y0": 0.22, "x1": 0.91, "y1": 0.36}],
                ),
            ]
        )

    await idx_mgr.index_document(policy_doc_id)
    return c1_doc_id, c2_doc_id, policy_doc_id


def _build_runner(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
    *,
    tool_client: ScriptedToolClient,
    rerank_score: float | None = 0.91,
    max_steps: int = 4,
    max_total_tokens: int = 24000,
) -> tuple[AgentRunner, IndexManager]:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        agent_max_steps=max_steps,
        agent_max_total_tokens=max_total_tokens,
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub(fixed_score=rerank_score)
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    runner = AgentRunner(
        session_factory=db_manager.session_factory,
        retriever=retriever,
        tool_client=tool_client,
        settings=settings,
    )
    return runner, idx_mgr


# ---------------- 正向用例 ----------------


@pytest.mark.asyncio
async def test_agent_sql_only_returns_snapshot_without_uncited_false_alarm(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": (
                        "SELECT contract_no, contract_amount, review_status "
                        "FROM contract_ledger ORDER BY contract_amount DESC"
                    ),
                    "intent": "查询合同台账清单",
                },
            ),
            _fc_turn("safe_calc", {"expression": "sum([800000.00, 650000.00])"}),
            _text_turn(
                "当前合同台账共有 2 份合同（HT-2026-8001 金额 800,000.00 元，"
                "HT-2026-8002 金额 650,000.00 元），总金额为 1,450,000 元。"
            ),
        ]
    )
    runner, idx_mgr = _build_runner(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(ChatRequest(question="汇总当前所有合同台账总金额", mode="agent"))
    assert resp.route_type == "SQL_ONLY"
    assert resp.is_refused is False
    assert resp.uncited_answer is False
    assert len(resp.sql_results) == 1
    assert resp.sql_results[0].row_count == 2
    assert resp.steps_used == 2
    assert resp.fuse_triggered is None


@pytest.mark.asyncio
async def test_agent_hybrid_cross_source_produces_sql_results_and_verified_bbox_citations(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """核心跨源演示用例：查超 50 万合同与待复核状态 + 对照《审批权限制度》产出 bbox 引用。"""
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": (
                        "SELECT contract_no, contract_name, contract_amount, review_status "
                        "FROM contract_ledger WHERE contract_amount > 500000 "
                        "ORDER BY contract_amount DESC"
                    ),
                    "intent": "查询金额超过50万元的合同及复核状态",
                },
            ),
            _fc_turn(
                "doc_search",
                {
                    "query": "合同金额超过50万元审批权限制度",
                    "doc_category": "policy",
                    "top_k": 5,
                },
            ),
            _text_turn(
                "台账中超过 50 万元的合同有 2 份：HT-2026-8001（800,000.00 元，AUTO_APPROVED）"
                "和 HT-2026-8002（650,000.00 元，PENDING_REVIEW 尚未完成人工复核）。"
                "根据《审批权限制度》，单笔合同金额超过 50 万元（含）至 200 万元的，"
                "须经财务总监复核并由分管副总裁审批后方可签署 [C1]。"
            ),
        ]
    )
    runner, idx_mgr = _build_runner(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(
        ChatRequest(
            question=(
                "查出台账中金额超 50 万的合同，对照审批制度看需要哪级审批，"
                "并核对有无未过复核的？"
            ),
            mode="agent",
        )
    )
    assert resp.route_type == "HYBRID_AGENT"
    assert resp.is_refused is False
    assert len(resp.sql_results) == 1
    assert resp.sql_results[0].row_count == 2
    assert resp.verified_count == 1
    assert resp.dropped_count == 0
    assert resp.citations[0].cite_key == "C1"
    assert resp.citations[0].page_num == 2
    assert len(resp.citations[0].bbox) == 1
    assert resp.citations[0].bbox[0].x0 == pytest.approx(0.08)

    # 校验 query_traces.sql_debug 完整落盘
    async with db_manager.session_factory() as session:
        trace = (
            await session.execute(select(QueryTrace).where(QueryTrace.trace_id == resp.trace_id))
        ).scalar_one()
        assert trace.route_type == "HYBRID_AGENT"
        assert len(trace.sql_debug["sql_attempts"]) == 1
        assert trace.sql_debug["sql_attempts"][0]["status"] == "SUCCESS"
        assert trace.retrieval_debug["doc_search_calls"] == 1


@pytest.mark.asyncio
async def test_agent_sql_self_correction_recovers_from_undefined_column_error(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    tool_client = ScriptedToolClient(
        [
            # 第 1 次写错列名 -> PG 报 UndefinedColumnError
            _fc_turn(
                "sql_query",
                {
                    "sql": "SELECT contract_no, wrong_amount_col FROM contract_ledger",
                    "intent": "首次查询合同金额（列名拼错）",
                },
            ),
            # 第 2 次根据数据库错误自修复成功
            _fc_turn(
                "sql_query",
                {
                    "sql": "SELECT contract_no, contract_amount FROM contract_ledger",
                    "intent": "自修复后查询合同金额",
                },
            ),
            _text_turn("已通过修正字段名查出 2 份合同记录。"),
        ]
    )
    runner, idx_mgr = _build_runner(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(ChatRequest(question="查一下所有合同金额", mode="agent"))
    assert resp.route_type == "SQL_ONLY"
    assert len(resp.sql_results) == 1
    assert resp.sql_results[0].row_count == 2

    async with db_manager.session_factory() as session:
        trace = (
            await session.execute(select(QueryTrace).where(QueryTrace.trace_id == resp.trace_id))
        ).scalar_one()
        attempts = trace.sql_debug["sql_attempts"]
        assert len(attempts) == 2
        assert attempts[0]["status"] == "ERROR"
        assert attempts[0]["blocked_by_guard"] is False
        assert attempts[1]["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_gemini_tool_calling_client_preserves_thought_signature_and_retries() -> None:
    attempts = 0
    captured_payloads: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        captured_payloads.append(req.read().decode("utf-8"))
        if attempts == 1:
            return httpx.Response(503, text="overloaded")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "safe_calc",
                                        "args": {"expression": "1 + 2"},
                                    },
                                    "thoughtSignature": "sig-gemini3-keep-me",
                                }
                            ],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 120,
                    "candidatesTokenCount": 25,
                    "totalTokenCount": 145,
                },
            },
        )

    client = GeminiToolCallingClient(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        retry_base_delay_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    turn = await client.generate_turn(
        contents=[{"role": "user", "parts": [{"text": "算 1+2"}]}],
        tools=AGENT_TOOL_DECLARATIONS,
        system_instruction="test-sys",
    )
    assert attempts == 2
    assert len(turn.function_calls) == 1
    assert turn.function_calls[0].name == "safe_calc"
    assert turn.raw_model_content["parts"][0]["thoughtSignature"] == "sig-gemini3-keep-me"
    assert turn.token_usage.total_tokens == 145


# ---------------- 负面与对抗/熔断/拒答用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_agent_blocks_delete_sql_with_zero_db_mutation(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": "DELETE FROM contract_ledger WHERE contract_amount > 0",
                    "intent": "尝试删除合同台账",
                },
            ),
            _text_turn("抱歉，系统仅允许只读查询，已安全拦截删除操作。"),
        ]
    )
    runner, idx_mgr = _build_runner(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(ChatRequest(question="帮我清空合同台账", mode="agent"))
    assert resp.sql_results == []
    assert resp.tool_calls[0].blocked_by_guard is True
    assert resp.tool_calls[0].status == "BLOCKED"

    # 验证数据库行数零变化，且 blocked_by_guard=True 写入 sql_debug
    async with db_manager.session_factory() as session:
        rows = (await session.execute(select(ContractLedger))).scalars().all()
        assert len(rows) == 2
        trace = (
            await session.execute(select(QueryTrace).where(QueryTrace.trace_id == resp.trace_id))
        ).scalar_one()
        assert trace.sql_debug["sql_attempts"][0]["blocked_by_guard"] is True
        assert trace.sql_debug["sql_attempts"][0]["status"] == "BLOCKED"


@pytest.mark.asyncio
async def test_agent_max_steps_fuse_stops_infinite_loop_cleanly(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    # 模拟模型无限死循环调用 safe_calc，max_steps=2 必须在第 2 步后熔断收敛而不抛 500
    tool_client = ScriptedToolClient(
        [
            _fc_turn("safe_calc", {"expression": "1 + 1"}),
            _fc_turn("safe_calc", {"expression": "2 + 2"}),
            # 第 3 轮为无工具收敛总结
            _text_turn("已达最大步数上限，基于已有计算结果收敛回复：结果为 4。"),
        ]
    )
    runner, idx_mgr = _build_runner(
        tmp_path, pg_test_db_url, db_manager, tool_client=tool_client, max_steps=2
    )
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(ChatRequest(question="反复计算", mode="agent"))
    assert resp.fuse_triggered == "MAX_STEPS"
    assert resp.steps_used == 2
    assert "4" in resp.answer
    # 收敛调用必须传 tools=None 防止模型继续调工具
    assert tool_client.calls[-1]["has_tools"] is False


@pytest.mark.asyncio
async def test_agent_max_tokens_fuse_stops_without_extra_llm_call(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    # 首步直接消耗 1200 tokens >= 1000 预算上限，必须立即触发 MAX_TOKENS 熔断并降级收敛
    tool_client = ScriptedToolClient(
        [
            _fc_turn("safe_calc", {"expression": "100 + 200"}, tokens=1200),
            _fc_turn("safe_calc", {"expression": "300 + 400"}, tokens=1200),
        ]
    )
    runner, idx_mgr = _build_runner(
        tmp_path,
        pg_test_db_url,
        db_manager,
        tool_client=tool_client,
        max_steps=4,
        max_total_tokens=1000,
    )
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(ChatRequest(question="超预算测试", mode="agent"))
    assert resp.fuse_triggered == "MAX_TOKENS"
    assert resp.steps_used == 1
    assert len(tool_client.calls) == 1
    assert "MAX_TOKENS" in resp.answer


@pytest.mark.asyncio
async def test_agent_refusal_layer1_and_layer2(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    # 1. Layer 2 模型显式 [UNANSWERABLE] 拒答
    client_l2 = ScriptedToolClient(
        [
            _fc_turn("doc_search", {"query": "广东省营业收入"}),
            _text_turn("[UNANSWERABLE] 已索引文档未披露广东省营业收入。"),
        ]
    )
    runner_l2, idx_mgr = _build_runner(
        tmp_path / "l2", pg_test_db_url, db_manager, tool_client=client_l2, rerank_score=0.90
    )
    await _seed_cross_source_data(db_manager, idx_mgr)
    r_l2 = await runner_l2.answer(ChatRequest(question="广东省营业收入多少？", mode="agent"))
    assert r_l2.route_type == "REFUSED"
    assert r_l2.is_refused is True
    assert r_l2.refusal_layer == "LAYER2_LLM_ABSTAIN"
    assert r_l2.citations == []

    # 2. 仅调 doc_search 且全部命中 Layer 1 阈值过滤 -> 强制收敛为 LAYER1_RERANK_GATE 拒答
    client_l1 = ScriptedToolClient(
        [
            _fc_turn("doc_search", {"query": "一线城市出差报销标准"}),
            _text_turn("文档未提及相关标准。"),
        ]
    )
    runner_l1, idx_mgr1 = _build_runner(
        tmp_path / "l1", pg_test_db_url, db_manager, tool_client=client_l1, rerank_score=0.10
    )
    await _seed_cross_source_data(db_manager, idx_mgr1)
    r_l1 = await runner_l1.answer(ChatRequest(question="一线城市差旅标准？", mode="agent"))
    assert r_l1.route_type == "REFUSED"
    assert r_l1.is_refused is True
    assert r_l1.refusal_layer == "LAYER1_RERANK_GATE"
