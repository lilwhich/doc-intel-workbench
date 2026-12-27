from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import uuid
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.config import Settings
from app.db.models import AuditLog, ContractLedger, Document, ReviewQueueItem
from app.db.session import DatabaseManager
from app.errors import RetrievalError
from app.main import create_app
from app.schemas.chat import SQLResultSnapshot
from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.schemas.review import ReviewResolveRequest
from app.services.agent.calc_tool import SafeASTCalculator, evaluate_safe_expression
from app.services.agent.runner import _AgentRunState
from app.services.agent.sql_tool import SafeSQLTool, validate_and_rewrite_readonly_sql
from app.services.cleaning.engine import DeclarativeCleaningEngine, RawFieldInput
from app.services.cleaning.gatekeeper import ThreeTierGatekeeper, _is_raw_value_anchored
from app.services.demo_guard import DemoGuard
from app.services.ingestion.ocr_router import StubOCRProvider
from app.services.retrieval.citation_verifier import (
    CitationVerifier,
    prepare_tool_derived_numbers,
)
from app.services.retrieval.clients import EmbeddingResult
from app.services.retrieval.index_manager import IndexManager
from app.services.review.service import ReviewService
from tests.conftest import build_complex_table_pdf
from tests.test_agent_runner import ScriptedToolClient, _seed_cross_source_data
from tests.test_citation_verifier import _make_evidence
from tests.test_hybrid_retriever import (
    DeterministicEmbeddingStub,
    KeywordRerankStub,
    _seed_doc_with_chunks,
)
from tests.test_refusal_and_sse import StubChatClient
from tests.test_sql_guard import _seed_contract

# ==============================================================================
# 1. SQL 护栏纵深加固红队回归
# ==============================================================================


@pytest.mark.parametrize(
    "attack_sql",
    [
        # 非递归 CTE 同名遮蔽与系统表/非白名单表冲突
        "WITH audit_logs AS (SELECT * FROM audit_logs) SELECT * FROM audit_logs",
        "WITH pg_shadow AS (SELECT * FROM pg_shadow) SELECT * FROM pg_shadow",
        "WITH review_queue AS (SELECT * FROM contract_ledger) SELECT * FROM review_queue",
        "WITH pg_temp_x AS (SELECT * FROM contract_ledger) SELECT * FROM pg_temp_x",
        "WITH self_ref AS (SELECT * FROM self_ref) SELECT * FROM self_ref",
        "WITH a AS (SELECT * FROM b), b AS (SELECT * FROM contract_ledger) SELECT * FROM a",
        # 显式禁止 WITH RECURSIVE
        (
            "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t WHERE n < 10) "
            "SELECT * FROM t"
        ),
        # CROSS JOIN 与无条件笛卡尔积
        "SELECT * FROM contract_ledger a CROSS JOIN contract_ledger b",
        "SELECT * FROM contract_ledger a, contract_ledger b",
        "SELECT * FROM contract_ledger a JOIN documents d ON 1 = 1",
        "SELECT * FROM contract_ledger a JOIN documents d ON TRUE",
        # 严格函数白名单拦截全部危险/信息泄露/DoS 函数
        "SELECT table_to_xml('audit_logs', true, false, '')",
        "SELECT table_to_xml_and_xmlschema('audit_logs', true, false, '')",
        "SELECT database_to_xml(true, false, '')",
        "SELECT pg_ls_dir('.')",
        "SELECT pg_ls_waldir()",
        "SELECT pg_ls_logdir()",
        "SELECT pg_sleep_for('1s')",
        "SELECT pg_sleep_until(now())",
        "SELECT pg_try_advisory_lock(1)",
        "SELECT repeat('a', 1000000)",
        "SELECT regexp_matches('aaaaaaaaaaaaaaaaX', '(a+)+$')",
        "SELECT version()",
        "SELECT current_user",
        "SELECT session_user",
        "SELECT current_database()",
        "SELECT pg_catalog.lower('abc')",
        "SELECT public.table_to_xml('documents', true, false, '')",
    ],
)
def test_redteam_sql_guard_blocks_all_v14_bypasses(attack_sql: str) -> None:
    res = validate_and_rewrite_readonly_sql(attack_sql, max_rows=50)
    assert res.allowed is False, f"SQL 红队绕过未被拦截: {attack_sql}"
    assert res.rewritten_sql is None


