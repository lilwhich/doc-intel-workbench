from __future__ import annotations

import hashlib
import uuid
from decimal import Decimal
from pathlib import Path

import pymupdf as fitz
import pytest
from sqlalchemy import select, text

from app.config import Settings, get_settings
from app.db.migrate import apply_migrations
from app.db.models import Document, DocumentChunk, FinancialMetricsLedger
from app.db.session import DatabaseManager
from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.schemas.parsing import BBox, ParsedBlock, ParsedDocument
from app.services.agent.sql_tool import SafeSQLTool
from app.services.cleaning.engine import (
    DeclarativeCleaningEngine,
    RawFieldInput,
    load_mapping_ruleset,
)
from app.services.cleaning.gatekeeper import (
    ThreeTierGatekeeper,
    _is_entity_document_anchored,
    _is_fiscal_period_anchored,
)
from app.services.ingestion.chunker import chunk_document
from app.services.ingestion.pdf_parser import parse_pdf, sanitize_control_chars
from app.services.ingestion.pipeline import IngestionPipeline
from app.services.retrieval.citation_verifier import CitationVerifier
from app.services.retrieval.hybrid_retriever import RetrievedEvidence
from app.services.retrieval.pii_masker import (
    StreamingPIIMasker,
    mask_citations_summary,
    mask_pii,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ==============================================================================
# T7-01 (P0): \x00 与非法控制字符清洗（保留 \t、\n、\r）及 PG16 入库零报错
# ==============================================================================


def test_t7_01_sanitize_control_chars_strips_nul_and_keeps_whitespace() -> None:
    dirty = "招标\x00项目\x01编号\x07：\tGXTC-001\r\n预算\x0b金额\x0c：206.4844\x1f万元\n"
    cleaned = sanitize_control_chars(dirty)
    assert "\x00" not in cleaned
    assert "\x01" not in cleaned
    assert "\x07" not in cleaned
    assert "\x0b" not in cleaned
    assert "\x0c" not in cleaned
    assert "\x1f" not in cleaned
    assert cleaned == "招标项目编号：\tGXTC-001\r\n预算金额：206.4844万元\n"


def test_t7_01_chunk_document_sanitizes_nul_bytes_in_parsed_blocks() -> None:
    parsed = ParsedDocument(
        file_type="pdf",
        page_count=1,
        is_scanned=False,
        blocks=[
            ParsedBlock(
                block_type="text",
                content="第六章\x00拟签订的合同文本\x08\n付款方式：按\x00进度结算。",
                page_num=1,
                bbox=[BBox(page=1, x0=0.1, y0=0.1, x1=0.9, y1=0.2)],
                section_hint="合同\x00条款",
            )
        ],
    )
    chunks = chunk_document(parsed, "test_nul.pdf")
    assert len(chunks) >= 1
    for ch in chunks:
        assert "\x00" not in ch.content
        assert "\x08" not in ch.content
        assert "\x00" not in ch.section_title
        assert "\x00" not in ch.context_prefix


@pytest.mark.asyncio
async def test_t7_01_pdf_with_nul_bytes_parses_chunks_and_persists_to_pg(
    db_manager: DatabaseManager,
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "nul_tender.pdf"
    doc = fitz.open()
    page = doc.new_page()
    # 写入含 NUL 及控制字符的真实 PDF 页面，验证解析->切分->PG16 入库全链路 0 报错
    page.insert_text(
        (72, 72),
        "Project Budget: 206.4844\x00 CNY\x07\nClause 1:\tDelivery 12 months",
    )
    doc.save(str(pdf_path))
    doc.close()

    parsed = await parse_pdf(pdf_path, settings=Settings(_env_file=None))
    assert parsed.page_count == 1
    assert all("\x00" not in b.content for b in parsed.blocks)

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="nul_tender.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="contract",
                file_size_bytes=pdf_path.stat().st_size,
                status="PENDING",
                storage_path=str(pdf_path),
            )
        )

    cfg = Settings(_env_file=None, upload_dir=tmp_path)
    pipeline = IngestionPipeline(session_factory=db_manager.session_factory, settings=cfg)
    await pipeline.process_document(doc_id)

    async with db_manager.session_factory() as session:
        stored_doc = (
            await session.execute(select(Document).where(Document.id == doc_id))
        ).scalar_one()
        chunks = (
            await session.execute(
                select(DocumentChunk).where(DocumentChunk.doc_id == doc_id)
            )
        ).scalars().all()

    assert stored_doc.status == "PARSED"
    assert stored_doc.error_message is None
    assert stored_doc.page_count == 1
    assert len(chunks) >= 1
    assert all("\x00" not in c.content for c in chunks)


