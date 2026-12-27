"""v1.5.1 真实公开素材压测缺陷回归测试（覆盖 Case 15 全部 5 项修复的正/反边界用例）。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.errors import UnsupportedMediaTypeError
from app.schemas.extraction import (
    AnchoredFieldExtraction,
    ChunkSourceRef,
    ExtractedRecordBundle,
)
from app.schemas.parsing import ParsedBlock, ParsedDocument, full_page_bbox
from app.services.cleaning.engine import DeclarativeCleaningEngine
from app.services.cleaning.gatekeeper import ThreeTierGatekeeper
from app.services.cleaning.registry import (
    detect_table_context_monetary_unit,
    infer_document_fiscal_period,
    normalize_fiscal_period,
    resolve_relative_fiscal_period,
)
from app.services.extraction.pipeline import _clean_financial_bundle_with_context
from app.services.ingestion.chunker import chunk_document
from app.services.ingestion.file_validator import validate_upload_bytes
from app.services.ingestion.ocr_router import GeminiOCRProvider
from app.services.ingestion.pdf_parser import _resolve_pdfplumber_table_grid

REPORT_RULES = Path(__file__).resolve().parents[1] / "configs" / "mappings" / "report_rules.yaml"


# ---------------------------------------------------------------------------
# 1. 财报表头单位继承 & 1,000x / 10,000x 跨表量级冲突拦截
# ---------------------------------------------------------------------------


def test_detect_table_context_monetary_unit_positive_and_negative() -> None:
    assert detect_table_context_monetary_unit("单位：万元") == (Decimal("10000"), "万元")
    assert detect_table_context_monetary_unit("币种：人民币 单位：千元") == (
        Decimal("1000"),
        "千元",
    )
    assert detect_table_context_monetary_unit("营业收入（亿元）") == (Decimal("100000000"), "亿元")
    # 负例：元/股不应误识别为“元”
    assert detect_table_context_monetary_unit("单位：元/股") is None
    # 负例：同块同时出现互相冲突的显式单位（元 vs 万元）必须保守返回 None
    assert detect_table_context_monetary_unit("单位：元\n补充说明（单位：万元）") is None
    assert detect_table_context_monetary_unit("") is None


def test_financial_bundle_inherits_prev_chunk_wan_unit_and_avoids_10000x_error() -> None:
    engine = DeclarativeCleaningEngine.from_yaml(REPORT_RULES)
    chunks_by_idx = {
        10: ChunkSourceRef(
            chunk_index=10,
            page_num=5,
            chunk_type="text",
            section_title="合并利润表",
            content="编制单位：宁德时代新能源科技股份有限公司 单位：万元",
            bbox=[full_page_bbox(5).model_dump()],
        ),
        11: ChunkSourceRef(
            chunk_index=11,
            page_num=5,
            chunk_type="table",
            section_title="合并利润表",
            content="| 项目 | 本报告期 |\n| --- | --- |\n| 营业收入 | 16,676,683.36 |",
            bbox=[full_page_bbox(5).model_dump()],
        ),
    }
    # 模拟 LLM 漏抽 metric_unit（或误输出默认“元”）且期间写了“本报告期”
    bundle = ExtractedRecordBundle(
        fields=[
            AnchoredFieldExtraction(
                raw_key="entity_name",
                raw_value="宁德时代新能源科技股份有限公司",
                evidence_quote="宁德时代新能源科技股份有限公司",
                source_chunk_index=10,
            ),
            AnchoredFieldExtraction(
                raw_key="fiscal_period",
                raw_value="本报告期",
                evidence_quote="本报告期",
                source_chunk_index=11,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_name",
                raw_value="营业收入",
                evidence_quote="| 营业收入 | 16,676,683.36 |",
                source_chunk_index=11,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_value",
                raw_value="16,676,683.36",
                evidence_quote="| 营业收入 | 16,676,683.36 |",
                source_chunk_index=11,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_unit",
                raw_value="元",
                evidence_quote="单位：万元",
                source_chunk_index=10,
            ),
        ]
    )

    doc_period = infer_document_fiscal_period("宁德时代2024半年报.pdf")
    assert doc_period == "2024-H1"

    cleaned = _clean_financial_bundle_with_context(
        bundle,
        engine=engine,
        chunks_by_idx=chunks_by_idx,
        doc_fiscal_period=doc_period,
    )
    assert cleaned.fields["fiscal_period"].cleaned_value == "2024-H1"
    assert cleaned.fields["metric_value"].status == "SUCCESS"
    assert cleaned.safe_ledger_values["metric_value"] == "166766833600.0000"
    assert any("context_unit:" in r for r in cleaned.fields["metric_value"].applied_rules)


def test_financial_bundle_does_not_double_scale_or_scale_non_monetary_metric() -> None:
    engine = DeclarativeCleaningEngine.from_yaml(REPORT_RULES)
    chunks_by_idx = {
        1: ChunkSourceRef(
            chunk_index=1,
            page_num=1,
            chunk_type="table",
            section_title="主要财务指标",
            content=(
                "单位：万元\n| 指标 | 2024年 |\n| --- | --- |\n"
                "| 基本每股收益 | 11.58 |\n| 营业收入 | 16,676,683.36万元 |"
            ),
            bbox=[full_page_bbox(1).model_dump()],
        ),
    }
    # 负例 1：非金额比率/每股指标绝不乘以 10,000
    eps_bundle = ExtractedRecordBundle(
        fields=[
            AnchoredFieldExtraction(
                raw_key="entity_name",
                raw_value="宁德时代",
                evidence_quote="主要财务指标",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="fiscal_period",
                raw_value="2024年度",
                evidence_quote="2024年",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_name",
                raw_value="基本每股收益",
                evidence_quote="| 基本每股收益 | 11.58 |",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_value",
                raw_value="11.58",
                evidence_quote="| 基本每股收益 | 11.58 |",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_unit",
                raw_value="元/股",
                evidence_quote="基本每股收益",
                source_chunk_index=1,
            ),
        ]
    )
    eps_res = _clean_financial_bundle_with_context(
        eps_bundle, engine=engine, chunks_by_idx=chunks_by_idx, doc_fiscal_period="2024-FY"
    )
    assert eps_res.safe_ledger_values["metric_value"] == "11.5800"

    # 负例 2：raw_value 已自带“万元”时绝不二次放大
    rev_bundle = ExtractedRecordBundle(
        fields=[
            AnchoredFieldExtraction(
                raw_key="entity_name",
                raw_value="宁德时代",
                evidence_quote="主要财务指标",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="fiscal_period",
                raw_value="2024年度",
                evidence_quote="2024年",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_name",
                raw_value="营业收入",
                evidence_quote="| 营业收入 | 16,676,683.36万元 |",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_value",
                raw_value="16,676,683.36万元",
                evidence_quote="| 营业收入 | 16,676,683.36万元 |",
                source_chunk_index=1,
            ),
            AnchoredFieldExtraction(
                raw_key="metric_unit",
                raw_value="万元",
                evidence_quote="单位：万元",
                source_chunk_index=1,
            ),
        ]
    )
    rev_res = _clean_financial_bundle_with_context(
        rev_bundle, engine=engine, chunks_by_idx=chunks_by_idx, doc_fiscal_period="2024-FY"
    )
    assert rev_res.safe_ledger_values["metric_value"] == "166766833600.0000"


def test_batch_scale_conflict_flags_10000x_mismatch_as_failed() -> None:
    engine = DeclarativeCleaningEngine.from_yaml(REPORT_RULES)
    r_wrong = engine.clean_record(
        {
            "entity_name": "宁德时代",
            "fiscal_period": "2024-H1",
            "metric_name": "营业收入",
            "metric_value": "16676683.36",
            "metric_unit": "CNY",
        }
    )
    r_right = engine.clean_record(
        {
            "entity_name": "宁德时代",
            "fiscal_period": "2024-H1",
            "metric_name": "营业收入（万元）",
            "metric_value": "16676683.36",
            "metric_unit": "万元",
        }
    )
    engine.evaluate_batch_cross_rules([r_wrong, r_right])
    assert r_wrong.fields["metric_value"].status == "FAILED"
    assert "量级冲突" in (r_wrong.fields["metric_value"].error_reason or "")
    assert r_right.fields["metric_value"].status == "SUCCESS"


# ---------------------------------------------------------------------------
# 2. 会计期间清洗：YYYY年末 & 相对报告期边界
# ---------------------------------------------------------------------------


def test_fiscal_period_supports_year_end_and_relative_periods() -> None:
    assert normalize_fiscal_period("2024年末") == "2024-FY"
    assert normalize_fiscal_period("2024年底") == "2024-FY"
    assert normalize_fiscal_period("2024年半年度末") == "2024-H1"
    assert infer_document_fiscal_period("宁德时代2024半年报.pdf") == "2024-H1"
    assert infer_document_fiscal_period("比亚迪2024年报全文.pdf") == "2024-FY"
    assert infer_document_fiscal_period("未标注年份的财报.pdf") is None

    assert resolve_relative_fiscal_period("本报告期", "2024-H1") == "2024-H1"
    assert resolve_relative_fiscal_period("本报告期末", "2024-FY") == "2024-FY"
    assert resolve_relative_fiscal_period("上年度末", "2024-H1") == "2023-FY"
    # 负例：无文档基准期时绝不乱猜
    assert resolve_relative_fiscal_period("本报告期", None) is None
    with pytest.raises(ValueError):
        normalize_fiscal_period("本报告期")


# ---------------------------------------------------------------------------
# 3. chunker.py ocr_block 合并切分，消除微切片与跨句 TIER2 误报
# ---------------------------------------------------------------------------


def test_chunker_groups_ocr_block_sentences_and_preserves_multi_sentence_grounding() -> None:
    page_text = (
        "第五条 合同金额及支付方式\n"
        "（一）合同金额：本合同总价款（含税）为人民币（大写）捌拾陆万元整（¥860,000）。\n"
        "（二）支付方式：合同签订后且甲方收到乙方发票（原件）之日起10个工作日内，"
        "向乙方支付合同总价款70%的合同款，金额为人民币（大写）陆拾万贰仟元整（¥602,000）。\n"
        "本合同经过甲方验收合格后，乙方将发票（原件）及甲方出具的验收报告提交给甲方后10个工作日内，"
        "甲方向乙方支付合同总价30%的合同款，金额为人民币（大写）贰拾伍万捌仟元整（¥258,000）。"
    )
    parsed = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[
            ParsedBlock(
                block_type="ocr_block",
                content=page_text,
                page_num=3,
                bbox=[full_page_bbox(3)],
                ocr_confidence=Decimal("0.920"),
            )
        ],
    )
    settings = Settings(_env_file=None, chunk_target_min_chars=400, chunk_target_max_chars=650)
    drafts = chunk_document(parsed, "scanned_contract.pdf", settings=settings)

    # 300 字左右的整页 OCR 文本应合并为 1 个完整 ocr_block 切片，而非拆成 5+ 个微切片
    assert len(drafts) == 1
    assert drafts[0].chunk_type == "ocr_block"
    assert drafts[0].ocr_confidence == Decimal("0.920")

    # 跨两句的 payment_terms 在同一切片内可通过 TIER2 原文锚定，不再误报
    contract_rules = (
        Path(__file__).resolve().parents[1] / "configs" / "mappings" / "contract_rules.yaml"
    )
    engine = DeclarativeCleaningEngine.from_yaml(contract_rules)
    gatekeeper = ThreeTierGatekeeper(engine)
    payment_quote = (
        "合同签订后且甲方收到乙方发票（原件）之日起10个工作日内，"
        "向乙方支付合同总价款70%的合同款，金额为人民币（大写）陆拾万贰仟元整（¥602,000）。"
        "本合同经过甲方验收合格后，乙方将发票（原件）及甲方出具的验收报告提交给甲方后10个工作日内，"
        "甲方向乙方支付合同总价30%的合同款，金额为人民币（大写）贰拾伍万捌仟元整（¥258,000）。"
    )
    chunk_ref = ChunkSourceRef(
        chunk_index=0,
        page_num=3,
        chunk_type="ocr_block",
        section_title="",
        content=drafts[0].content,
        bbox=[b.model_dump() for b in drafts[0].bbox],
        ocr_confidence=Decimal("0.920"),
    )
    anchored = [
        AnchoredFieldExtraction(
            raw_key="payment_terms",
            raw_value=payment_quote,
            evidence_quote=payment_quote,
            source_chunk_index=0,
            source_chunk_content=drafts[0].content,
            ocr_confidence=Decimal("0.920"),
        )
    ]
    cleaned = engine.clean_record({"payment_terms": payment_quote})
    gate = gatekeeper.evaluate_record(
        cleaning_result=cleaned, anchored_fields=anchored, all_chunks=[chunk_ref]
    )
    assert not gate.field_evaluations["payment_terms"].needs_review


# ---------------------------------------------------------------------------
# 4. GeminiOCRProvider 连接池复用与 ConnectError 重试恢复
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gemini_ocr_provider_reuses_pooled_client_and_recovers_connect_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("simulated transient proxy reset", request=request)
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": f"page_ok_{calls}"}]}}]},
        )

    provider = GeminiOCRProvider(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        base_url="https://example.invalid",
        max_retries=2,
        transport=httpx.MockTransport(handler),
    )
    try:
        res1 = await provider.recognize_page(b"png-bytes-1", page_num=1)
        client_after_1 = provider._client
        res2 = await provider.recognize_page(b"png-bytes-2", page_num=2)
        client_after_2 = provider._client

        assert res1[0].text == "page_ok_2"
        assert res2[0].text == "page_ok_3"
        assert client_after_1 is not None
        assert client_after_1 is client_after_2  # 确认复用同一个连接池客户端
    finally:
        await provider.aclose()
    assert provider._client is None


# ---------------------------------------------------------------------------
# 5. 宽表数据行 colspan 横向去重（保留多级父表头与纵向 rowspan）& .doc 提示
# ---------------------------------------------------------------------------


def test_table_grid_dedups_data_row_colspan_but_preserves_header_and_rowspan() -> None:
    # 构造 3 行 4 列伪 pdfplumber Table：
    # - 第 0 行多级父表头：col 0-1 横向合并 "本期发生额" -> 保留双列回填以维持多级表头语义
    # - 第 1 行数据行：col 0-1 横向合并 "对外担保合计（A1）"，仅首列保留文案
    # - 第 2 行纵向 rowspan：col 0 沿用第 1 行合并大格（假设单独纵向格 col 3）
    box_hdr_span = (0.0, 0.0, 200.0, 20.0)
    box_hdr_c2 = (200.0, 0.0, 300.0, 20.0)
    box_hdr_c3 = (300.0, 0.0, 400.0, 20.0)

    box_r1_colspan = (0.0, 20.0, 200.0, 40.0)
    box_r1_val_span = (200.0, 20.0, 300.0, 40.0)
    box_r1_rowspan = (300.0, 20.0, 400.0, 60.0)  # 纵向跨第 1、2 行

    box_r2_c0 = (0.0, 40.0, 100.0, 60.0)
    box_r2_c1 = (100.0, 40.0, 200.0, 60.0)
    box_r2_c2 = (200.0, 40.0, 300.0, 60.0)

    fake_table = SimpleNamespace(
        extract=lambda: [
            ["本期发生额", None, "金额", "备注"],
            ["报告期内审批的对外担保额度合计（A1）", None, "385,000", "合并口径"],
            ["子项", "明细", "100,000", None],
        ],
        rows=[
            SimpleNamespace(cells=[box_hdr_span, None, box_hdr_c2, box_hdr_c3]),
            SimpleNamespace(cells=[box_r1_colspan, None, box_r1_val_span, box_r1_rowspan]),
            SimpleNamespace(cells=[box_r2_c0, box_r2_c1, box_r2_c2, None]),
        ],
    )
    resolved = _resolve_pdfplumber_table_grid(fake_table)
    # Row 0 父表头横向合并保留
    assert resolved[0] == ["本期发生额", "本期发生额", "金额", "备注"]
    # Row 1 数据行含长文本/数字的横向 colspan 去重，不再抄进第 2 列
    assert resolved[1] == ["报告期内审批的对外担保额度合计（A1）", "", "385,000", "合并口径"]
    # Row 2 纵向 rowspan（col 3）保留回填
    assert resolved[2] == ["子项", "明细", "100,000", "合并口径"]


def test_legacy_doc_rejected_with_actionable_conversion_hint() -> None:
    with pytest.raises(UnsupportedMediaTypeError) as exc_info:
        validate_upload_bytes(
            "团队境内旅游合同2026版.doc",
            b"\xd0\xcf\x11\xe0fake-ole",
            max_size_bytes=1024,
        )
    msg = str(exc_info.value)
    assert ".doc" in msg
    assert ".docx" in msg and ".pdf" in msg