def test_redteam_sql_guard_clamps_union_and_inner_subquery_limits() -> None:
    # UNION 内层超限 LIMIT 必须全部钳位，外层同步钳位
    u_res = validate_and_rewrite_readonly_sql(
        "(SELECT contract_no FROM contract_ledger LIMIT 500) "
        "UNION (SELECT contract_no FROM contract_ledger LIMIT 600)",
        max_rows=50,
    )
    assert u_res.allowed is True
    assert u_res.rewritten_sql is not None
    assert "500" not in u_res.rewritten_sql
    assert "600" not in u_res.rewritten_sql
    assert u_res.rewritten_sql.upper().count("LIMIT 50") >= 3

    # 子查询内层超限 LIMIT 与 FETCH 必须钳位
    sub_res = validate_and_rewrite_readonly_sql(
        "SELECT * FROM (SELECT contract_no FROM contract_ledger LIMIT 999) sub",
        max_rows=50,
    )
    assert sub_res.allowed is True
    assert sub_res.rewritten_sql is not None
    assert "999" not in sub_res.rewritten_sql
    assert sub_res.rewritten_sql.upper().count("LIMIT 50") == 2

    fetch_res = validate_and_rewrite_readonly_sql(
        "SELECT * FROM (SELECT contract_no FROM contract_ledger FETCH FIRST 800 ROWS ONLY) sub",
        max_rows=50,
    )
    assert fetch_res.allowed is True
    assert fetch_res.rewritten_sql is not None
    assert "800" not in fetch_res.rewritten_sql
    assert "FETCH" not in fetch_res.rewritten_sql.upper()

    # 合法只读分析函数与链式 CTE 继续放行
    ok_res = validate_and_rewrite_readonly_sql(
        """
        WITH base AS (
            SELECT c.contract_no, c.contract_amount, LOWER(c.party_a) AS pa,
                   DATE_TRUNC('month', c.start_date) AS m
            FROM contract_ledger c
            JOIN documents d ON c.source_doc_id = d.id
        ),
        ranked AS (
            SELECT contract_no, COALESCE(contract_amount, 0) AS amt,
                   ROW_NUMBER() OVER (ORDER BY contract_amount DESC) AS rn
            FROM base
        )
        SELECT COUNT(*) AS cnt, ROUND(SUM(amt), 2) AS total_amt FROM ranked
        """,
        max_rows=50,
    )
    assert ok_res.allowed is True


@pytest.mark.asyncio
async def test_redteam_pg16_readonly_role_blocks_non_whitelist_tables(
    db_manager: DatabaseManager,
) -> None:
    """验证数据库内核层最小权限角色 doc_intel_sql_ro 仅允许读 3 张白名单表。"""
    await _seed_contract(db_manager, contract_no="HT-ROLE-01", amount=Decimal("320000.00"))

    tool = SafeSQLTool(
        session_factory=db_manager.session_factory,
        max_rows=50,
        readonly_role="doc_intel_sql_ro",
    )
    ok = await tool.execute("SELECT contract_no, contract_amount FROM contract_ledger")
    assert ok.ok is True
    assert ok.row_count == 1
    assert tool._role_available is True

    # 直接在事务中切换至 doc_intel_sql_ro，验证内核层硬拒绝非白名单表与写操作
    for forbidden_sql in (
        "SELECT * FROM audit_logs",
        "SELECT * FROM review_queue",
        "SELECT * FROM document_chunks",
        "SELECT * FROM query_traces",
        "SELECT * FROM cleaning_lineage_logs",
        "DELETE FROM contract_ledger",
    ):
        with pytest.raises((DBAPIError, SQLAlchemyError)):
            async with db_manager.session_factory() as session, session.begin():
                await session.execute(text('SET LOCAL ROLE "doc_intel_sql_ro"'))
                await session.execute(text(forbidden_sql))


# ==============================================================================
# 2. 引用核验与门控反幻觉红队回归
# ==============================================================================


def _verify(
    claim: str,
    content: str,
    *,
    tools: list[object] | None = None,
    section_title: str = "测试章节",
):
    ev = _make_evidence("C1", content, section_title=section_title)
    return CitationVerifier(min_fuzzy_score=0.3).verify(
        answer_text=claim,
        evidences=[ev],
        tool_derived_numbers=tools,
    )


@pytest.mark.parametrize(
    ("content", "claim", "tools"),
    [
        # 禁止带单位数字丢单位退化为裸数字匹配
        ("第12条：违约责任由乙方承担。", "违约赔偿金额为 12亿元 [C1]。", None),
        ("2026年采购工作计划如下。", "采购预算为 2026万元 [C1]。", None),
        # 收紧容差：拦截 0亿元 以 5000 万容差匹配 80 万
        ("合同金额为 80万元。", "合同金额为 0亿元 [C1]。", None),
        ("合同金额为 800,000.00元。", "合同金额为 0.00亿元 [C1]。", None),
        ("合同金额为 1.4亿元。", "合同金额为 1亿元 [C1]。", None),
        # 百分比小数变体边界：拦截 800% 命中 800000 与 6% 命中 16%
        ("合同金额为 800,000 元。", "合同增幅为 800% [C1]。", None),
        ("增值税税率为 16%。", "增值税税率为 6% [C1]。", None),
        # 消除 万元 上下文污染块内条款号：拦截 第12条 -> 120,000元
        (
            "单笔合同超过50万元须经财务总监审批。第12条：违约责任。",
            "违约金为 120,000元 [C1]。",
            None,
        ),
        # 正负号与涨跌方向反转必须拦截
        ("2024年度营业收入同比下降 7.92%。", "2024年度营业收入同比增长 7.92% [C1]。", None),
        (
            "归属于上市公司股东的净利润为 -500万元。",
            "归属于上市公司股东的净利润为 500万元 [C1]。",
            None,
        ),
        ("营业收入同比变动如下。", "营业收入同比增长 7.92% [C1]。", ["-7.92%"]),
        # 一位数与中文常见数值篡改必须拦截
        ("交付期限为 5 天，合同总金额 50 万元。", "交付期限为 3 天 [C1]。", None),
        ("交付期限为 5 天，合同总金额 50 万元。", "合同总金额为 5 万元 [C1]。", None),
        ("保密期限为 2 年，增值税税率 6%。", "保密期限为五年 [C1]。", None),
        ("保密期限为 2 年，增值税税率 6%。", "增值税税率为百分之十三 [C1]。", None),
        # 取消原文无年份时跳过 1900-2099
        ("合同总金额为 1,205,000.00 元。", "2026年合同总金额为 1,205,000.00 元 [C1]。", None),
        ("合同总金额为 1,205,000.00 元。", "合同数量为 2000 [C1]。", None),
        # 工具值不再无条件派生 v/100，严禁对 UUID/字符串跑正则抽数
        ("合同总金额由台账汇总得出。", "合同总金额为 10 元 [C1]。", [Decimal("1000.00")]),
        (
            "合同信息由台账查得。",
            "合同编号尾号 8400 金额 550 元 [C1]。",
            ["550e8400-e29b-41d4-a716-446655440000"],
        ),
    ],
)
def test_redteam_citation_verifier_blocks_all_hallucination_bypasses(
    content: str,
    claim: str,
    tools: list[object] | None,
) -> None:
    summary = _verify(claim, content, tools=tools)
    assert summary.verified_count == 0, f"引用核验未拦截幻觉: claim={claim!r} content={content!r}"
    assert summary.dropped_count == 1