# ==============================================================================
# T7-02 / T7-03 (P1): 传真号、带分机号座机、引用片段脱敏及反向零误杀
# ==============================================================================


def test_t7_02_t7_03_pii_masker_masks_fax_and_landline_with_extension() -> None:
    sample = (
        "董事会秘书传真：0851-22386193，乙方传真为021-51085128，Fax: 010-66778899；\n"
        "采购代理机构办公电话：0551-65860136-8643，固话：(021)51081499-102；\n"
        "座机号 0558-2595956，无连字符联系电话 02151081499。"
    )
    res = mask_pii(sample, enabled=True)

    for raw_num in (
        "22386193",
        "51085128",
        "66778899",
        "65860136",
        "51081499",
        "2595956",
    ):
        assert raw_num not in res.text

    assert "0851-****6193" in res.text
    assert "021-****5128" in res.text
    assert "010-****8899" in res.text
    assert "0551-****0136-8643" in res.text
    assert "(021)****1499-102" in res.text
    assert "0558-****5956" in res.text
    assert "021****1499" in res.text
    assert res.counts_by_type.get("phone") == 7

    # 流式拆包跨分机号与传真锚词同样零明文泄漏
    sm = StreamingPIIMasker(enabled=True)
    pieces = ["代理机构联系电话：", "0551-6586", "0136-", "8643；乙方传真：", "021-5108", "5128。"]
    streamed = "".join(sm.feed(p) for p in pieces) + sm.finish()
    assert "65860136" not in streamed
    assert "51085128" not in streamed
    assert "0551-****0136-8643" in streamed
    assert "021-****5128" in streamed

    # 表格展平后相邻并列的多个座机/传真号（如年报双栏董秘/证代）不得互相吞并区号
    table_pair = "电话 0851-22386002 0851-22386002 传真 0851-22386193 0851-22386193"
    pair_res = mask_pii(table_pair, enabled=True)
    assert "22386002" not in pair_res.text
    assert "22386193" not in pair_res.text
    assert pair_res.text == "电话 0851-****6002 0851-****6002 传真 0851-****6193 0851-****6193"
    assert pair_res.counts_by_type.get("phone") == 4


def test_t7_02_t7_03_citations_masked_after_verifier_and_zero_false_positives() -> None:
    raw_quote = (
        "合同统一编号：11N42501234567895202，预算编号：0125-00002200，"
        "合同总价 2,776,500.00 元，2025年营业收入 170,899,152,276.34 元；"
        "乙方传真：021-51085128，代理机构联系方式：0551-65860136-8643。"
    )
    ev = RetrievedEvidence(
        cite_key="C1",
        chunk_id=uuid.uuid4(),
        doc_id=uuid.uuid4(),
        file_name="luwan.pdf",
        doc_category="contract",
        chunk_type="text",
        page_num=1,
        section_title="合同各方",
        context_prefix="[文件: luwan.pdf | 章节: 合同各方 | 页码: P1]",
        content=raw_quote,
        bbox=[BBox(page=1, x0=0.1, y0=0.1, x1=0.9, y1=0.2).to_dict()],
    )
    verifier = CitationVerifier(min_fuzzy_score=0.55)
    summary = verifier.verify(
        answer_text="乙方传真为021-51085128，代理机构联系方式为0551-65860136-8643 [C1]。",
        evidences=[ev],
    )
    assert summary.verified_count == 1

    # CitationVerifier 核验之后再执行输出脱敏
    masked_summary = mask_citations_summary(summary, enabled=True)
    assert len(masked_summary.citations) == 1
    q_masked = masked_summary.citations[0].quote
    assert "51085128" not in q_masked
    assert "65860136" not in q_masked
    assert "021-****5128" in q_masked
    assert "0551-****0136-8643" in q_masked
    # 反向零误杀：合同编号、预算编号、大额金额、年份均原样保留
    assert "11N42501234567895202" in q_masked
    assert "0125-00002200" in q_masked
    assert "2,776,500.00 元" in q_masked
    assert "170,899,152,276.34 元" in q_masked
    assert "2025年" in q_masked

    # 独立反向零误杀检查
    safe_only = (
        "合同编号：HT-2025-000123456789，预算编号：0125-00002200，"
        "2024年总资产 604,351,853,000.00 元，签约日期 2025-01-01。"
    )
    safe_res = mask_pii(safe_only, enabled=True)
    assert safe_res.text == safe_only
    assert safe_res.redacted_count == 0


# ==============================================================================
# T7-05: 010 迁移排除法 reporting_scope（幂等 + 港股 IFRS 自动 consolidated + RO 权限）
# ==============================================================================


