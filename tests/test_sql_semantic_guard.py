from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.config import get_settings
from app.db.migrate import apply_migrations
from app.db.models import Document, FinancialMetricsLedger, QueryTrace
from app.db.session import DatabaseManager
from app.schemas.chat import ChatRequest
from app.services.agent.sql_tool import (
    SafeSQLTool,
    analyze_sql_semantics,
    validate_and_rewrite_readonly_sql,
)
from tests.test_agent_runner import (
    ScriptedToolClient,
    _build_runner,
    _fc_turn,
    _seed_cross_source_data,
    _text_turn,
)
from tests.test_sql_guard import _seed_contract


async def _seed_financial_metrics_sample(db_manager: DatabaseManager) -> uuid.UUID:
    doc_id = uuid.uuid4()
    fhash = hashlib.sha256(f"fin-metrics-{doc_id}".encode()).hexdigest()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="annual_report_2024.pdf",
                file_type="pdf",
                file_hash=fhash,
                doc_category="financial_report",
                file_size_bytes=4096,
                page_count=10,
                status="INDEXED",
                storage_path=f"/tmp/{doc_id}.pdf",
            )
        )
        await session.flush()
        session.add_all(
            [
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="南方黑芝麻集团股份有限公司（合并）",
                    fiscal_period="2024-FY",
                    metric_name="营业收入",
                    metric_value=Decimal("2464511024.6900"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="南方黑芝麻集团股份有限公司（合并）",
                    fiscal_period="2024-FY",
                    metric_name="归属于母公司所有者的净利润",
                    metric_value=Decimal("77737615.4200"),
                    metric_unit="CNY",
                    review_status="MANUALLY_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="南方黑芝麻集团股份有限公司（母公司）",
                    fiscal_period="2024-FY",
                    metric_name="营业收入",
                    metric_value=Decimal("512345678.9000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="南方黑芝麻集团股份有限公司（合并）",
                    fiscal_period="2024-FY",
                    metric_name="食品业-营业收入",
                    metric_value=Decimal("1793140500.7900"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="南方黑芝麻集团股份有限公司（合并）",
                    fiscal_period="2024-FY",
                    metric_name="分部间抵销-营业收入",
                    metric_value=Decimal("-12000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="示例独立主体",
                    fiscal_period="2024-FY",
                    metric_name="营业收入",
                    metric_value=Decimal("100000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="示例独立主体",
                    fiscal_period="2024-FY",
                    metric_name="自定义补充指标",
                    metric_value=Decimal("123.0000"),
                    metric_unit="COUNT",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="南方黑芝麻集团股份有限公司（合并）",
                    fiscal_period="2024-FY",
                    metric_name="待复核测试指标",
                    metric_value=Decimal("999999999.0000"),
                    metric_unit="CNY",
                    review_status="PENDING_REVIEW",
                ),
            ]
        )
    return doc_id


# ---------------- 正向用例 ----------------


@pytest.mark.asyncio
async def test_migration_005_idempotent_creates_approved_views_and_reporting_scope(
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings = get_settings()
    applied_1 = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    applied_2 = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    assert "005_create_approved_ledger_views.sql" in applied_1
    assert applied_1 == applied_2

    await _seed_contract(
        db_manager,
        contract_no="HT-APP-01",
        amount=Decimal("500000.00"),
        review_status="AUTO_APPROVED",
    )
    await _seed_contract(
        db_manager,
        contract_no="HT-APP-02",
        amount=Decimal("300000.00"),
        review_status="MANUALLY_APPROVED",
    )
    await _seed_contract(
        db_manager,
        contract_no="HT-PEND-03",
        amount=Decimal("999999.00"),
        review_status="PENDING_REVIEW",
    )
    await _seed_financial_metrics_sample(db_manager)

    tool = SafeSQLTool(session_factory=db_manager.session_factory, max_rows=50)

    c_res = await tool.execute(
        "SELECT contract_no, contract_amount, review_status "
        "FROM v_approved_contracts ORDER BY contract_no"
    )
    assert c_res.ok is True
    assert c_res.semantic_warnings == []
    assert [r["contract_no"] for r in c_res.rows] == ["HT-APP-01", "HT-APP-02"]

    f_res = await tool.execute(
        "SELECT entity_name, metric_name, reporting_scope "
        "FROM v_approved_financial_metrics ORDER BY metric_name, entity_name"
    )
    assert f_res.ok is True
    assert f_res.semantic_warnings == []
    assert all(r["metric_name"] != "待复核测试指标" for r in f_res.rows)

    scope_map = {(r["entity_name"], r["metric_name"]): r["reporting_scope"] for r in f_res.rows}
    assert scope_map[("南方黑芝麻集团股份有限公司（合并）", "营业收入")] == "consolidated"
    assert (
        scope_map[("南方黑芝麻集团股份有限公司（合并）", "归属于母公司所有者的净利润")]
        == "consolidated"
    )
    assert scope_map[("南方黑芝麻集团股份有限公司（母公司）", "营业收入")] == "parent"
    assert scope_map[("南方黑芝麻集团股份有限公司（合并）", "食品业-营业收入")] == "segment"
    assert scope_map[("南方黑芝麻集团股份有限公司（合并）", "分部间抵销-营业收入")] == "segment"
    assert scope_map[("示例独立主体", "营业收入")] == "consolidated"
    assert scope_map[("示例独立主体", "自定义补充指标")] == "other"


@pytest.mark.asyncio
async def test_readonly_role_can_query_approved_views_and_blocks_internal_tables(
    db_manager: DatabaseManager,
) -> None:
    await _seed_contract(db_manager, contract_no="HT-VIEW-RO", amount=Decimal("450000.00"))
    await _seed_financial_metrics_sample(db_manager)

    tool = SafeSQLTool(
        session_factory=db_manager.session_factory,
        max_rows=50,
        readonly_role="doc_intel_sql_ro",
    )
    res_c = await tool.execute("SELECT contract_no FROM v_approved_contracts")
    res_f = await tool.execute(
        "SELECT reporting_scope, COUNT(*) AS cnt "
        "FROM v_approved_financial_metrics GROUP BY reporting_scope"
    )
    assert res_c.ok is True and res_c.row_count == 1 and res_c.semantic_warnings == []
    assert res_f.ok is True and res_f.row_count >= 3 and res_f.semantic_warnings == []
    assert tool._role_available is True

    # 内核层只读角色对非白名单表与写视图操作仍严格拒绝
    for forbidden_sql in (
        "SELECT * FROM audit_logs",
        "SELECT * FROM review_queue",
        "DELETE FROM v_approved_contracts",
    ):
        with pytest.raises((DBAPIError, SQLAlchemyError)):
            async with db_manager.session_factory() as session, session.begin():
                await session.execute(text('SET LOCAL ROLE "doc_intel_sql_ro"'))
                await session.execute(text(forbidden_sql))


@pytest.mark.parametrize(
    "clean_sql",
    [
        "SELECT COUNT(*) AS cnt, SUM(contract_amount) AS total_amt FROM v_approved_contracts",
        (
            "SELECT contract_no, contract_amount FROM contract_ledger "
            "WHERE review_status = 'PENDING_REVIEW'"
        ),
        (
            "SELECT review_status, COUNT(*), SUM(contract_amount) "
            "FROM contract_ledger GROUP BY review_status"
        ),
        (
            "SELECT SUM(metric_value) FROM v_approved_financial_metrics "
            "WHERE reporting_scope = 'segment' AND fiscal_period = '2024-FY'"
        ),
        (
            "SELECT reporting_scope, SUM(metric_value) FROM v_approved_financial_metrics "
            "WHERE fiscal_period = '2024-FY' GROUP BY reporting_scope"
        ),
        (
            "SELECT entity_name, metric_name, metric_value, reporting_scope "
            "FROM v_approved_financial_metrics WHERE fiscal_period = '2024-FY'"
        ),
        (
            "WITH seg AS ("
            "SELECT metric_value FROM v_approved_financial_metrics "
            "WHERE reporting_scope = 'segment'"
            ") SELECT SUM(metric_value) FROM seg"
        ),
    ],
)
def test_clean_approved_view_and_scoped_queries_emit_zero_semantic_warnings(
    clean_sql: str,
) -> None:
    guard = validate_and_rewrite_readonly_sql(clean_sql, max_rows=50)
    assert guard.allowed is True and guard.rewritten_sql is not None
    warnings = analyze_sql_semantics(
        guard.rewritten_sql,
        referenced_tables=guard.referenced_tables,
    )
    assert warnings == [], f"合法查询不应误报语义告警: {clean_sql} -> {warnings}"


@pytest.mark.asyncio
async def test_agent_clean_approved_view_sql_is_exempt_in_citation_verifier(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": (
                        "SELECT SUM(contract_amount) AS approved_total "
                        "FROM v_approved_contracts"
                    ),
                    "intent": "汇总已核准合同总金额",
                },
            ),
            _fc_turn(
                "doc_search",
                {"query": "合同金额审批权限", "doc_category": "policy", "top_k": 5},
            ),
            _text_turn(
                "已核准合同台账金额为 800,000.00 元，单笔合同金额超过 50 万元（含）至 200 万元的，"
                "须经财务总监复核并由分管副总裁审批后方可签署 [C1]。"
            ),
        ]
    )
    runner, idx_mgr = _build_runner(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(
        ChatRequest(question="统计已核准合同金额并核对审批制度", mode="agent")
    )
    assert resp.route_type == "HYBRID_AGENT"
    assert resp.sql_results[0].semantic_warnings == []
    assert resp.verified_count == 1
    assert resp.dropped_count == 0

    async with db_manager.session_factory() as session:
        trace = (
            await session.execute(select(QueryTrace).where(QueryTrace.trace_id == resp.trace_id))
        ).scalar_one()
        assert trace.sql_debug["semantic_warnings"] == []


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.parametrize(
    "raw_sql",
    [
        "SELECT SUM(contract_amount) FROM contract_ledger",
        "SELECT contract_no, contract_amount FROM contract_ledger WHERE contract_amount > 500000",
        "SELECT contract_no, contract_amount FROM contract_ledger WHERE review_status IS NOT NULL",
        (
            "WITH raw_c AS (SELECT contract_amount FROM contract_ledger) "
            "SELECT SUM(contract_amount) FROM raw_c"
        ),
        (
            "SELECT entity_name, metric_value FROM financial_metrics_ledger "
            "WHERE fiscal_period = '2024-FY'"
        ),
    ],
)
def test_semantic_guard_flags_unapproved_raw_table_queries(raw_sql: str) -> None:
    guard = validate_and_rewrite_readonly_sql(raw_sql, max_rows=50)
    assert guard.allowed is True and guard.rewritten_sql is not None
    warnings = analyze_sql_semantics(
        guard.rewritten_sql,
        referenced_tables=guard.referenced_tables,
    )
    codes = {w.code for w in warnings}
    assert "UNAPPROVED_ROWS_MAY_BE_INCLUDED" in codes, raw_sql


@pytest.mark.parametrize(
    "mixed_sql",
    [
        (
            "SELECT SUM(metric_value) FROM v_approved_financial_metrics "
            "WHERE fiscal_period = '2024-FY'"
        ),
        (
            "SELECT AVG(metric_value) FROM v_approved_financial_metrics "
            "WHERE metric_name LIKE '%营业收入%'"
        ),
        (
            "SELECT SUM(metric_value) FROM v_approved_financial_metrics "
            "WHERE reporting_scope IN ('consolidated', 'parent')"
        ),
        (
            "SELECT entity_name, fiscal_period, SUM(metric_value) "
            "FROM v_approved_financial_metrics GROUP BY entity_name, fiscal_period"
        ),
        (
            "SELECT COUNT(*), SUM(metric_value) FROM financial_metrics_ledger "
            "WHERE review_status = 'AUTO_APPROVED'"
        ),
    ],
)
def test_semantic_guard_flags_mixed_scope_financial_aggregations(mixed_sql: str) -> None:
    guard = validate_and_rewrite_readonly_sql(mixed_sql, max_rows=50)
    assert guard.allowed is True and guard.rewritten_sql is not None
    warnings = analyze_sql_semantics(
        guard.rewritten_sql,
        referenced_tables=guard.referenced_tables,
    )
    codes = {w.code for w in warnings}
    assert "MIXED_SCOPE_AGGREGATION" in codes, mixed_sql


def test_semantic_guard_flags_both_warnings_on_raw_unscoped_financial_sum() -> None:
    sql = "SELECT SUM(metric_value) FROM financial_metrics_ledger WHERE fiscal_period = '2024-FY'"
    guard = validate_and_rewrite_readonly_sql(sql, max_rows=50)
    assert guard.allowed is True and guard.rewritten_sql is not None
    warnings = analyze_sql_semantics(
        guard.rewritten_sql,
        referenced_tables=guard.referenced_tables,
    )
    assert {w.code for w in warnings} == {
        "UNAPPROVED_ROWS_MAY_BE_INCLUDED",
        "MIXED_SCOPE_AGGREGATION",
    }


@pytest.mark.asyncio
async def test_runner_excludes_unapproved_warned_sql_from_exemption_and_injects_top_notice(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    """带 UNAPPROVED_ROWS_MAY_BE_INCLUDED 告警的 SQL：
    1. 必须在回传 Agent 的 functionResponse 顶部注入显式告警提示；
    2. 必须落盘到 query_traces.sql_debug.semantic_warnings；
    3. 严禁进入 tool_derived_numbers 引用核验豁免池（引用该汇总数字的 [C1] 句子必须被拦截）。
    """
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": "SELECT SUM(contract_amount) AS total_amt FROM contract_ledger",
                    "intent": "未过滤复核状态直接聚合合同金额",
                },
            ),
            _fc_turn(
                "doc_search",
                {"query": "合同金额审批权限", "doc_category": "policy", "top_k": 5},
            ),
            # 故意在 [C1] 句内引用未复核混算结果 1,450,000 元，验证不被豁免池放行
            _text_turn(
                "当前合同合计金额 1,450,000.00 元，单笔合同金额超过 50 万元（含）至 200 万元的，"
                "须经财务总监复核并由分管副总裁审批后方可签署 [C1]。"
            ),
        ]
    )
    runner, idx_mgr = _build_runner(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, idx_mgr)

    resp = await runner.answer(ChatRequest(question="汇总合同金额并对照制度", mode="agent"))
    assert resp.route_type == "HYBRID_AGENT"
    assert len(resp.sql_results) == 1
    assert resp.sql_results[0].semantic_warnings[0]["code"] == "UNAPPROVED_ROWS_MAY_BE_INCLUDED"

    # 校验回传给 Agent 的工具结果顶部注入显式告警
    second_turn_contents = tool_client.calls[1]["contents"]
    tool_resp_obj = second_turn_contents[2]["parts"][0]["functionResponse"]["response"]
    assert list(tool_resp_obj.keys())[0] == "semantic_warning_notice"
    assert "UNAPPROVED_ROWS_MAY_BE_INCLUDED" in tool_resp_obj["semantic_warning_notice"]
    assert tool_resp_obj["semantic_warnings"][0]["code"] == "UNAPPROVED_ROWS_MAY_BE_INCLUDED"

    # 带告警 SQL 严禁进入豁免池 -> 1,450,000.00 无法在 [C1] 原文锚定 -> 核验必拦截
    assert resp.verified_count == 0
    assert resp.dropped_count == 1

    # 校验落盘 query_traces.sql_debug.semantic_warnings
    async with db_manager.session_factory() as session:
        trace = (
            await session.execute(select(QueryTrace).where(QueryTrace.trace_id == resp.trace_id))
        ).scalar_one()
        persisted = trace.sql_debug["semantic_warnings"]
        assert len(persisted) == 1
        assert persisted[0]["code"] == "UNAPPROVED_ROWS_MAY_BE_INCLUDED"


