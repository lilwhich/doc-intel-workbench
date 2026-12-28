from __future__ import annotations

import io
import uuid
from decimal import Decimal
from pathlib import Path

import pymupdf as fitz
import pytest
from PIL import Image, ImageDraw
from sqlalchemy import select

from app.config import Settings, get_settings
from app.db.migrate import apply_migrations
from app.db.models import Document, DocumentChunk, FinancialMetricsLedger
from app.db.session import DatabaseManager
from app.schemas.extraction import (
    AnchoredFieldExtraction,
    ChunkSourceRef,
    ExtractedRecordBundle,
)
from app.schemas.parsing import BBox, ParsedBlock, ParsedDocument
from app.services.agent.sql_tool import SafeSQLTool
from app.services.cleaning.engine import DeclarativeCleaningEngine, load_mapping_ruleset
from app.services.cleaning.registry import (
    parse_metric_number,
    resolve_relative_fiscal_period,
)
from app.services.extraction.pipeline import _clean_financial_bundle_with_context
from app.services.ingestion.chunker import chunk_document, detect_heading_level
from app.services.ingestion.ocr_router import OCRBlockResult, StubOCRProvider
from app.services.ingestion.pdf_parser import parse_pdf
from app.services.retrieval.citation_verifier import CitationVerifier
from app.services.retrieval.clients import EmbeddingResult
from app.services.retrieval.hybrid_retriever import RetrievedEvidence
from app.services.retrieval.index_manager import IndexManager


class _StubEmbedder:
    async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
        return EmbeddingResult(
            vectors=[[0.2, 0.4, 0.6, 0.8] for _ in texts],
            latency_ms=1,
        )


def _build_invisible_ocr_scan_pdf(path: Path) -> Path:
    """构造带整页扫描底图（覆盖率 > 80%）+ 隐藏文字层（3 Tr）的 PDF。"""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    img = Image.new("RGB", (600, 850), color=(250, 250, 250))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 580, 830], outline=(180, 0, 0), width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    page.insert_image(fitz.Rect(10, 10, 585, 832), stream=buf.getvalue())
    # render_mode=3 写入标准 PDF 隐藏 OCR 文本层（3 Tr）
    page.insert_text(
        (50, 100),
        "Garbled embedded OCR text with more than thirty characters: ,*vw 382.600.00",
        fontsize=12,
        render_mode=3,
    )
    doc.save(str(path))
    doc.close()
    return path