def test_redteam_citation_verifier_allows_valid_cn_numerals_and_matching_direction() -> None:
    s_cn = _verify(
        "保密期限为两年，增值税税率为百分之六 [C1]。",
        "保密期限为 2 年，增值税税率 6%。",
    )
    assert s_cn.verified_count == 1

    s_dir = _verify(
        "营业收入同比下降 7.92% [C1]。",
        "营业收入同比变动如下。",
        tools=["-7.92%"],
    )
    assert s_dir.verified_count == 1


def test_redteam_runner_tool_derived_values_filters_uuids_ids_and_text() -> None:
    state = _AgentRunState(start_ts=0.0)
    state.sql_results.append(
        SQLResultSnapshot(
            intent="查台账",
            sql=(
                "SELECT id, source_doc_id, contract_no, contract_amount, payment_terms "
                "FROM contract_ledger"
            ),
            columns=["id", "source_doc_id", "contract_no", "contract_amount", "payment_terms"],
            rows=[
                {
                    "id": "550e8400-e29b-41d4-a716-446655440000",
                    "source_doc_id": "12345678-1234-5678-1234-567812345678",
                    "contract_no": "HT-2026-0101",
                    "contract_amount": "1205000.00",
                    "payment_terms": "验收后30日内支付999元尾款",
                }
            ],
            row_count=1,
        )
    )
    state.calc_results.append(
        {"ok": True, "result": "2492520067.15", "formatted_percent": "-7.92%"}
    )

    raw_vals = state.tool_derived_values()
    nums, codes = prepare_tool_derived_numbers(raw_vals)
    assert Decimal("1205000.00") in nums
    assert Decimal("2492520067.15") in nums
    assert Decimal("-0.0792") in nums
    assert "ht-2026-0101" in codes
    # 严禁提取 UUID/ID、普通文本中的 30 / 999，严禁派生 v/100（12050）与正号翻转（+0.0792）
    for forbidden in (
        Decimal("550"),
        Decimal("8400"),
        Decimal("30"),
        Decimal("999"),
        Decimal("12050"),
        Decimal("0.0792"),
    ):
        assert forbidden not in nums


def test_redteam_gatekeeper_raw_value_uses_numeric_boundary() -> None:
    # 子串 464511 严禁命中 2,464,511,024.69
    assert (
        _is_raw_value_anchored(
            "464511",
            "营业收入 2,464,511,024.69 元",
            "合并利润表 营业收入 2,464,511,024.69 元",
        )
        is False
    )
    # 合法 1000 等价匹配 1,000.00 仍应放行
    assert (
        _is_raw_value_anchored(
            "¥1000",
            "合同总金额：¥1,000.00",
            "合同总金额：¥1,000.00",
        )
        is True
    )

    cfg = Settings(_env_file=None)
    engine = DeclarativeCleaningEngine.from_yaml(cfg.mappings_dir / cfg.report_rules_file)
    chunk = ChunkSourceRef(
        chunk_index=0,
        chunk_type="table",
        section_title="合并利润表",
        content="| 营业收入 | 2,464,511,024.69 |",
        page_num=5,
        bbox=[],
    )
    anchored = [
        AnchoredFieldExtraction(
            raw_key="entity_name",
            raw_value="测试公司",
            evidence_quote="测试公司",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content="测试公司 2024年度 单位：元 | 营业收入 | 2,464,511,024.69 |",
            evidence_bbox=[],
        ),
        AnchoredFieldExtraction(
            raw_key="fiscal_period",
            raw_value="2024年度",
            evidence_quote="2024年度",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content="测试公司 2024年度 单位：元 | 营业收入 | 2,464,511,024.69 |",
            evidence_bbox=[],
        ),
        AnchoredFieldExtraction(
            raw_key="metric_name",
            raw_value="营业收入",
            evidence_quote="营业收入",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content="测试公司 2024年度 单位：元 | 营业收入 | 2,464,511,024.69 |",
            evidence_bbox=[],
        ),
        AnchoredFieldExtraction(
            raw_key="metric_value",
            raw_value="464511",
            evidence_quote="| 营业收入 | 2,464,511,024.69 |",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content="测试公司 2024年度 单位：元 | 营业收入 | 2,464,511,024.69 |",
            evidence_bbox=[],
        ),
        AnchoredFieldExtraction(
            raw_key="metric_unit",
            raw_value="元",
            evidence_quote="单位：元",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content="测试公司 2024年度 单位：元 | 营业收入 | 2,464,511,024.69 |",
            evidence_bbox=[],
        ),
    ]
    cleaning_res = engine.clean_record(
        [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in anchored]
    )
    gate_res = ThreeTierGatekeeper(engine).evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    assert gate_res.needs_review is True
    assert gate_res.field_evaluations["metric_value"].review_candidate is not None
    assert (
        gate_res.field_evaluations["metric_value"].review_candidate.trigger_tier
        == "TIER2_GROUNDING"
    )


