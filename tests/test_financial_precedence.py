from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pymupdf as fitz
import pytest
from sqlalchemy import select

from app.config import Settings, get_settings
from app.db.models import CleaningLineageLog, FinancialMetricsLedger
from app.db.session import DatabaseManager
from app.main import create_app
from app.schemas.extraction import (
    AnchoredFieldExtraction,
    ChunkSourceRef,
    ExtractedRecordBundle,
)
from app.services.cleaning.engine import DeclarativeCleaningEngine, RawFieldInput
from app.services.cleaning.precedence import resolve_financial_metric_precedence
from app.services.extraction.extractor import select_chunks_for_extraction
from app.services.extraction.llm_client import GeminiLLMClient
from app.services.ingestion.ocr_router import StubOCRProvider


@pytest.fixture()
def report_engine() -> DeclarativeCleaningEngine:
    cfg = get_settings()
    return DeclarativeCleaningEngine.from_yaml(cfg.mappings_dir / cfg.report_rules_file)


def _make_bundle(
    *,
    entity: str,
    period: str,
    metric: str,
    value: str,
    unit: str,
    quote: str,
    chunk: ChunkSourceRef | None,
    chunk_index: int,
) -> ExtractedRecordBundle:
    def _field(key: str, val: str, q: str) -> AnchoredFieldExtraction:
        return AnchoredFieldExtraction(
            raw_key=key,
            raw_value=val,
            evidence_quote=q,
            source_chunk_index=chunk_index,
            source_chunk_valid=chunk is not None,
            source_chunk_type=chunk.chunk_type if chunk is not None else None,
            source_section_title=chunk.section_title if chunk is not None else "",
            source_chunk_content=chunk.content if chunk is not None else None,
        )

    return ExtractedRecordBundle(
        fields=[
            _field("entity_name", entity, entity),
            _field("fiscal_period", period, period),
            _field("metric_name", metric, metric),
            _field("metric_value", value, quote),
            _field("metric_unit", unit, unit),
        ]
    )


def _clean_bundles(
    engine: DeclarativeCleaningEngine, bundles: list[ExtractedRecordBundle]
) -> list[Any]:
    return [
        engine.clean_record(
            [RawFieldInput(raw_key=f.raw_key, raw_value=f.raw_value) for f in b.fields]
        )
        for b in bundles
    ]


# ---------------- 正向裁决用例 ----------------


@pytest.mark.parametrize("prose_first", [True, False])
def test_formal_consolidated_table_yuan_beats_prose_wan_yuan_regardless_of_order(
    report_engine: DeclarativeCleaningEngine, prose_first: bool
) -> None:
    prose_chunk = ChunkSourceRef(
        chunk_index=2,
        chunk_type="text",
        section_title="四、关键审计事项 / 1、事项描述",
        content="2024年度南方黑芝麻集团股份有限公司（合并）实现营业收入246,451.10万元。",
        page_num=2,
    )
    table_chunk = ChunkSourceRef(
        chunk_index=28,
        chunk_type="table",
        section_title="二、财务报表 / 3、合并利润表",
        content=(
            "单位：元\n| 项目 | 2024年度 |\n| --- | --- |\n"
            "| 一、营业总收入 | 2,464,511,024.69 |\n"
            "| 其中：营业收入 | 2,464,511,024.69 |"
        ),
        page_num=8,
    )
    prose_bundle = _make_bundle(
        entity="南方黑芝麻集团股份有限公司（合并）",
        period="2024年度",
        metric="营业收入",
        value="246,451.10",
        unit="万元",
        quote="实现营业收入246,451.10万元",
        chunk=prose_chunk,
        chunk_index=2,
    )
    table_bundle = _make_bundle(
        entity="南方黑芝麻集团股份有限公司（合并）",
        period="2024年度",
        metric="营业收入",
        value="2,464,511,024.69",
        unit="元",
        quote="| 其中：营业收入 | 2,464,511,024.69 |",
        chunk=table_chunk,
        chunk_index=28,
    )

    bundles = [prose_bundle, table_bundle] if prose_first else [table_bundle, prose_bundle]
    cleaning_results = _clean_bundles(report_engine, bundles)
    selected, superseded = resolve_financial_metric_precedence(
        bundles=bundles,
        cleaning_results=cleaning_results,
        engine=report_engine,
        chunks=[prose_chunk, table_chunk],
    )

    assert len(selected) == 1
    assert len(superseded) == 1
    winner_bundle, winner_clean = selected[0]
    assert winner_bundle is table_bundle
    assert winner_clean.safe_ledger_values["metric_value"] == "2464511024.6900"
    assert any(
        r.startswith("precedence:formal_statement_table:yuan_base>[narrative_text:ten_thousand_yuan]")
        for r in winner_clean.fields["metric_value"].applied_rules
    )