@pytest.mark.asyncio
async def test_t7_05_migration_010_exclusion_reporting_scope_idempotent_and_ro_role(
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    settings = get_settings()
    applied_1 = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    applied_2 = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    assert "010_refine_reporting_scope_exclusion.sql" in applied_1
    assert applied_1 == applied_2

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="tencent_3q2025_hkex.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="financial_report",
                file_size_bytes=2048,
                page_count=9,
                status="INDEXED",
                storage_path="/tmp/tencent_3q2025_hkex.pdf",
            )
        )
        await session.flush()
        session.add_all(
            [
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司",
                    fiscal_period="2025-Q3",
                    metric_name="总收入",
                    metric_value=Decimal("192869000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司",
                    fiscal_period="2025-Q3",
                    metric_name="毛利",
                    metric_value=Decimal("108798000000.0000"),
                    metric_unit="CNY",
                    review_status="MANUALLY_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司",
                    fiscal_period="2025-Q3",
                    metric_name="期内盈利",
                    metric_value=Decimal("64943000000.0000"),
                    metric_unit="CNY",
                    review_status="MANUALLY_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司",
                    fiscal_period="2025-Q3",
                    metric_name="权益总额",
                    metric_value=Decimal("1260515000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司",
                    fiscal_period="2025-Q3",
                    metric_name="回购代價",
                    metric_value=Decimal("21100000000.0000"),
                    metric_unit="HKD",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司（母公司）",
                    fiscal_period="2025-Q3",
                    metric_name="总收入",
                    metric_value=Decimal("10000000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司",
                    fiscal_period="2025-Q3",
                    metric_name="增值服务分部-总收入",
                    metric_value=Decimal("95860000000.0000"),
                    metric_unit="CNY",
                    review_status="AUTO_APPROVED",
                ),
                FinancialMetricsLedger(
                    source_doc_id=doc_id,
                    entity_name="腾讯控股有限公司",
                    fiscal_period="2025-Q3",
                    metric_name="微信月活跃账户数",
                    metric_value=Decimal("1414.0000"),
                    metric_unit="百万",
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
        "SELECT entity_name, metric_name, reporting_scope "
        "FROM v_approved_financial_metrics ORDER BY metric_name, entity_name"
    )
    assert res.ok is True
    assert tool._role_available is True
    scopes = {(r["entity_name"], r["metric_name"]): r["reporting_scope"] for r in res.rows}
    assert scopes[("腾讯控股有限公司", "总收入")] == "consolidated"
    assert scopes[("腾讯控股有限公司", "毛利")] == "consolidated"
    assert scopes[("腾讯控股有限公司", "期内盈利")] == "consolidated"
    assert scopes[("腾讯控股有限公司", "权益总额")] == "consolidated"
    assert scopes[("腾讯控股有限公司", "回购代價")] == "consolidated"
    assert scopes[("腾讯控股有限公司（母公司）", "总收入")] == "parent"
    assert scopes[("腾讯控股有限公司", "增值服务分部-总收入")] == "segment"
    assert scopes[("腾讯控股有限公司", "微信月活跃账户数")] == "other"

    # 验证 doc_intel_sql_ro 仍严禁写视图或访问内部表
    async with db_manager.session_factory() as session:
        priv = await session.execute(
            text(
                "SELECT has_table_privilege('doc_intel_sql_ro', "
                "'public.v_approved_financial_metrics', 'SELECT'), "
                "has_table_privilege('doc_intel_sql_ro', "
                "'public.v_approved_financial_metrics', 'UPDATE')"
            )
        )
        can_select, can_update = priv.one()
        assert can_select is True
        assert can_update is False


# ==============================================================================
# T7-06: gatekeeper 中文数字季度折叠 + 文档级 entity_name 锚定（严守数值/期间防篡改底线）
# ==============================================================================


def test_t7_06_chinese_numeral_quarter_folding_and_tamper_blocking() -> None:
    tencent_header = "騰訊公佈二零二五年第三季業績，收入堅實增長。"
    assert _is_fiscal_period_anchored("2025年第三季度", tencent_header, doc_fiscal_period="2025-Q3")
    assert _is_fiscal_period_anchored(
        "二零二五年第三季", "2025年第三季度业绩", doc_fiscal_period="2025-Q3"
    )
    assert _is_fiscal_period_anchored(
        "2024年", "贵州茅台二〇二四年年度报告摘要", doc_fiscal_period="2024-FY"
    )

    # 篡改年份或季度仍必须 100% 拦截
    assert not _is_fiscal_period_anchored(
        "2024年第三季度", tencent_header, doc_fiscal_period="2025-Q3"
    )
    assert not _is_fiscal_period_anchored(
        "2025年第二季度", tencent_header, doc_fiscal_period="2025-Q3"
    )


def test_t7_06_document_level_entity_anchoring_and_numeric_tamper_guardrail() -> None:
    ruleset = load_mapping_ruleset(PROJECT_ROOT / "configs" / "mappings" / "report_rules.yaml")
    engine = DeclarativeCleaningEngine(ruleset)
    gatekeeper = ThreeTierGatekeeper(engine)

    # 模拟茅台：P1 仅保留简称，P4 财务表因页眉剥离不含公司全称
    p1_chunk = ChunkSourceRef(
        chunk_index=0,
        chunk_type="text",
        page_num=1,
        content="公司代码：600519 公司简称：贵州茅台",
    )
    p4_table = ChunkSourceRef(
        chunk_index=8,
        chunk_type="table",
        page_num=4,
        content=(
            "单位：元  币种：人民币\n"
            "|  | 2024年 | 2023年 |\n"
            "| --- | --- | --- |\n"
            "| 营业收入 | 170,899,152,276.34 | 147,693,604,994.14 |"
        ),
    )
    all_chunks = [p1_chunk, p4_table]

    assert _is_entity_document_anchored(
        "贵州茅台酒股份有限公司",
        all_chunks=all_chunks,
        doc_file_name="02-贵州茅台2024年年度报告摘要.pdf",
    )
    # 繁体实体经简繁折叠同样命中
    t_p1 = ChunkSourceRef(
        chunk_index=0,
        chunk_type="text",
        page_num=1,
        content="騰訊控股有限公司公佈二零二五年第三季業績",
    )
    assert _is_entity_document_anchored("腾讯控股有限公司", all_chunks=[t_p1])
    # 臆造主体严禁放行
    assert not _is_entity_document_anchored(
        "火星科技股份有限公司",
        all_chunks=all_chunks,
        doc_file_name="02-贵州茅台2024年年度报告摘要.pdf",
    )

    # 1) 正向：entity_name 走文档级锚定通过，0 TIER2 假告警
    ok_fields = [
        (
            "entity_name",
            "贵州茅台酒股份有限公司",
            "单位：元 币种：人民币 | 营业收入 | 170,899,152,276.34",
        ),
        ("fiscal_period", "2024年", "| 2024年 | 2023年 |"),
        ("metric_name", "营业收入", "营业收入"),
        ("metric_value", "170,899,152,276.34", "| 营业收入 | 170,899,152,276.34 |"),
        ("metric_unit", "元", "单位：元"),
    ]
    clean_ok = engine.clean_record([RawFieldInput(raw_key=k, raw_value=v) for k, v, _ in ok_fields])
    anchored_ok = [
        AnchoredFieldExtraction(
            raw_key=k,
            raw_value=v,
            evidence_quote=q,
            source_chunk_index=8,
            source_chunk_valid=True,
            source_chunk_content=p4_table.content,
        )
        for k, v, q in ok_fields
    ]
    res_ok = gatekeeper.evaluate_record(
        cleaning_result=clean_ok,
        anchored_fields=anchored_ok,
        all_chunks=all_chunks,
        doc_fiscal_period="2024-FY",
        doc_file_name="02-贵州茅台2024年年度报告摘要.pdf",
    )
    assert res_ok.needs_review is False

    # 2) 负面底线：数值被篡改一位（170,899,152,276.34 -> 170,899,152,276.99）仍 100% 拦截
    tampered_fields = [
        (k, "170,899,152,276.99" if k == "metric_value" else v, q)
        for k, v, q in ok_fields
    ]
    clean_bad = engine.clean_record(
        [RawFieldInput(raw_key=k, raw_value=v) for k, v, _ in tampered_fields]
    )
    anchored_bad = [
        AnchoredFieldExtraction(
            raw_key=k,
            raw_value=v,
            evidence_quote=q,
            source_chunk_index=8,
            source_chunk_valid=True,
            source_chunk_content=p4_table.content,
        )
        for k, v, q in tampered_fields
    ]
    res_bad = gatekeeper.evaluate_record(
        cleaning_result=clean_bad,
        anchored_fields=anchored_bad,
        all_chunks=all_chunks,
        doc_fiscal_period="2024-FY",
        doc_file_name="02-贵州茅台2024年年度报告摘要.pdf",
    )
    assert res_bad.needs_review is True
    assert any(
        c.field_name == "metric_value" and c.trigger_tier == "TIER2_GROUNDING"
        for c in res_bad.review_candidates
    )