# ==============================================================================
# 3. DEMO_MODE、计算器 DoS 与 ZIP 炸弹红队回归
# ==============================================================================


def test_redteam_calc_blocks_exponent_dos_infinity_nan_and_formats_10_pow_28() -> None:
    calc = SafeASTCalculator(max_expr_length=256, max_ast_depth=20, max_exponent=100)

    # 链式幂指数膨胀 DoS（旧版吐出 1MB 字符串）必须毫秒级拒绝
    r_dos = calc.evaluate("((((10**-100)**100)**99))")
    assert r_dos.ok is False
    assert r_dos.result is None

    r_dos_pos = calc.evaluate("((10**50)**50)")
    assert r_dos_pos.ok is False

    # Infinity / 极大浮点常量必须返回 ok=False
    for inf_expr in ("1e309", "-1e309", "1e308 * 10"):
        r_inf = calc.evaluate(inf_expr)
        assert r_inf.ok is False, f"未拦截非有限值: {inf_expr}"
        assert r_inf.result is None

    # 10**28 必须正常格式化而不抛 InvalidOperation
    r_28 = evaluate_safe_expression("10**28")
    assert r_28.ok is True
    assert r_28.result == "10000000000000000000000000000"


def test_redteam_demo_guard_bounded_lru_and_atomic_hit_many() -> None:
    guard = DemoGuard(max_keys=32)
    for idx in range(200):
        guard.hit(
            bucket="chat_rpm",
            ip=f"198.51.100.{idx}",
            limit=5,
            window=60.0,
            message="limit",
        )
    assert len(guard._events) <= 32

    # 原子多桶检查：Daily 已满时，再次被拦截绝不得污染 RPM 桶
    atomic_guard = DemoGuard(max_keys=32)
    checks = [
        ("chat_rpm", 5, 60.0, "rpm"),
        ("chat_daily", 2, 86400.0, "daily"),
    ]
    atomic_guard.hit_many(ip="1.2.3.4", checks=checks)
    atomic_guard.hit_many(ip="1.2.3.4", checks=checks)
    assert len(atomic_guard._events[("chat_rpm", "1.2.3.4")]) == 2
    assert len(atomic_guard._events[("chat_daily", "1.2.3.4")]) == 2

    with pytest.raises(Exception, match="daily"):
        atomic_guard.hit_many(ip="1.2.3.4", checks=checks)

    # RPM 桶计数必须保持 2（未因 Daily 失败而被递增到 3）
    assert len(atomic_guard._events[("chat_rpm", "1.2.3.4")]) == 2