def test_formal_statement_table_yuan_beats_summary_table_wan_yuan(
    report_engine: DeclarativeCleaningEngine,
) -> None:
    summary_table = ChunkSourceRef(
        chunk_index=5,
        chunk_type="table",
        section_title="二、主要会计数据和财务指标",
        content="单位：万元\n| 指标 | 2024年 |\n| --- | --- |\n| 营业收入 | 246,451.10 |",
        page_num=5,
    )
    formal_table = ChunkSourceRef(
        chunk_index=28,
        chunk_type="table",
        section_title="二、财务报表 / 3、合并利润表",
        content="| 营业收入 | 2,464,511,024.69 |",
        page_num=8,
    )
    bundles = [
        _make_bundle(
            entity="南方黑芝麻集团股份有限公司（合并）",
            period="2024-FY",
            metric="营业收入",
            value="246,451.10",
            unit="万元",
            quote="| 营业收入 | 246,451.10 |",
            chunk=summary_table,
            chunk_index=5,
        ),
        _make_bundle(
            entity="南方黑芝麻集团股份有限公司（合并）",
            period="2024-FY",
            metric="营业收入",
            value="2,464,511,024.69",
            unit="元",
            quote="| 营业收入 | 2,464,511,024.69 |",
            chunk=formal_table,
            chunk_index=28,
        ),
    ]
    selected, superseded = resolve_financial_metric_precedence(
        bundles=bundles,
        cleaning_results=_clean_bundles(report_engine, bundles),
        engine=report_engine,
        chunks=[summary_table, formal_table],
    )
    assert len(selected) == 1
    assert len(superseded) == 1
    assert selected[0][1].safe_ledger_values["metric_value"] == "2464511024.6900"


def test_distinct_entities_consolidated_vs_parent_are_both_preserved(
    report_engine: DeclarativeCleaningEngine,
) -> None:
    c_cons = ChunkSourceRef(
        chunk_index=28,
        chunk_type="table",
        section_title="二、财务报表 / 3、合并利润表",
        content="| 营业收入 | 2,464,511,024.69 |",
        page_num=8,
    )
    c_parent = ChunkSourceRef(
        chunk_index=34,
        chunk_type="table",
        section_title="二、财务报表 / 4、母公司利润表",
        content="| 营业收入 | 512,345,678.90 |",
        page_num=10,
    )
    bundles = [
        _make_bundle(
            entity="南方黑芝麻集团股份有限公司（合并）",
            period="2024-FY",
            metric="营业收入",
            value="2,464,511,024.69",
            unit="元",
            quote="| 营业收入 | 2,464,511,024.69 |",
            chunk=c_cons,
            chunk_index=28,
        ),
        _make_bundle(
            entity="南方黑芝麻集团股份有限公司（母公司）",
            period="2024-FY",
            metric="营业收入",
            value="512,345,678.90",
            unit="元",
            quote="| 营业收入 | 512,345,678.90 |",
            chunk=c_parent,
            chunk_index=34,
        ),
    ]
    selected, superseded = resolve_financial_metric_precedence(
        bundles=bundles,
        cleaning_results=_clean_bundles(report_engine, bundles),
        engine=report_engine,
        chunks=[c_cons, c_parent],
    )
    assert len(selected) == 2
    assert superseded == []


# ---------------- 负面与反幻觉边界用例 ----------------


