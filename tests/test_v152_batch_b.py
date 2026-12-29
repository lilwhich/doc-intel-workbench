from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from app.config import Settings, get_settings
from app.db.migrate import apply_migrations
from app.db.models import Document, DocumentChunk, FinancialMetricsLedger, ReviewQueueItem
from app.db.session import DatabaseManager
from app.schemas.extraction import (
    LLMCallResult,
    LLMExtractedField,
    LLMFinancialMetricRecord,
    LLMReportExtractionOutput,
    TokenUsage,
)
from app.schemas.parsing import BBox, ParsedBlock, ParsedDocument
from app.services.agent.sql_tool import SafeSQLTool
from app.services.cleaning.engine import DeclarativeCleaningEngine
from app.services.cleaning.gatekeeper import _is_raw_value_anchored
from app.services.cleaning.registry import (
    detect_monetary_unit_multiplier,
    detect_table_context_monetary_unit,
    parse_metric_number,
    to_simplified_finance,
)
from app.services.extraction.pipeline import ExtractionPipeline
from app.services.ingestion.chunker import chunk_document
from app.services.ingestion.pdf_parser import _dedupe_horizontal_header_colspan
from app.services.retrieval.citation_verifier import CitationVerifier
from app.services.retrieval.clients import RerankResult, RerankScoreItem
from app.services.retrieval.hybrid_retriever import HybridRetriever, RetrievedEvidence
from app.services.retrieval.index_manager import IndexManager
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub

TModel = TypeVar("TModel", bound=BaseModel)


class _ScriptedStructuredLLM:
    def __init__(self, output: BaseModel) -> None:
        self._output = output

    async def generate_structured(
        self,
        *,
        prompt: str,
        response_model: type[TModel],
        temperature: float = 0.0,
    ) -> LLMCallResult[TModel]:
        assert isinstance(self._output, response_model)
        return LLMCallResult(
            data=self._output,
            latency_ms=5,
            token_usage=TokenUsage(prompt_tokens=20, completion_tokens=20, total_tokens=40),
        )


class _TargetedReranker:
    """只把包含 target_keyword 的候选块排在 Top-1 并给高分，用于精确测试检索后上下文扩展。"""

    def __init__(self, target_keyword: str, *, hit_score: float = 0.92) -> None:
        self._kw = target_keyword
        self._hit_score = hit_score

    async def rerank(self, *, query: str, documents: list[str], top_n: int) -> RerankResult:
        scored: list[RerankScoreItem] = []
        for idx, doc in enumerate(documents):
            sc = self._hit_score if self._kw in doc else 0.20
            scored.append(RerankScoreItem(index=idx, relevance_score=sc))
        scored.sort(key=lambda item: item.relevance_score, reverse=True)
        return RerankResult(items=scored[:top_n], latency_ms=1)


# ==============================================================================
# 模块四（T4-01 / T4-02 / T4-03 / T4-09 / T4-06 部分）：台账双轨与视图重构
# ==============================================================================