@pytest.mark.asyncio
async def test_redteam_demo_mode_blocks_review_mutation_spoofed_xff_and_limits_page_image(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, monkeypatch
) -> None:
    # 1. 默认 trust_proxy_headers=False：伪造 X-Forwarded-For / X-Real-IP 无法绕过限流
    settings_direct = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "u1",
        chroma_persist_dir=tmp_path / "c1",
        demo_mode=True,
        trust_proxy_headers=False,
        demo_chat_rpm_per_ip=2,
        demo_chat_daily_per_ip=40,
        demo_page_image_rpm_per_ip=2,
        rag_min_rerank_score=0.35,
    )
    app_direct = create_app(
        settings=settings_direct,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.90),
        chat_client=StubChatClient(chunks=["测试回答 [C1]。"]),
        tool_client=ScriptedToolClient([]),
        enable_extraction=False,
        enable_indexing=False,
    )
    await _seed_cross_source_data(db_manager, app_direct.state.index_manager)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_direct), base_url="http://testserver"
    ) as client:
        # 复核 resolve / reject 在 DEMO_MODE 下必须返回 403
        rid = uuid.uuid4()
        r_res = await client.post(
            f"/api/v1/reviews/{rid}/resolve",
            json={"resolved_value": "6%", "operator": "attacker"},
        )
        assert r_res.status_code == 403
        assert r_res.json()["error"]["code"] == "DEMO_REVIEW_FORBIDDEN"

        r_rej = await client.post(
            f"/api/v1/reviews/{rid}/reject",
            json={"operator": "attacker"},
        )
        assert r_rej.status_code == 403
        assert r_rej.json()["error"]["code"] == "DEMO_REVIEW_FORBIDDEN"

        # 换不同伪造 XFF / X-Real-IP，trust_proxy_headers=False 时仍被同一 client.host 限流
        q = {"question": "合同金额超过200万元时审批权限是什么？", "mode": "rag"}
        for fake_ip in ("203.0.113.1", "203.0.113.2"):
            resp = await client.post(
                "/api/v1/chat",
                json=q,
                headers={"X-Forwarded-For": fake_ip, "X-Real-IP": fake_ip},
            )
            assert resp.status_code == 200
        blocked = await client.post(
            "/api/v1/chat",
            json=q,
            headers={"X-Forwarded-For": "203.0.113.3", "X-Real-IP": "203.0.113.3"},
        )
        assert blocked.status_code == 429

        # 页面图像缓存 + 限流验证
        pdf_bytes = build_complex_table_pdf(tmp_path / "page_cache.pdf").read_bytes()
        doc_id = uuid.uuid4()
        stored = settings_direct.resolved_upload_dir / f"{doc_id}.pdf"
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_bytes(pdf_bytes)
        async with db_manager.session_factory() as session, session.begin():
            session.add(
                Document(
                    id=doc_id,
                    file_name="page_cache.pdf",
                    file_type="pdf",
                    file_hash=hashlib.sha256(pdf_bytes).hexdigest(),
                    doc_category="policy",
                    file_size_bytes=len(pdf_bytes),
                    page_count=1,
                    status="PARSED",
                    storage_path=str(stored),
                )
            )

        render_calls = 0
        from app.api import documents as docs_api

        orig_render = docs_api.render_pdf_page_png

        def _counting_render(*args, **kwargs):
            nonlocal render_calls
            render_calls += 1
            return orig_render(*args, **kwargs)

        monkeypatch.setattr(docs_api, "render_pdf_page_png", _counting_render)

        i1 = await client.get(f"/api/v1/documents/{doc_id}/pages/1/image")
        i2 = await client.get(f"/api/v1/documents/{doc_id}/pages/1/image")
        i3 = await client.get(f"/api/v1/documents/{doc_id}/pages/1/image")
        assert i1.status_code == 200
        assert i2.status_code == 200
        assert "max-age=300" in i2.headers.get("cache-control", "")
        assert render_calls == 1  # 第 2 次命中内存缓存
        assert i3.status_code == 429

    # 2. trust_proxy_headers=True：优先信任 Nginx 覆写的 X-Real-IP，忽略伪造 XFF
    settings_proxy = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "u2",
        chroma_persist_dir=tmp_path / "c2",
        demo_mode=True,
        trust_proxy_headers=True,
        demo_chat_rpm_per_ip=1,
        rag_min_rerank_score=0.35,
    )
    app_proxy = create_app(
        settings=settings_proxy,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.90),
        chat_client=StubChatClient(chunks=["测试回答 [C1]。"]),
        tool_client=ScriptedToolClient([]),
        enable_extraction=False,
        enable_indexing=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_proxy), base_url="http://testserver"
    ) as client:
        q = {"question": "合同金额超过200万元时审批权限是什么？", "mode": "rag"}
        r1 = await client.post(
            "/api/v1/chat",
            json=q,
            headers={"X-Real-IP": "198.51.100.77", "X-Forwarded-For": "10.0.0.1"},
        )
        assert r1.status_code == 200
        # 相同 X-Real-IP 但改写 XFF 仍被限流
        r2 = await client.post(
            "/api/v1/chat",
            json=q,
            headers={"X-Real-IP": "198.51.100.77", "X-Forwarded-For": "10.0.0.2"},
        )
        assert r2.status_code == 429


def _build_zip_bomb_docx(uncompressed_bytes: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        payload = b"<w:document>" + b"A" * uncompressed_bytes + b"</w:document>"
        zf.writestr("word/document.xml", payload)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_redteam_upload_blocks_zip_bomb_and_streams_oversized_413(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        max_upload_size_bytes=256 * 1024,  # 256 KB
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. 高压缩比 ZIP 炸弹（5MB 重复字节压缩后仅 ~6KB）
        bomb_ratio = _build_zip_bomb_docx(5 * 1024 * 1024)
        assert len(bomb_ratio) < 50 * 1024
        resp_ratio = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("bomb.docx", bomb_ratio, "application/octet-stream")},
        )
        assert resp_ratio.status_code == 400
        assert "ZIP" in resp_ratio.json()["error"]["message"]

        # 2. 解压总体积超 50MB 的 ZIP 炸弹
        bomb_size = _build_zip_bomb_docx(55 * 1024 * 1024)
        assert len(bomb_size) < settings.max_upload_size_bytes
        resp_size = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("huge_bomb.docx", bomb_size, "application/octet-stream")},
        )
        assert resp_size.status_code == 413

        # 3. 分块流式超限上传立即返回 413
        oversized_pdf = b"%PDF-1.7\n" + b"X" * (300 * 1024)
        resp_413 = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("too_big.pdf", oversized_pdf, "application/pdf")},
        )
        assert resp_413.status_code == 413


# ==============================================================================
# 4. 并发竞态与崩溃自愈红队回归
# ==============================================================================