def _build_gb_policy_page_number_pdf(path: Path) -> Path:
    """构造 3 页公文格式 PDF，底部 y0 ≈ 0.88 处含 '— N —' 页码。"""
    doc = fitz.open()
    for pno in range(1, 4):
        page = doc.new_page(width=595, height=842)
        page.insert_text(
            (60, 120),
            f"Body paragraph content on page {pno} for policy.",
            fontsize=12,
        )
        # 842 * 0.885 ≈ 745
        page.insert_text((275, 745), f"— {pno} —", fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


# ---------------- T3-04: 带隐藏文字层的全页扫描 PDF 路由至多模态 OCR ----------------


@pytest.mark.asyncio
async def test_t3_04_invisible_text_layer_full_page_scan_routes_to_ocr(tmp_path: Path) -> None:
    pdf_path = _build_invisible_ocr_scan_pdf(tmp_path / "invisible_scan.pdf")
    ocr = StubOCRProvider(
        responder=lambda _img, p: [
            OCRBlockResult(
                text=f"Clean Gemini OCR page {p}: Total 382,600.00 CNY",
                bbox=[BBox(page=p, x0=0.0, y0=0.0, x1=1.0, y1=1.0)],
                confidence=None,
            )
        ]
    )
    parsed = await parse_pdf(pdf_path, ocr_provider=ocr, settings=Settings(_env_file=None))
    assert parsed.is_scanned is True
    assert ocr.called_pages == [1]
    assert len(parsed.blocks) == 1
    assert parsed.blocks[0].block_type == "ocr_block"
    assert "382,600.00" in parsed.blocks[0].content


# ---------------- T3-05 & T3-06: 同行长条款、公文页码与摘要页码 ----------------


def test_t3_06_inline_policy_article_stays_in_content_while_short_heading_kept() -> None:
    long_article = ParsedBlock(
        block_type="text",
        content="第一条  为进一步加强和改进我校差旅费管理，依据《省直",
        page_num=2,
    )
    long_article_no_punct = ParsedBlock(
        block_type="text",
        content="第三条  城市间交通费是指出差人员因公到常驻地以外地",
        page_num=2,
    )
    short_heading = ParsedBlock(
        block_type="text",
        content="第二十九条 买受人信息保护",
        page_num=35,
    )
    assert detect_heading_level(long_article) is None
    assert detect_heading_level(long_article_no_punct) is None
    assert detect_heading_level(short_heading) == 3

    doc = ParsedDocument(
        file_type="pdf",
        page_count=2,
        blocks=[
            ParsedBlock(block_type="text", content="第一章 总则", page_num=2),
            long_article,
            ParsedBlock(
                block_type="text",
                content="党政机关差旅费管理办法》制定本办法。",
                page_num=2,
            ),
        ],
    )
    chunks = chunk_document(doc, "policy.pdf")
    assert len(chunks) == 1
    assert chunks[0].section_title == "第一章 总则"
    assert "第一条" in chunks[0].content
    assert "制定本办法" in chunks[0].content


@pytest.mark.asyncio
async def test_t3_06_gb_policy_bottom_page_numbers_stripped(tmp_path: Path) -> None:
    pdf_path = _build_gb_policy_page_number_pdf(tmp_path / "gb_policy.pdf")
    parsed = await parse_pdf(pdf_path, settings=Settings(_env_file=None))
    joined = "\n".join(b.content for b in parsed.blocks)
    assert "— 1 —" not in joined
    assert "— 2 —" not in joined
    assert "— 3 —" not in joined
    assert "Body paragraph content on page 2" in joined


@pytest.mark.asyncio
async def test_t3_05_structured_summary_uses_source_page_instead_of_hardcoded_p1(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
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
                file_name="annual_report.pdf",
                file_type="pdf",
                file_hash="d" * 64,
                doc_category="financial_report",
                file_size_bytes=4096,
                page_count=20,
                is_scanned=False,
                status="EXTRACTED",
                storage_path=str(tmp_path / "annual_report.pdf"),
            )
        )
        await session.flush()
        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=17,
                section_title="主要财务指标",
                chunk_type="table",
                context_prefix="[文件: annual_report.pdf | 章节: 主要财务指标 | 页码: P9]",
                content="| 营业收入（千元） | 407,149,600 |",
                page_num=9,
                bbox=[{"page": 9, "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.5}],
            )
        )
        session.add(
            FinancialMetricsLedger(
                source_doc_id=doc_id,
                entity_name="美的集团股份有限公司",
                fiscal_period="2024-FY",
                metric_name="营业收入",
                metric_value=Decimal("407149600000.0000"),
                metric_unit="CNY",
                review_status="AUTO_APPROVED",
                field_evidence={
                    "metric_value": {
                        "source_chunk_index": 17,
                        "evidence_bbox": [{"page": 9, "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.5}],
                    }
                },
            )
        )

    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=_StubEmbedder(),
    )
    res = await idx_mgr.index_document(doc_id)
    assert res.has_structured_summary is True

    async with db_manager.session_factory() as session:
        summary_chunk = (
            await session.execute(
                select(DocumentChunk).where(
                    DocumentChunk.doc_id == doc_id,
                    DocumentChunk.chunk_type == "structured_summary",
                )
            )
        ).scalar_one()
        assert summary_chunk.page_num == 9
        assert "P9" in summary_chunk.context_prefix


# ---------------- T3-07: v_approved_financial_metrics reporting_scope 归类修复 ----------------


@pytest.mark.asyncio
async def test_t3_07_reporting_scope_classifies_listed_company_primary_metrics_as_consolidated(
    pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = get_settings()
    applied = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    assert "007_refine_reporting_scope_view.sql" in applied

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="listed_report.pdf",
                file_type="pdf",
                file_hash="e" * 64,
                doc_category="financial_report",
                file_size_bytes=2048,
                page_count=10,
                is_scanned=False,
                status="INDEXED",
                storage_path="/tmp/listed_report.pdf",
            )
        )
        await session.flush()
        session.add_all(
            [
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="美的集团股份有限公司",
                    fiscal_period="2024-FY",
                    metric_name="营业收入",
                    metric_value=Decimal("407149600000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="珠海格力电器股份有限公司",
                    fiscal_period="2024-FY",
                    metric_name="总资产",
                    metric_value=Decimal("368031704522.8600"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="顺丰控股股份有限公司",
                    fiscal_period="2024-FY",
                    metric_name="经营活动产生的现金流量净额",
                    metric_value=Decimal("32186373000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="珠海格力电器股份有限公司",
                    fiscal_period="2024-FY",
                    metric_name="制造业-营业收入",
                    metric_value=Decimal("169715353002.4700"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
            ]
        )

    tool = SafeSQLTool(session_factory=db_manager.session_factory, max_rows=50)
    res = await tool.execute(
        "SELECT entity_name, metric_name, reporting_scope FROM v_approved_financial_metrics"
    )
    assert res.ok is True
    scopes = {(r["entity_name"], r["metric_name"]): r["reporting_scope"] for r in res.rows}
    assert scopes[("美的集团股份有限公司", "营业收入")] == "consolidated"
    assert scopes[("珠海格力电器股份有限公司", "总资产")] == "consolidated"
    assert scopes[("顺丰控股股份有限公司", "经营活动产生的现金流量净额")] == "consolidated"
    assert scopes[("珠海格力电器股份有限公司", "制造业-营业收入")] == "segment"


# ---------------- T3-08: CitationVerifier 千元跨块单位继承与长导语剥离 ----------------


def test_t3_08_citation_verifier_supports_qian_yuan_cross_chunk_and_leadin_strip() -> None:
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    doc_id = uuid.uuid4()
    ev_header = RetrievedEvidence(
        cite_key="C2",
        chunk_id=uuid.uuid4(),
        doc_id=doc_id,
        file_name="顺丰控股2024年报摘要.pdf",
        doc_category="financial_report",
        chunk_type="text",
        page_num=5,
        section_title="分季度主要会计数据",
        context_prefix="[文件: 顺丰控股2024年报摘要.pdf | 章节: 分季度主要会计数据 | 页码: P5]",
        content="（2）分季度主要会计数据\n单位：千元",
        bbox=[],
    )
    ev_table = RetrievedEvidence(
        cite_key="C1",
        chunk_id=uuid.uuid4(),
        doc_id=doc_id,
        file_name="顺丰控股2024年报摘要.pdf",
        doc_category="financial_report",
        chunk_type="table",
        page_num=5,
        section_title="分季度主要会计数据",
        context_prefix="[文件: 顺丰控股2024年报摘要.pdf | 章节: 分季度主要会计数据 | 页码: P5]",
        content=(
            "| 项目 | 第一季度 | 第二季度 |\n"
            "| --- | --- | --- |\n"
            "| 营业收入 | 65,341,051 | 69,068,669 |"
        ),
        bbox=[],
    )
    answer = (
        "根据分季度主要会计数据（单位为千元）[C2]：\n"
        "- 第一季度营业收入为 65,341,051千元（即 65,341,051,000 元）[C1]。\n"
        "- 第二季度营业收入为 69,068,669 千元 [C1]。"
    )
    summary = verifier.verify(answer_text=answer, evidences=[ev_table, ev_header])
    assert summary.verified_count == 2
    assert summary.dropped_count == 0

    # 防篡改护栏依然生效：编造的千元数字必须拦截
    bad_answer = "第一季度营业收入为 99,999,999千元 [C1]。"
    bad_summary = verifier.verify(answer_text=bad_answer, evidences=[ev_table, ev_header])
    assert bad_summary.verified_count == 0
    assert bad_summary.dropped_count == 1

    # 长导语前缀剥离后，精准条款陈述不应被误杀
    ev_clause = RetrievedEvidence(
        cite_key="C1",
        chunk_id=uuid.uuid4(),
        doc_id=uuid.uuid4(),
        file_name="山东省新建商品房买卖合同预售2025版.pdf",
        doc_category="contract",
        chunk_type="text",
        page_num=6,
        section_title="说明",
        context_prefix="",
        content=(
            "4.本合同文本【 】中选择内容、空格部位填写内容及其他需要删除或添加的内容，"
            "双方当事人应当协商确定。【 】中选择内容，以划√方式选定；对于实际情况未发生"
            "或双方当事人不作约定时，应当在空格部位打×，以示删除。"
        ),
        bbox=[],
    )
    clause_answer = (
        "根据《山东省新建商品房买卖合同（预售）示范文本》的规定，"
        "【】中的选择内容应当以划√方式选定 [C1]。"
    )
    clause_summary = verifier.verify(answer_text=clause_answer, evidences=[ev_clause])
    assert clause_summary.verified_count == 1
    assert clause_summary.uncited_answer is False


# ---------------- T3-09: 百分比指标解析与无年份季度上下文归一化 ----------------


def test_t3_09_percent_metric_and_yearless_quarter_cleaning() -> None:
    assert parse_metric_number("11.16%") == "11.1600"
    assert parse_metric_number("-3.46%") == "-3.4600"
    assert parse_metric_number("(2.50%)") == "-2.5000"

    assert resolve_relative_fiscal_period("第一季度", "2024-FY") == "2024-Q1"
    assert resolve_relative_fiscal_period("第二季度", "2024-FY") == "2024-Q2"
    assert resolve_relative_fiscal_period("第三季度", "2024-FY") == "2024-Q3"
    assert resolve_relative_fiscal_period("第四季度", "2024-FY") == "2024-Q4"
    assert resolve_relative_fiscal_period("Q3", "2024-FY") == "2024-Q3"

    settings = Settings(_env_file=None)
    engine = DeclarativeCleaningEngine(
        load_mapping_ruleset(settings.mappings_dir / settings.report_rules_file)
    )
    chunks_by_idx = {
        9: ChunkSourceRef(
            chunk_index=9,
            chunk_type="table",
            section_title="主要财务指标",
            content=(
                "单位：千元\n"
                "| 加权平均净资产收益率 | 11.16% |\n"
                "| 第一季度营业收入 | 65,341,051 |"
            ),
            page_num=5,
            bbox=[],
        )
    }

    # 1. ROE 11.16% 不被千元表头放大，正确落 % 单位且清洗成功
    roe_bundle = ExtractedRecordBundle(
        fields=[
            AnchoredFieldExtraction(
                raw_key="entity_name",
                raw_value="顺丰控股股份有限公司",
                source_chunk_index=9,
            ),
            AnchoredFieldExtraction(
                raw_key="fiscal_period",
                raw_value="2024年",
                source_chunk_index=9,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_name",
                raw_value="加权平均净资产收益率",
                source_chunk_index=9,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_value",
                raw_value="11.16%",
                source_chunk_index=9,
            ),
        ]
    )
    roe_res = _clean_financial_bundle_with_context(
        roe_bundle,
        engine=engine,
        chunks_by_idx=chunks_by_idx,
        doc_fiscal_period="2024-FY",
    )
    assert roe_res.fields["metric_value"].status == "SUCCESS"
    assert roe_res.fields["metric_value"].cleaned_value == "11.1600"
    assert roe_res.fields["metric_unit"].cleaned_value == "%"

    # 2. 分季度“第一季度”结合文档报告期 2024-FY 正确归为 2024-Q1，且金额正确 ×1000
    q1_bundle = ExtractedRecordBundle(
        fields=[
            AnchoredFieldExtraction(
                raw_key="entity_name",
                raw_value="顺丰控股股份有限公司",
                source_chunk_index=9,
            ),
            AnchoredFieldExtraction(
                raw_key="fiscal_period",
                raw_value="第一季度",
                source_chunk_index=9,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_name",
                raw_value="营业收入",
                source_chunk_index=9,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_value",
                raw_value="65,341,051",
                source_chunk_index=9,
            ),
        ]
    )
    q1_res = _clean_financial_bundle_with_context(
        q1_bundle,
        engine=engine,
        chunks_by_idx=chunks_by_idx,
        doc_fiscal_period="2024-FY",
    )
    assert q1_res.fields["fiscal_period"].status == "SUCCESS"
    assert q1_res.fields["fiscal_period"].cleaned_value == "2024-Q1"
    assert q1_res.fields["metric_value"].cleaned_value == "65341051000.0000"