@pytest.mark.asyncio
async def test_runner_excludes_mixed_scope_sql_from_exemption_and_persists_warning(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    tool_client = ScriptedToolClient(
        [
            _fc_turn(
                "sql_query",
                {
                    "sql": (
                        "SELECT SUM(metric_value) AS mixed_rev "
                        "FROM v_approved_financial_metrics WHERE metric_name LIKE '%营业收入%'"
                    ),
                    "intent": "未限定口径聚合所有营业收入行",
                },
            ),
            _fc_turn(
                "doc_search",
                {"query": "合同金额审批权限", "doc_category": "policy", "top_k": 5},
            ),
            # 混加结果（合并+母公司+分部+抵销+独立主体 = 4758097204.38）不应进入豁免池
            _text_turn(
                "跨口径混加营业收入为 4,758,097,204.38 元，"
                "单笔合同金额超过 50 万元（含）至 200 万元的，"
                "须经财务总监复核并由分管副总裁审批后方可签署 [C1]。"
            ),
        ]
    )
    runner, idx_mgr = _build_runner(tmp_path, pg_test_db_url, db_manager, tool_client=tool_client)
    await _seed_cross_source_data(db_manager, idx_mgr)
    await _seed_financial_metrics_sample(db_manager)

    resp = await runner.answer(ChatRequest(question="统计全部营业收入总和", mode="agent"))
    assert resp.route_type == "HYBRID_AGENT"
    assert resp.sql_results[0].semantic_warnings[0]["code"] == "MIXED_SCOPE_AGGREGATION"
    assert resp.verified_count == 0
    assert resp.dropped_count == 1

    async with db_manager.session_factory() as session:
        trace = (
            await session.execute(select(QueryTrace).where(QueryTrace.trace_id == resp.trace_id))
        ).scalar_one()
        assert trace.sql_debug["semantic_warnings"][0]["code"] == "MIXED_SCOPE_AGGREGATION"


@pytest.mark.parametrize(
    "attack_sql",
    [
        "DELETE FROM v_approved_contracts",
        "UPDATE v_approved_financial_metrics SET metric_value = 0",
        "DROP VIEW v_approved_contracts",
        (
            "WITH v_approved_contracts AS (SELECT * FROM audit_logs) "
            "SELECT * FROM v_approved_contracts"
        ),
    ],
)
def test_sql_guard_blocks_writes_and_cte_shadow_on_approved_views(attack_sql: str) -> None:
    res = validate_and_rewrite_readonly_sql(attack_sql, max_rows=50)
    assert res.allowed is False
    assert res.rewritten_sql is None