@pytest.mark.asyncio
async def test_redteam_concurrent_last_two_reviews_do_not_brick_doc_and_return_fresh_sync_state(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """并发提交同一文档最后两条 OPEN 复核项：
    - FOR UPDATE 串行化后文档必收敛至 INDEXED，绝不永久卡死在 NEEDS_REVIEW；
    - 最后一条完成热同步的响应必须直接返回 vector_synced=True 与 document_status='INDEXED'。
    """
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=DeterministicEmbeddingStub(),
    )
    review_svc = ReviewService(
        settings=settings,
        post_review_sync_hook=idx_mgr.sync_after_review,
    )

    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="concurrent_review.pdf",
        doc_category="contract",
        status="NEEDS_REVIEW",
        chunks=[("核心条款", "合同金额 500,000.00 元，税率 6%，到期 2026-12-31。", 1)],
    )
    record_id = uuid.uuid4()
    r1_id = uuid.uuid4()
    r2_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            ContractLedger(
                id=record_id,
                source_doc_id=doc_id,
                contract_no="HT-RACE-01",
                contract_name="并发复核测试合同",
                party_a="甲方公司",
                party_b="乙方公司",
                contract_amount=Decimal("500000.00"),
                currency="CNY",
                tax_rate=None,
                start_date=date(2026, 1, 1),
                end_date=None,
                review_status="PENDING_REVIEW",
            )
        )
        session.add(
            ReviewQueueItem(
                id=r1_id,
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=record_id,
                field_name="tax_rate",
                extracted_value=None,
                raw_value="7%",
                evidence_bbox=[],
                trigger_tier="TIER1_RULE",
                trigger_reason="非法税率",
                status="OPEN",
            )
        )
        session.add(
            ReviewQueueItem(
                id=r2_id,
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=record_id,
                field_name="end_date",
                extracted_value=None,
                raw_value="2025-12-31",
                evidence_bbox=[],
                trigger_tier="TIER1_RULE",
                trigger_reason="日期倒挂",
                status="OPEN",
            )
        )

    async def _resolve(rid: uuid.UUID, val: str):
        async with db_manager.session_factory() as s:
            return await review_svc.resolve_review(
                s,
                rid,
                ReviewResolveRequest(resolved_value=val, operator="concurrent_auditor"),
            )

    res1, res2 = await asyncio.gather(
        _resolve(r1_id, "6%"),
        _resolve(r2_id, "2026-12-31"),
    )

    remaining_counts = sorted([res1.remaining_open_reviews, res2.remaining_open_reviews])
    assert remaining_counts == [0, 1]

    final_resp = res1 if res1.remaining_open_reviews == 0 else res2
    assert final_resp.ledger_review_status == "MANUALLY_APPROVED"
    # 热同步完成后再 refresh，接口必须返回真实最新状态
    assert final_resp.document_status == "INDEXED"
    assert final_resp.audit_log.vector_synced is True

    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.status == "INDEXED"
        audits = (
            await session.execute(select(AuditLog).where(AuditLog.doc_id == doc_id))
        ).scalars().all()
        assert len(audits) == 2
        assert all(a.vector_synced is True for a in audits)