def test_t4_01_five_scale_simplified_traditional_units_to_cny() -> None:
    cfg = get_settings()
    engine = DeclarativeCleaningEngine.from_yaml(cfg.mappings_dir / cfg.report_rules_file)

    # 1. 招商银行：337,488（人民币百万元）-> 337488000000.0000 CNY
    res_cmb = engine.clean_record(
        {
            "entity_name": "招商银行股份有限公司",
            "fiscal_period": "2024年",
            "metric_name": "营业收入",
            "metric_value": "337,488",
            "metric_unit": "人民币百万元",
        }
    )
    assert res_cmb.safe_ledger_values["metric_value"] == "337488000000.0000"
    assert res_cmb.safe_ledger_values["metric_unit"] == "CNY"

    # 2. 中兴通讯 H 股：121,298.8（百萬元）-> 121298800000.0000 CNY
    res_zte_m = engine.clean_record(
        {
            "entity_name": "中興通訊股份有限公司（合併）",
            "fiscal_period": "2024年度",
            "metric_name": "營業收入",
            "metric_value": "121,298.8",
            "metric_unit": "百萬元",
        }
    )
    assert res_zte_m.safe_ledger_values["metric_value"] == "121298800000.0000"
    assert res_zte_m.safe_ledger_values["metric_unit"] == "CNY"
    assert res_zte_m.safe_ledger_values["entity_name"] == "中兴通讯股份有限公司（合并）"
    assert res_zte_m.safe_ledger_values["metric_name"] == "营业收入"

    # 3. 人民幣千元：24,031,499 -> 24031499000.0000 CNY
    res_zte_k = engine.clean_record(
        {
            "entity_name": "中興通訊股份有限公司（合併）",
            "fiscal_period": "2024年度",
            "metric_name": "歸屬於母公司普通股股東的淨利潤",
            "metric_value": "24,031,499",
            "metric_unit": "人民幣千元",
        }
    )
    assert res_zte_k.safe_ledger_values["metric_value"] == "24031499000.0000"
    assert res_zte_k.safe_ledger_values["metric_unit"] == "CNY"

    # 4. 数值自带简繁 5 级单位 & 表头繁体单位正则
    assert parse_metric_number("12.34億元") == "1234000000.0000"
    assert parse_metric_number("5.5百萬元") == "5500000.0000"
    assert parse_metric_number("56.78萬元") == "567800.0000"
    assert detect_monetary_unit_multiplier("人民幣百萬元") == (Decimal("1000000"), "CNY")
    assert detect_monetary_unit_multiplier("人民幣億元") == (Decimal("100000000"), "CNY")
    assert detect_table_context_monetary_unit("貨幣單位：人民幣千元") == (Decimal("1000"), "千元")
    assert detect_table_context_monetary_unit("單位：人民幣百萬元") == (
        Decimal("1000000"),
        "百万元",
    )