def test_ungrounded_hallucinated_table_value_cannot_override_grounded_prose_value(
    report_engine: DeclarativeCleaningEngine,
) -> None:
    prose_chunk = ChunkSourceRef(
        chunk_index=2,
        chunk_type="text",
        section_title="四、关键审计事项",
        content="公司2024年度实现营业收入246,451.10万元。",
        page_num=2,
    )
    table_chunk = ChunkSourceRef(
        chunk_index=28,
        chunk_type="table",
        section_title="二、财务报表 / 3、合并利润表",
        content="| 营业收入 | 1,999,000,000.00 |",
        page_num=8,
    )
    grounded_prose = _make_bundle(
        entity="南方黑芝麻集团股份有限公司（合并）",
        period="2024-FY",
        metric="营业收入",
        value="246,451.10",
        unit="万元",
        quote="实现营业收入246,451.10万元",
        chunk=prose_chunk,
        chunk_index=2,
    )
    # 声称来自合并利润表且精确到分，但数字在原文切片中并不存在（篡改幻觉）
    fabricated_table = _make_bundle(
        entity="南方黑芝麻集团股份有限公司（合并）",
        period="2024-FY",
        metric="营业收入",
        value="2,464,511,024.69",
        unit="元",
        quote="| 营业收入 | 1,999,000,000.00 |",
        chunk=table_chunk,
        chunk_index=28,
    )

    selected, superseded = resolve_financial_metric_precedence(
        bundles=[fabricated_table, grounded_prose],
        cleaning_results=_clean_bundles(report_engine, [fabricated_table, grounded_prose]),
        engine=report_engine,
        chunks=[prose_chunk, table_chunk],
    )
    assert len(selected) == 1
    assert len(superseded) == 1
    assert selected[0][0] is grounded_prose
    assert selected[0][1].safe_ledger_values["metric_value"] == "2464511000.0000"


def test_out_of_bounds_chunk_cannot_override_valid_grounded_summary(
    report_engine: DeclarativeCleaningEngine,
) -> None:
    prose_chunk = ChunkSourceRef(
        chunk_index=2,
        chunk_type="text",
        section_title="摘要",
        content="营业收入246,451.10万元。",
        page_num=2,
    )
    grounded_prose = _make_bundle(
        entity="测试集团",
        period="2024-FY",
        metric="营业收入",
        value="246,451.10",
        unit="万元",
        quote="营业收入246,451.10万元",
        chunk=prose_chunk,
        chunk_index=2,
    )
    oob_exact = _make_bundle(
        entity="测试集团",
        period="2024-FY",
        metric="营业收入",
        value="2,464,511,024.69",
        unit="元",
        quote="| 营业收入 | 2,464,511,024.69 |",
        chunk=None,
        chunk_index=9999,
    )
    selected, _ = resolve_financial_metric_precedence(
        bundles=[oob_exact, grounded_prose],
        cleaning_results=_clean_bundles(report_engine, [oob_exact, grounded_prose]),
        engine=report_engine,
        chunks=[prose_chunk],
    )
    assert len(selected) == 1
    assert selected[0][0] is grounded_prose


def test_select_chunks_prioritizes_formal_statement_and_segment_tables() -> None:
    filler = [
        ChunkSourceRef(
            chunk_index=i,
            chunk_type="table",
            section_title=f"杂项附注表 {i}",
            content=("| 合计 | 100 |\n" * 60),
            page_num=i + 1,
        )
        for i in range(1, 30)
    ]
    segment_header = ChunkSourceRef(
        chunk_index=80,
        chunk_type="text",
        section_title="十八、其他重要事项 / 6、分部信息",
        content="单位：元",
        page_num=127,
    )
    segment_table = ChunkSourceRef(
        chunk_index=81,
        chunk_type="table",
        section_title="十八、其他重要事项 / 6、分部信息",
        content="| 营业收入 | 1,793,140,500.79 | 699,379,566.36 | 2,464,511,024.69 |",
        page_num=127,
    )
    selected = select_chunks_for_extraction(
        [*filler, segment_header, segment_table],
        doc_category="financial_report",
        max_input_chars=3000,
    )
    selected_indices = {c.chunk_index for c in selected}
    assert 80 in selected_indices
    assert 81 in selected_indices


# ---------------- 端到端 ExtractionPipeline PG16 落库裁决测试 ----------------