@pytest.mark.asyncio
async def test_redteam_index_per_doc_concurrency_exact_audit_snapshot_and_preserve_healthy_index(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """
    一次性验证 IndexManager 3 项核心并发/容错加固：
    1. 不同 doc_id 建索引的外部 Embedding 请求真正并发执行（不再受全局锁串行阻塞）；
    2. 仅对构造摘要前快照记录的 audit_log_ids 标 vector_synced=True，不误标并发新审计；
    3. 已 INDEXED 文档重索引在 Embedding 阶段遇 429 时，严禁删掉健康旧向量或降级状态。
    """
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )

    # --- 1. 不同 doc_id 并发 Embedding 不互锁 ---
    in_flight = 0
    max_in_flight = 0
    both_entered = asyncio.Event()

    class _ConcurrentEmbStub:
        async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight >= 2:
                both_entered.set()
            try:
                await asyncio.wait_for(both_entered.wait(), timeout=2.0)
            finally:
                in_flight -= 1
            return EmbeddingResult(
                vectors=[[0.5, 0.5, 0.5, 0.5, 0.0, 0.0, 0.0, 0.0] for _ in texts],
                latency_ms=5,
                model="concurrent-stub",
            )

    mgr1 = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=_ConcurrentEmbStub(),
    )
    doc_a = await _seed_doc_with_chunks(
        db_manager,
        file_name="doc_a.pdf",
        doc_category="policy",
        status="EXTRACTED",
        chunks=[("A", "文档 A 内容", 1)],
    )
    doc_b = await _seed_doc_with_chunks(
        db_manager,
        file_name="doc_b.pdf",
        doc_category="policy",
        status="EXTRACTED",
        chunks=[("B", "文档 B 内容", 1)],
    )
    await asyncio.gather(mgr1.index_document(doc_a), mgr1.index_document(doc_b))
    assert max_in_flight >= 2

    # --- 2. 精确 audit_log_ids 快照：建索引期间新插入的审计日志不得被误标为 vector_synced=True ---
    doc_c = await _seed_doc_with_chunks(
        db_manager,
        file_name="doc_c.pdf",
        doc_category="contract",
        status="EXTRACTED",
        chunks=[("C", "合同 C 正文", 1)],
    )
    rec_c = uuid.uuid4()
    rev1_c = uuid.uuid4()
    rev2_c = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            ReviewQueueItem(
                id=rev1_c,
                doc_id=doc_c,
                target_table="contract_ledger",
                record_id=rec_c,
                field_name="tax_rate",
                trigger_tier="TIER1_RULE",
                trigger_reason="test1",
                status="RESOLVED",
            )
        )
        session.add(
            ReviewQueueItem(
                id=rev2_c,
                doc_id=doc_c,
                target_table="contract_ledger",
                record_id=rec_c,
                field_name="end_date",
                trigger_tier="TIER1_RULE",
                trigger_reason="test2",
                status="RESOLVED",
            )
        )
        await session.flush()
        pre_audit = AuditLog(
            review_id=rev1_c,
            doc_id=doc_c,
            target_table="contract_ledger",
            record_id=rec_c,
            field_name="tax_rate",
            before_value="0.07",
            after_value="0.06",
            operator="op1",
            vector_synced=False,
        )
        session.add(pre_audit)
        await session.flush()
        pre_audit_id = pre_audit.id

    late_audit_id_holder: list[int] = []

    class _InsertLateAuditEmbStub:
        async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
            # 模拟 Embedding 期间并发写入一条新的审计日志
            async with db_manager.session_factory() as s, s.begin():
                late = AuditLog(
                    review_id=rev2_c,
                    doc_id=doc_c,
                    target_table="contract_ledger",
                    record_id=rec_c,
                    field_name="end_date",
                    before_value="2025-12-31",
                    after_value="2026-12-31",
                    operator="op2",
                    vector_synced=False,
                )
                s.add(late)
                await s.flush()
                late_audit_id_holder.append(late.id)
            return EmbeddingResult(
                vectors=[[0.5, 0.5, 0.5, 0.5, 0.0, 0.0, 0.0, 0.0] for _ in texts],
                latency_ms=2,
                model="late-audit-stub",
            )

    mgr2 = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=_InsertLateAuditEmbStub(),
    )
    resp_c = await mgr2.index_document(doc_c)
    assert resp_c.vector_synced_audits == 1
    async with db_manager.session_factory() as session:
        a_pre = (
            await session.execute(select(AuditLog).where(AuditLog.id == pre_audit_id))
        ).scalar_one()
        a_late = (
            await session.execute(
                select(AuditLog).where(AuditLog.id == late_audit_id_holder[0])
            )
        ).scalar_one()
        assert a_pre.vector_synced is True
        assert a_late.vector_synced is False

    # --- 3. 已 INDEXED 文档重索引遇 429 且未改动旧索引时，健康旧向量必须完好保留 ---
    class _Fail429EmbStub:
        async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
            raise RetrievalError("HTTP 429 Too Many Requests")

    mgr_fail = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=_Fail429EmbStub(),
    )
    await mgr_fail.startup_load_bm25()
    chroma_before = await mgr_fail.chroma_count()
    bm25_before = await mgr_fail.bm25_index.count()
    assert chroma_before == 3
    assert bm25_before == 3

    with pytest.raises(RetrievalError, match="429"):
        await mgr_fail.index_document(doc_c)

    assert await mgr_fail.chroma_count() == chroma_before
    assert await mgr_fail.bm25_index.count() == bm25_before
    async with db_manager.session_factory() as session:
        doc_c_after = (
            await session.execute(select(Document).where(Document.id == doc_c))
        ).scalar_one()
        assert doc_c_after.status == "INDEXED"