@pytest.mark.asyncio
async def test_t4_02_traditional_zte_dual_track_and_simplified_sql_hit(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """繁体中兴财报入库：canonical 写简体、*_raw 留原文、TIER2 零假篡改、简体 SQL 稳定命中。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="02-中興通訊H股2024年報.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="financial_report",
                file_size_bytes=2048,
                page_count=5,
                is_scanned=False,
                status="PARSED",
                storage_path=str(tmp_path / "zte.pdf"),
            )
        )
        await session.flush()
        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=0,
                section_title="主要會計數據及財務指標",
                chunk_type="table",
                context_prefix="[文件: 02-中興通訊H股2024年報.pdf | 章节: 主要會計數據 | 页码: P5]",
                content=(
                    "中興通訊股份有限公司（合併）\n"
                    "貨幣單位：人民幣百萬元\n"
                    "| 項目 | 2024年 |\n"
                    "| --- | --- |\n"
                    "| 營業收入 | 121,298.8 |"
                ),
                page_num=5,
                bbox=[],
            )
        )

    # 刻意模拟 LLM 输出“实体简繁混写 + 指标繁体”，验证 TIER2 简繁折叠 0 误报
    llm_out = LLMReportExtractionOutput(
        metrics=[
            LLMFinancialMetricRecord(
                fields=[
                    LLMExtractedField(
                        raw_key="entity_name",
                        raw_value="中兴通讯股份有限公司（合併）",
                        evidence_quote="中興通訊股份有限公司（合併）",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="fiscal_period",
                        raw_value="2024年12月31日",
                        evidence_quote="| 項目 | 2024年 |",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_name",
                        raw_value="營業收入",
                        evidence_quote="| 營業收入 | 121,298.8 |",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_value",
                        raw_value="121,298.8",
                        evidence_quote="| 營業收入 | 121,298.8 |",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_unit",
                        raw_value="百萬元",
                        evidence_quote="貨幣單位：人民幣百萬元",
                        source_chunk_index=0,
                    ),
                ]
            )
        ]
    )
    pipe = ExtractionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        llm_client=_ScriptedStructuredLLM(llm_out),
    )
    await pipe.process_document(doc_id)

    async with db_manager.session_factory() as session:
        row = (
            await session.execute(
                select(FinancialMetricsLedger).where(
                    FinancialMetricsLedger.source_doc_id == doc_id
                )
            )
        ).scalar_one()
        assert row.entity_name == "中兴通讯股份有限公司（合并）"
        assert row.entity_name_raw == "中兴通讯股份有限公司（合併）"
        assert row.metric_name == "营业收入"
        assert row.metric_name_raw == "營業收入"
        assert row.fiscal_period == "2024-FY"
        assert row.metric_value == Decimal("121298800000.0000")
        assert row.metric_unit == "CNY"
        assert row.review_status == "AUTO_APPROVED"

        reviews = (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
        ).scalars().all()
        assert reviews == []

    # 简体 SQL 稳定命中繁体原文档台账
    sql_tool = SafeSQLTool(session_factory=db_manager.session_factory, max_rows=50)
    res = await sql_tool.execute(
        "SELECT entity_name, metric_name, metric_value, reporting_scope "
        "FROM v_approved_financial_metrics "
        "WHERE entity_name LIKE '%中兴通讯%' AND metric_name = '营业收入'"
    )
    assert res.ok is True
    assert res.row_count == 1
    assert res.rows[0]["reporting_scope"] == "consolidated"
    assert Decimal(str(res.rows[0]["metric_value"])) == Decimal("121298800000.0000")


@pytest.mark.asyncio
async def test_t4_03_generic_entity_auto_backfill_and_tier1_intercept(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """泛称‘本集团’可从前 3 页自动回填法定全称；无法推断时进 TIER1_RULE 复核。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    # 1. 有法定全称前页 -> 自动回填为“招商银行股份有限公司”
    doc_cmb = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_cmb,
                file_name="01-招商银行2024年报.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_cmb).encode()).hexdigest(),
                doc_category="financial_report",
                file_size_bytes=2048,
                page_count=10,
                status="PARSED",
                storage_path=str(tmp_path / "cmb.pdf"),
            )
        )
        await session.flush()
        session.add_all(
            [
                DocumentChunk(
                    doc_id=doc_cmb,
                    chunk_index=0,
                    section_title="公司简介",
                    chunk_type="text",
                    context_prefix="[文件: 01-招商银行2024年报.pdf | 章节: 公司简介 | 页码: P2]",
                    content="公司中文名称：招商银行股份有限公司，2024年年度报告。",
                    page_num=2,
                    bbox=[],
                ),
                DocumentChunk(
                    doc_id=doc_cmb,
                    chunk_index=1,
                    section_title="主要财务数据",
                    chunk_type="table",
                    context_prefix=(
                        "[文件: 01-招商银行2024年报.pdf | 章节: 主要财务数据 | 页码: P8]"
                    ),
                    content=(
                        "本集团 单位：人民币百万元\n"
                        "| 项目 | 2024年 |\n"
                        "| --- | --- |\n"
                        "| 归属于本行股东的净利润 | 148,391 |"
                    ),
                    page_num=8,
                    bbox=[],
                ),
            ]
        )

    cmb_out = LLMReportExtractionOutput(
        metrics=[
            LLMFinancialMetricRecord(
                fields=[
                    LLMExtractedField(
                        raw_key="entity_name",
                        raw_value="本集团",
                        evidence_quote="本集团 单位：人民币百万元",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="fiscal_period",
                        raw_value="2024年",
                        evidence_quote="| 项目 | 2024年 |",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="metric_name",
                        raw_value="归属于本行股东的净利润",
                        evidence_quote="| 归属于本行股东的净利润 | 148,391 |",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="metric_value",
                        raw_value="148,391",
                        evidence_quote="| 归属于本行股东的净利润 | 148,391 |",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="metric_unit",
                        raw_value="人民币百万元",
                        evidence_quote="单位：人民币百万元",
                        source_chunk_index=1,
                    ),
                ]
            )
        ]
    )
    pipe_cmb = ExtractionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        llm_client=_ScriptedStructuredLLM(cmb_out),
    )
    await pipe_cmb.process_document(doc_cmb)

    async with db_manager.session_factory() as session:
        row = (
            await session.execute(
                select(FinancialMetricsLedger).where(
                    FinancialMetricsLedger.source_doc_id == doc_cmb
                )
            )
        ).scalar_one()
        assert row.entity_name == "招商银行股份有限公司"
        assert row.entity_name_raw == "本集团"
        assert row.metric_value == Decimal("148391000000.0000")
        assert row.review_status == "AUTO_APPROVED"

    # 2. 无法从文件名与前 3 页推断公司名 -> 路由至 TIER1_RULE 人工复核
    doc_anon = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_anon,
                file_name="anon_2024_report.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_anon).encode()).hexdigest(),
                doc_category="financial_report",
                file_size_bytes=1024,
                page_count=1,
                status="PARSED",
                storage_path=str(tmp_path / "anon.pdf"),
            )
        )
        await session.flush()
        session.add(
            DocumentChunk(
                doc_id=doc_anon,
                chunk_index=0,
                section_title="财务指标",
                chunk_type="table",
                context_prefix="[文件: anon_2024_report.pdf | 章节: 财务指标 | 页码: P1]",
                content="本集团 | 2024年 | 营业收入 | 100,000 | 元",
                page_num=1,
                bbox=[],
            )
        )

    anon_out = LLMReportExtractionOutput(
        metrics=[
            LLMFinancialMetricRecord(
                fields=[
                    LLMExtractedField(
                        raw_key="entity_name",
                        raw_value="本集团",
                        evidence_quote="本集团 | 2024年",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="fiscal_period",
                        raw_value="2024年",
                        evidence_quote="2024年",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_name",
                        raw_value="营业收入",
                        evidence_quote="营业收入",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_value",
                        raw_value="100,000",
                        evidence_quote="100,000",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_unit",
                        raw_value="元",
                        evidence_quote="元",
                        source_chunk_index=0,
                    ),
                ]
            )
        ]
    )
    pipe_anon = ExtractionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        llm_client=_ScriptedStructuredLLM(anon_out),
    )
    await pipe_anon.process_document(doc_anon)

    async with db_manager.session_factory() as session:
        reviews = (
            await session.execute(
                select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_anon)
            )
        ).scalars().all()
        assert len(reviews) == 1
        assert reviews[0].field_name == "entity_name"
        assert reviews[0].trigger_tier == "TIER1_RULE"