def _build_pdf_with_prose_and_table(output_path: Path) -> Path:
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text(
        (50, 70),
        "Key Audit Matter Summary: 2024 consolidated revenue 246,451.10 wan yuan.",
        fontsize=11,
        fontname="helv",
    )
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text(
        (50, 60), "Consolidated Income Statement (Unit: CNY)", fontsize=12, fontname="helv"
    )
    # 绘制带物理网格线的正式报表表格，让 pdfplumber 识别为 table 切片
    x0, x1, x2 = 50, 300, 500
    ys = [85, 115, 145]
    for y in ys:
        p2.draw_line((x0, y), (x2, y))
    for x in (x0, x1, x2):
        p2.draw_line((x, ys[0]), (x, ys[-1]))
    p2.insert_text((60, 105), "Item", fontsize=11, fontname="helv")
    p2.insert_text((310, 105), "2024-FY", fontsize=11, fontname="helv")
    p2.insert_text((60, 135), "Operating Revenue", fontsize=11, fontname="helv")
    p2.insert_text((310, 135), "2,464,511,024.69", fontsize=11, fontname="helv")
    doc.save(str(output_path))
    doc.close()
    return output_path


@pytest.mark.asyncio
async def test_pipeline_persists_exact_table_yuan_when_prose_wan_yuan_comes_first(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    pdf_path = _build_pdf_with_prose_and_table(tmp_path / "annual_conflict.pdf")
    pdf_bytes = pdf_path.read_bytes()

    # 故意先返回正文摘要 246,451.10 万元，再返回正式表格 2,464,511,024.69 元
    llm_payload = {
        "metrics": [
            {
                "fields": [
                    {
                        "raw_key": "entity_name",
                        "raw_value": "BlackSesame Consolidated",
                        "evidence_quote": "2024 consolidated revenue 246,451.10 wan yuan.",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "fiscal_period",
                        "raw_value": "2024-FY",
                        "evidence_quote": "2024 consolidated revenue",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_name",
                        "raw_value": "Operating Revenue",
                        "evidence_quote": "2024 consolidated revenue",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_value",
                        "raw_value": "246,451.10",
                        "evidence_quote": "2024 consolidated revenue 246,451.10 wan yuan.",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_unit",
                        "raw_value": "万元",
                        "evidence_quote": "wan yuan",
                        "source_chunk_index": 0,
                    },
                ]
            },
            {
                "fields": [
                    {
                        "raw_key": "entity_name",
                        "raw_value": "BlackSesame Consolidated",
                        "evidence_quote": "Consolidated Income Statement",
                        "source_chunk_index": 1,
                    },
                    {
                        "raw_key": "fiscal_period",
                        "raw_value": "2024-FY",
                        "evidence_quote": "2024-FY",
                        "source_chunk_index": 1,
                    },
                    {
                        "raw_key": "metric_name",
                        "raw_value": "Operating Revenue",
                        "evidence_quote": "Operating Revenue",
                        "source_chunk_index": 1,
                    },
                    {
                        "raw_key": "metric_value",
                        "raw_value": "2,464,511,024.69",
                        "evidence_quote": "| Operating Revenue | 2,464,511,024.69 |",
                        "source_chunk_index": 1,
                    },
                    {
                        "raw_key": "metric_unit",
                        "raw_value": "元",
                        "evidence_quote": "Unit: CNY",
                        "source_chunk_index": 1,
                    },
                ]
            },
        ]
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(llm_payload, ensure_ascii=False)}]}}
                ]
            },
        )

    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        gemini_api_key="test-key",
        llm_max_retries=1,
        llm_retry_base_delay_seconds=0.0,
    )
    llm_client = GeminiLLMClient.from_settings(settings, transport=httpx.MockTransport(handler))
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("annual_conflict.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "financial_report"},
        )
        assert up.status_code == 202
        doc_id = uuid.UUID(up.json()["doc_id"])

    async with db_manager.session_factory() as session:
        rows = (
            await session.execute(
                select(FinancialMetricsLedger).where(
                    FinancialMetricsLedger.source_doc_id == doc_id
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].metric_value == Decimal("2464511024.6900")

        lineages = (
            await session.execute(
                select(CleaningLineageLog).where(
                    CleaningLineageLog.doc_id == doc_id,
                    CleaningLineageLog.field_name == "metric_value",
                )
            )
        ).scalars().all()
        assert any(
            any(r.startswith("precedence:") for r in (li.applied_rules or []))
            for li in lineages
        )