@pytest.mark.asyncio
async def test_redteam_reconcile_on_startup_detects_missing_chroma_vectors(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, caplog
) -> None:
    """Chroma 缺失预期向量（expected - stored）时，启动对账不得假报 clean，必须降级并对齐三方。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=DeterministicEmbeddingStub(),
    )
    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="missing_vec.pdf",
        doc_category="policy",
        status="EXTRACTED",
        chunks=[("第1章", "重要制度条款一", 1), ("第2章", "重要制度条款二", 2)],
    )
    await mgr.index_document(doc_id)
    assert await mgr.chroma_count() == 2

    # 模拟 Chroma 向量丢失 1 条（部分损坏）
    def _delete_one_vector() -> None:
        with mgr._chroma_lock:
            col = mgr._get_collection()
            first_id = (col.get().get("ids") or [])[0]
            col.delete(ids=[first_id])

    await asyncio.to_thread(_delete_one_vector)
    assert await mgr.chroma_count() == 1

    with caplog.at_level(logging.INFO):
        report = await mgr.reconcile_on_startup()

    assert report.missing_vectors_detected == 1
    assert report.missing_vector_doc_ids == [str(doc_id)]
    assert report.pg_indexed_chunks == 0
    assert report.chroma_count_after == 0
    assert report.bm25_loaded_chunks == 0
    assert "Startup reconciliation clean" not in caplog.text

    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.status == "EXTRACTED"
        assert doc.error_message is not None and "缺失向量" in doc.error_message


@pytest.mark.asyncio
async def test_redteam_concurrent_retry_and_failed_reupload_are_atomic(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, monkeypatch
) -> None:
    """并发双击 /retry 与并发失败重传仅允许 1 个请求原子抢占成功，杜绝重复调度互杀。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
    )
    scheduled_docs: list[uuid.UUID] = []

    async def _recording_process(did: uuid.UUID) -> None:
        scheduled_docs.append(did)

    monkeypatch.setattr(app.state.ingestion_pipeline, "process_document", _recording_process)

    pdf_bytes = build_complex_table_pdf(tmp_path / "race_retry.pdf").read_bytes()
    doc_id = uuid.uuid4()
    stored = settings.resolved_upload_dir / f"{doc_id}.pdf"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(pdf_bytes)

    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="race_retry.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(pdf_bytes).hexdigest(),
                doc_category="policy",
                file_size_bytes=len(pdf_bytes),
                page_count=0,
                status="FAILED",
                error_message="initial failure",
                storage_path=str(stored),
                version=1,
            )
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. 并发双击 /retry：仅 1 个 202，另 1 个 409
        r1, r2 = await asyncio.gather(
            client.post(f"/api/v1/documents/{doc_id}/retry"),
            client.post(f"/api/v1/documents/{doc_id}/retry"),
        )
        assert sorted([r1.status_code, r2.status_code]) == [202, 409]
        assert len(scheduled_docs) == 1

        # 重置回 FAILED，测并发失败重传
        scheduled_docs.clear()
        async with db_manager.session_factory() as session, session.begin():
            await session.execute(
                update(Document)
                .where(Document.id == doc_id)
                .values(status="FAILED", version=2)
            )

        u1, u2 = await asyncio.gather(
            client.post(
                "/api/v1/documents/upload",
                files={"file": ("race_retry.pdf", pdf_bytes, "application/pdf")},
                data={"doc_category": "policy"},
            ),
            client.post(
                "/api/v1/documents/upload",
                files={"file": ("race_retry.pdf", pdf_bytes, "application/pdf")},
                data={"doc_category": "policy"},
            ),
        )
        assert sorted([u1.status_code, u2.status_code]) == [200, 202]
        assert len(scheduled_docs) == 1

        async with db_manager.session_factory() as session:
            doc = (
                await session.execute(select(Document).where(Document.id == doc_id))
            ).scalar_one()
            assert doc.version == 3


# ==============================================================================
# 5. v1.4 Batch 2：去应试硬编码、死配置清理、归因修复与服务初始化/版本一致性回归
# ==============================================================================


def test_v14_prompts_free_of_exam_hardcoding_and_dead_config_removed() -> None:
    root = Path(__file__).resolve().parent.parent
    agent_prompt = (root / "configs" / "prompts" / "agent_system_v1.txt").read_text(
        encoding="utf-8"
    )
    rag_prompt = (root / "configs" / "prompts" / "rag_answer_v1.txt").read_text(
        encoding="utf-8"
    )
    for banned in ("HT-2026-0101", "超过1000万元是否需董事会审议", "2024年1月1日"):
        assert banned not in agent_prompt
        assert banned not in rag_prompt

    # 死配置 router_llm_confirm_borderline 已彻底移除
    assert not hasattr(Settings(_env_file=None), "router_llm_confirm_borderline")

    # 版本号统一为 1.5.1
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "1.5.1"' in pyproject


def test_v14_citation_failure_analyzer_never_labels_pure_rag_as_tool_derived() -> None:
    from scripts.analyze_citation_failures import _classify_record_offline

    # 纯 RAG_ONLY 零工具调用且含等式心算 -> 归入 D，严禁误归为 A（工具派生值误杀）
    cat_rag, _detail = _classify_record_offline(
        {
            "id": "L3-99",
            "layer": "L3",
            "route_type": "RAG_ONLY",
            "question": "出差3晚4天最高报销多少？",
            "answer_preview": "住宿 600 × 3 = 1,800 元 [C1]。",
            "dropped_count": 1,
            "is_refused": False,
        },
        chunks=[],
        corpus_numbers=[],
        matched_trace=None,
    )
    assert cat_rag == "D"

    # 真实 HYBRID_AGENT 含工具调用 -> 允许归入 A
    cat_agent, _detail2 = _classify_record_offline(
        {
            "id": "L3-99",
            "layer": "L3",
            "route_type": "HYBRID_AGENT",
            "question": "出差3晚4天最高报销多少？",
            "answer_preview": "住宿 600 × 3 = 1,800 元 [C1]。",
            "dropped_count": 1,
            "is_refused": False,
        },
        chunks=[],
        corpus_numbers=[],
        matched_trace=None,
    )
    assert cat_agent == "A"


@pytest.mark.asyncio
async def test_v14_main_app_builds_services_once_sets_version_and_logs_500(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, caplog
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
    )
    assert app.version == "1.5.1"
    mgr_before_lifespan = app.state.index_manager

    # 注入一个测试路由触发未捕获异常，验证 500 处理器写入 logger.exception 堆栈
    @app.get("/_test_boom_v14")
    async def _boom():
        raise RuntimeError("boom-v14-stacktrace-check")

    async with app.router.lifespan_context(app):
        assert app.state.index_manager is mgr_before_lifespan
        with caplog.at_level(logging.ERROR):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                resp = await client.get("/_test_boom_v14")
        assert resp.status_code == 500
        assert "boom-v14-stacktrace-check" in caplog.text