@pytest.mark.asyncio
async def test_t4_03_migration_008_twice_idempotent_and_reporting_scope_exclusion(
    pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """连续 2 次执行迁移严格幂等；招行与宁德时代核心主表指标均标 consolidated；只读角色权限正常。"""
    settings = get_settings()
    applied_1 = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    applied_2 = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    assert "008_canonical_financial_ledger_and_views.sql" in applied_1
    assert applied_1 == applied_2

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="scope_008_test.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="financial_report",
                file_size_bytes=2048,
                page_count=10,
                status="INDEXED",
                storage_path="/tmp/scope_008_test.pdf",
            )
        )
        await session.flush()
        session.add_all(
            [
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="招商银行",
                    fiscal_period="2024-FY",
                    metric_name="归属于本行股东的净利润",
                    metric_value=Decimal("148391000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="宁德时代",
                    fiscal_period="2024-FY",
                    metric_name="营业收入",
                    metric_value=Decimal("362013000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="宁德时代",
                    fiscal_period="2024-FY",
                    metric_name="总资产",
                    metric_value=Decimal("786658000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="宁德时代",
                    fiscal_period="2024-FY",
                    metric_name="经营活动产生的现金流量净额",
                    metric_value=Decimal("96990000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="招商银行（单体）",
                    fiscal_period="2024-FY",
                    metric_name="营业收入",
                    metric_value=Decimal("290000000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="中兴通讯-运营商网络",
                    fiscal_period="2024-FY",
                    metric_name="营业收入",
                    metric_value=Decimal("70327000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="宁德时代",
                    fiscal_period="2024-FY",
                    metric_name="自定义补充指标",
                    metric_value=Decimal("42.0000"),
                    metric_unit="COUNT",
                    review_status="AUTO_APPROVED",
                ),
            ]
        )

    tool = SafeSQLTool(
        session_factory=db_manager.session_factory,
        max_rows=50,
        readonly_role="doc_intel_sql_ro",
    )
    res = await tool.execute(
        "SELECT entity_name, metric_name, reporting_scope FROM v_approved_financial_metrics"
    )
    assert res.ok is True
    assert tool._role_available is True
    scopes = {(r["entity_name"], r["metric_name"]): r["reporting_scope"] for r in res.rows}
    assert scopes[("招商银行", "归属于本行股东的净利润")] == "consolidated"
    assert scopes[("宁德时代", "营业收入")] == "consolidated"
    assert scopes[("宁德时代", "总资产")] == "consolidated"
    assert scopes[("宁德时代", "经营活动产生的现金流量净额")] == "consolidated"
    assert scopes[("招商银行（单体）", "营业收入")] == "parent"
    assert scopes[("中兴通讯-运营商网络", "营业收入")] == "segment"
    assert scopes[("宁德时代", "自定义补充指标")] == "other"


def test_t4_09_balance_sheet_date_anchoring_and_t4_06_citation_bold_and_baiwan() -> None:
    # 1. T4-09 资产负债表日同义锚定（2024年12月31日 <-> 2024-FY / 2024年末）
    assert _is_raw_value_anchored(
        "2024年12月31日",
        "2024年末总资产",
        "| 项目 | 2024年末 | 2023年末 |",
        field_name="fiscal_period",
    )
    assert _is_raw_value_anchored(
        "2024年6月30日",
        "2024年半年度",
        "2024年半年度合并资产负债表",
        field_name="fiscal_period",
    )
    assert _is_raw_value_anchored(
        "2024-FY",
        "截至2024年12月31日",
        "资产负债表日：2024年12月31日",
        field_name="fiscal_period",
    )
    # 跨期仍严格拒绝
    assert not _is_raw_value_anchored(
        "2024年6月30日",
        "2024年12月31日",
        "资产负债表日：2024年12月31日",
        field_name="fiscal_period",
    )

    # 2. T4-06 部分：Markdown ** 加粗不破坏极性判断 + 百萬元↔亿元 & 貨幣單位：人民幣千元换算
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    doc_id = uuid.uuid4()
    ev_bold = RetrievedEvidence(
        cite_key="C1",
        chunk_id=uuid.uuid4(),
        doc_id=doc_id,
        file_name="cmb_2024.pdf",
        doc_category="financial_report",
        chunk_type="table",
        page_num=8,
        content="| 营业收入 | 337,488 | -0.48% |",
        bbox=[],
    )
    sum_bold = verifier.verify(
        answer_text="2024年招商银行营业收入为 337,488，同比下降 **0.48%** [C1]。",
        evidences=[ev_bold],
    )
    assert sum_bold.verified_count == 1
    assert sum_bold.dropped_count == 0

    ev_zte = RetrievedEvidence(
        cite_key="C1",
        chunk_id=uuid.uuid4(),
        doc_id=doc_id,
        file_name="zte_h_2024.pdf",
        doc_category="financial_report",
        chunk_type="table",
        page_num=5,
        content=(
            "貨幣單位：人民幣百萬元\n"
            "| 項目 | 2024年 |\n"
            "| --- | --- |\n"
            "| 營業收入 | 121,298.8 |"
        ),
        bbox=[],
    )
    sum_zte = verifier.verify(
        answer_text="中兴通讯 2024 年营业收入为 1212.99 亿元 [C1]。",
        evidences=[ev_zte],
    )
    assert sum_zte.verified_count == 1
    assert sum_zte.dropped_count == 0

    ev_qian = RetrievedEvidence(
        cite_key="C1",
        chunk_id=uuid.uuid4(),
        doc_id=doc_id,
        file_name="zte_h_2024.pdf",
        doc_category="financial_report",
        chunk_type="table",
        page_num=12,
        content="貨幣單位：人民幣千元\n| 歸屬於母公司普通股股東的淨利潤 | 24,031,499 |",
        bbox=[],
    )
    sum_qian = verifier.verify(
        answer_text="归属于母公司普通股股东的净利润为 240.31 亿元 [C1]。",
        evidences=[ev_qian],
    )
    assert sum_qian.verified_count == 1
    assert sum_qian.dropped_count == 0
    assert to_simplified_finance("貨幣單位：人民幣百萬元") == "货币单位：人民币百万元"


# ==============================================================================
# 模块三（T4-05 + T4-08）：colspan 去重、短句绑定与检索后受控上下文扩展
# ==============================================================================


def test_t4_05_colspan_header_dedupe_and_pre_table_short_attr_binding() -> None:
    # 1. 横向 colspan 重复表头去重（保留首次出现，数据行不受影响）
    raw_grid = [
        [
            "地区",
            "住宿费标准",
            "住宿费标准",
            "住宿费标准",
            "旺季浮动标准",
            "旺季浮动标准",
            "旺季浮动标准",
            "旺季浮动标准",
        ],
        ["省市", "部级", "司局级", "其他人员", "旺季月份", "部级", "司局级", "其他人员"],
        ["北京", "1100", "650", "500", "-", "1100", "650", "500"],
    ]
    deduped = _dedupe_horizontal_header_colspan(raw_grid)
    assert deduped[0] == ["地区", "住宿费标准", "", "", "旺季浮动标准", "", "", ""]
    assert deduped[1] == raw_grid[1]
    assert deduped[2] == raw_grid[2]

    # 2. 同页表前短句绑定（<=40字含冒号）合并同页 bbox；绝不跨页合并
    b_p22 = BBox(page=22, x0=0.1, y0=0.8, x1=0.5, y1=0.85)
    b_p23_attr = BBox(page=23, x0=0.1, y0=0.1, x1=0.4, y1=0.14)
    b_p23_tbl = BBox(page=23, x0=0.1, y0=0.16, x1=0.9, y1=0.45)
    doc = ParsedDocument(
        file_type="pdf",
        page_count=23,
        blocks=[
            ParsedBlock(
                block_type="text",
                content="合同定价说明：详见下页",
                page_num=22,
                bbox=[b_p22],
            ),
            ParsedBlock(
                block_type="text",
                content="合同定价方式：固定总价",
                page_num=23,
                bbox=[b_p23_attr],
            ),
            ParsedBlock(
                block_type="table",
                content="| 期次 | 支付金额 |\n| --- | --- |\n| 第一期 | 500,000.00 |",
                page_num=23,
                bbox=[b_p23_tbl],
            ),
        ],
    )
    chunks = chunk_document(doc, "xinhua_property.pdf")
    assert len(chunks) == 2
    assert chunks[0].page_num == 22
    assert chunks[1].chunk_type == "table"
    assert chunks[1].page_num == 23
    assert "合同定价方式：固定总价" in chunks[1].content
    assert "| 第一期 | 500,000.00 |" in chunks[1].content
    assert {b.page for b in chunks[1].bbox} == {23}
    assert len(chunks[1].bbox) == 2


@pytest.mark.asyncio
async def test_t4_05_split_wide_table_sibling_expansion_restores_first_chunk(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """拆分 3 块宽表仅命中中间块时，自动补齐第 1 块（含北京首行）且各块独立保有原 page_num。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        rag_min_rerank_score=0.55,
        rag_context_expansion_max_chars=2500,
    )
    emb = DeterministicEmbeddingStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="fuzhou_travel_policy.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="policy",
                file_size_bytes=2048,
                page_count=12,
                status="EXTRACTED",
                storage_path=str(tmp_path / "fuzhou.pdf"),
            )
        )
        await session.flush()
        session.add_all(
            [
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=0,
                    section_title="附件1 住宿费标准",
                    chunk_type="table",
                    context_prefix="[文件: fuzhou_travel_policy.pdf | 章节: 附件1 | 页码: P10]",
                    content=(
                        "| 省市 | 部级 | 司局级 | 其他人员 |\n"
                        "| --- | --- | --- | --- |\n"
                        "| 北京 | 1100 | 650 | 500 |"
                    ),
                    page_num=10,
                    bbox=[{"page": 10, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.8}],
                    table_group_id="tbl_1",
                ),
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=1,
                    section_title="附件1 住宿费标准",
                    chunk_type="table",
                    context_prefix="[文件: fuzhou_travel_policy.pdf | 章节: 附件1 | 页码: P11]",
                    content=(
                        "| 省市 | 部级 | 司局级 | 其他人员 |\n"
                        "| --- | --- | --- | --- |\n"
                        "| 上海 | 1100 | 600 | 500 |"
                    ),
                    page_num=11,
                    bbox=[{"page": 11, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.8}],
                    table_group_id="tbl_1",
                ),
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=2,
                    section_title="附件1 住宿费标准",
                    chunk_type="table",
                    context_prefix="[文件: fuzhou_travel_policy.pdf | 章节: 附件1 | 页码: P12]",
                    content=(
                        "| 省市 | 部级 | 司局级 | 其他人员 |\n"
                        "| --- | --- | --- | --- |\n"
                        "| 广东 | 900 | 550 | 450 |"
                    ),
                    page_num=12,
                    bbox=[{"page": 12, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.8}],
                    table_group_id="tbl_1",
                ),
            ]
        )
    await idx_mgr.index_document(doc_id)

    # Rerank 仅返回 1 块（中间块“上海”），验证扩展自动补拉第 1 块（北京 P10）与相邻块（广东 P12）
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=_TargetedReranker("上海", hit_score=0.91),
        settings=settings,
    )
    res = await retriever.retrieve("住宿费标准 上海 北京", top_k=1)
    assert res.layer1_refused is False
    assert len(res.evidences) == 3
    assert res.evidences[0].cite_key == "C1"
    assert res.evidences[0].page_num == 11
    assert res.evidences[1].cite_key == "C2"
    assert res.evidences[1].page_num == 10
    assert "北京 | 1100 | 650 | 500" in res.evidences[1].content
    assert res.evidences[1].expanded is True
    assert res.evidences[1].expansion_reason == "table_sibling"
    assert res.evidences[2].cite_key == "C3"
    assert res.evidences[2].page_num == 12
    assert len(res.retrieval_debug["expanded_chunks"]) == 2


@pytest.mark.asyncio
async def test_t4_08_cross_page_numbered_list_expansion_and_layer1_zero_expansion(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命中 P4 尾块 3.1 自动补拉 P5 首块 3.2（各保原页码 0 错页）；Layer 1 拒答 0 扩展。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        rag_min_rerank_score=0.55,
        rag_context_expansion_max_chars=2500,
    )
    emb = DeterministicEmbeddingStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="jilin_rfp.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="contract",
                file_size_bytes=2048,
                page_count=6,
                status="EXTRACTED",
                storage_path=str(tmp_path / "jilin.pdf"),
            )
        )
        await session.flush()
        session.add_all(
            [
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=0,
                    section_title="三、供应商资格要求",
                    chunk_type="text",
                    context_prefix="[文件: jilin_rfp.pdf | 章节: 三、供应商资格要求 | 页码: P4]",
                    content="供应商应当具备以下资格条件：\n3.1 具有独立承担民事责任的能力；",
                    page_num=4,
                    bbox=[{"page": 4, "x0": 0.1, "y0": 0.75, "x1": 0.9, "y1": 0.90}],
                ),
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=1,
                    section_title="三、供应商资格要求",
                    chunk_type="text",
                    context_prefix="[文件: jilin_rfp.pdf | 章节: 三、供应商资格要求 | 页码: P5]",
                    content="3.2 具有良好的商业信誉和健全的财务会计制度。",
                    page_num=5,
                    bbox=[{"page": 5, "x0": 0.1, "y0": 0.10, "x1": 0.9, "y1": 0.22}],
                ),
            ]
        )
    await idx_mgr.index_document(doc_id)

    # 1. 正向：Rerank 仅命中 P4 块（3.1），自动扩展 P5 块（3.2），各自独立 [C1](P4) 与 [C2](P5)
    retriever_hit = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=_TargetedReranker("3.1", hit_score=0.90),
        settings=settings,
    )
    res_hit = await retriever_hit.retrieve("供应商资格条件 3.1", top_k=1)
    assert res_hit.layer1_refused is False
    assert len(res_hit.evidences) == 2
    assert res_hit.evidences[0].cite_key == "C1"
    assert res_hit.evidences[0].page_num == 4
    assert "3.1" in res_hit.evidences[0].content
    assert "3.2" not in res_hit.evidences[0].content
    assert res_hit.evidences[1].cite_key == "C2"
    assert res_hit.evidences[1].page_num == 5
    assert "3.2" in res_hit.evidences[1].content
    assert res_hit.evidences[1].bbox == [{"page": 5, "x0": 0.1, "y0": 0.10, "x1": 0.9, "y1": 0.22}]
    assert res_hit.retrieval_debug["expanded_chunks"][0]["reason"] == "cross_page_list_continuation"

    # 2. 反向：Layer 1 拒答（top1 < 0.55）绝不触发扩展查询
    expansion_calls = 0

    async def _spy_fetch_by_index(*args, **kwargs):
        nonlocal expansion_calls
        expansion_calls += 1
        return None

    monkeypatch.setattr(idx_mgr, "fetch_chunk_by_index", _spy_fetch_by_index)
    retriever_refuse = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=KeywordRerankStub(fixed_score=0.20),
        settings=settings,
    )
    res_refuse = await retriever_refuse.retrieve("完全无关的问题", top_k=1)
    assert res_refuse.layer1_refused is True
    assert expansion_calls == 0
    assert res_refuse.retrieval_debug["expanded_chunks"] == []
