from __future__ import annotations

import asyncio
import io
import logging
from decimal import Decimal
from pathlib import Path

import pymupdf as fitz
import pytest
from PIL import Image

from app.config import Settings
from app.errors import OCRProviderError
from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.services.cleaning.engine import (
    DeclarativeCleaningEngine,
    RawFieldInput,
    load_mapping_ruleset,
)
from app.services.cleaning.gatekeeper import ThreeTierGatekeeper, _contains_numeric_token
from app.services.cleaning.registry import reject_blank_template_label
from app.services.ingestion.ocr_router import OCRBlockResult, create_ocr_provider
from app.services.ingestion.pdf_parser import parse_pdf
from app.services.retrieval.citation_verifier import (
    is_layer2_unanswerable,
    strip_unanswerable_prefix,
)
from app.services.retrieval.rag_service import _UnanswerableStreamFilter


def _make_scanned_pdf(path: Path, num_pages: int) -> Path:
    img = Image.new("RGB", (600, 800), color=(245, 245, 245))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    doc = fitz.open()
    for _ in range(num_pages):
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, stream=png_bytes)
    doc.save(str(path))
    doc.close()
    return path


def test_t3_10_stub_ocr_logs_warning_when_gemini_key_present(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)

    settings_warn = Settings(
        _env_file=None,
        ocr_provider="stub",
        gemini_api_key="AIza-test-key",
    )
    create_ocr_provider(settings_warn)
    assert any("StubOCRProvider" in rec.message for rec in caplog.records)

    caplog.clear()
    settings_no_key = Settings(
        _env_file=None,
        ocr_provider="stub",
        gemini_api_key="",
    )
    create_ocr_provider(settings_no_key)
    assert not any("StubOCRProvider" in rec.message for rec in caplog.records)

    caplog.clear()
    settings_gemini = Settings(
        _env_file=None,
        ocr_provider="gemini",
        gemini_api_key="AIza-test-key",
    )
    create_ocr_provider(settings_gemini)
    assert not any("StubOCRProvider" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_t3_10_bounded_concurrent_ocr_preserves_page_order(tmp_path: Path) -> None:
    pdf_path = _make_scanned_pdf(tmp_path / "scan_6p.pdf", num_pages=6)
    in_flight = 0
    max_in_flight = 0

    class SlowConcurrentOCR:
        async def recognize_page(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                # 偶数页稍慢，验证乱序完成时最终输出仍严格按页码顺序排列
                await asyncio.sleep(0.08 if page_num % 2 == 0 else 0.03)
                return [OCRBlockResult(text=f"第{page_num}页OCR正文内容")]
            finally:
                in_flight -= 1

    cfg = Settings(_env_file=None, ocr_max_concurrency=3)
    parsed = await parse_pdf(pdf_path, ocr_provider=SlowConcurrentOCR(), settings=cfg)

    assert parsed.is_scanned is True
    assert parsed.page_count == 6
    assert 2 <= max_in_flight <= 3
    assert [b.page_num for b in parsed.blocks] == [1, 2, 3, 4, 5, 6]
    assert [b.content for b in parsed.blocks] == [f"第{i}页OCR正文内容" for i in range(1, 7)]


@pytest.mark.asyncio
async def test_t3_10_concurrent_ocr_propagates_error(tmp_path: Path) -> None:
    pdf_path = _make_scanned_pdf(tmp_path / "scan_err.pdf", num_pages=4)

    class FailingOCR:
        async def recognize_page(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]:
            await asyncio.sleep(0.02)
            if page_num == 2:
                raise OCRProviderError("模拟第2页OCR超时")
            return [OCRBlockResult(text=f"第{page_num}页")]

    cfg = Settings(_env_file=None, ocr_max_concurrency=3)
    with pytest.raises(OCRProviderError, match="模拟第2页OCR超时"):
        await parse_pdf(pdf_path, ocr_provider=FailingOCR(), settings=cfg)


def test_t3_10_reject_blank_template_party_labels() -> None:
    for bad in (
        "消费者（以下简称甲方）：",
        "家庭服务机构（以下简称乙方）:",
        "出卖人：",
        "甲方（买受人）",
        "消费者（以下简称甲方）",
        "______",
        "待填写",
    ):
        with pytest.raises(ValueError):
            reject_blank_template_label(bad)

    for good in (
        "成都市文化馆",
        "四川省西岭谣文化旅游有限公司",
        "阿坝藏族羌族自治州汶川生态环境局",
    ):
        assert reject_blank_template_label(good) == good

    rules_path = Path("configs/mappings/contract_rules.yaml")
    engine = DeclarativeCleaningEngine(load_mapping_ruleset(rules_path))
    cleaned = engine.clean_record(
        [
            RawFieldInput(raw_key="party_a", raw_value="消费者（以下简称甲方）："),
            RawFieldInput(raw_key="party_b", raw_value="家庭服务机构（以下简称乙方）："),
        ]
    )
    assert cleaned.fields["party_a"].status == "FAILED"
    assert cleaned.fields["party_b"].status == "FAILED"
    assert cleaned.safe_ledger_values["party_a"] is None
    assert cleaned.safe_ledger_values["party_b"] is None


def test_t3_11_gatekeeper_cjk_whitespace_and_payment_terms_strict_digits() -> None:
    rules_path = Path("configs/mappings/contract_rules.yaml")
    engine = DeclarativeCleaningEngine(load_mapping_ruleset(rules_path))
    gatekeeper = ThreeTierGatekeeper(engine)

    source_text = (
        "付款方式：1、合同签订后 15 日内支付合同总价的 40%，即 758,000.00 元；"
        "2、项目验收合格后 10 日内支付剩余 60%，即 1,137,000.00 元。"
    )
    chunk = ChunkSourceRef(
        chunk_index=0,
        chunk_type="text",
        section_title="付款条款",
        content=source_text,
        page_num=5,
        bbox=[],
    )

    # 1. 合法付款条款（含空格及条款编号标点微差，全部数字一致）应通过 TIER2
    raw_ok = (
        "合同签订后15日内支付合同总价的40%，即758,000.00元；"
        "项目验收合格后10日内支付剩余60%，即1,137,000.00元。"
    )
    cleaned_ok = engine.clean_record([RawFieldInput(raw_key="payment_terms", raw_value=raw_ok)])
    gate_ok = gatekeeper.evaluate_record(
        cleaning_result=cleaned_ok,
        anchored_fields=[
            AnchoredFieldExtraction(
                raw_key="payment_terms",
                raw_value=raw_ok,
                evidence_quote=source_text,
                source_chunk_index=0,
                source_chunk_valid=True,
                source_chunk_content=source_text,
            )
        ],
        all_chunks=[chunk],
    )
    assert gate_ok.field_evaluations["payment_terms"].needs_review is False
    assert gate_ok.field_evaluations["payment_terms"].fuzzy_score == Decimal("1.000")

    # 2. 篡改任意数字（40% -> 50%）仍必须被 TIER2 严格拦截
    raw_tampered = (
        "合同签订后15日内支付合同总价的50%，即758,000.00元；"
        "项目验收合格后10日内支付剩余60%，即1,137,000.00元。"
    )
    cleaned_bad = engine.clean_record(
        [RawFieldInput(raw_key="payment_terms", raw_value=raw_tampered)]
    )
    gate_bad = gatekeeper.evaluate_record(
        cleaning_result=cleaned_bad,
        anchored_fields=[
            AnchoredFieldExtraction(
                raw_key="payment_terms",
                raw_value=raw_tampered,
                evidence_quote=source_text,
                source_chunk_index=0,
                source_chunk_valid=True,
                source_chunk_content=source_text,
            )
        ],
        all_chunks=[chunk],
    )
    assert gate_bad.field_evaluations["payment_terms"].needs_review is True
    cand = gate_bad.field_evaluations["payment_terms"].review_candidate
    assert cand is not None
    assert cand.trigger_tier == "TIER2_GROUNDING"

    # 3. 跨相邻切片（chunk_0 -> chunk_1）截断的合法付款条款也应被锚定，篡改数字仍拦截
    chunk_a = ChunkSourceRef(
        chunk_index=0,
        chunk_type="text",
        section_title="付款条款",
        content=(
            "1.预付款（40%）15 个工作日内支付合同总金额40%，"
            "即人民币758,000.00 元。2.尾款（60%）完整移"
        ),
        page_num=5,
        bbox=[],
    )
    chunk_b = ChunkSourceRef(
        chunk_index=1,
        chunk_type="text",
        section_title="付款条款",
        content=(
            "交全套资料，经甲方验收合格后15 个工作日内支付剩余60%款项，"
            "即人民币1,137,000.00 元。"
        ),
        page_num=5,
        bbox=[],
    )
    raw_split = (
        "1.预付款（40%）15 个工作日内支付合同总金额40%，即人民币758,000.00 元。"
        "2.尾款（60%）完整移交全套资料，经甲方验收合格后15 个工作日内"
        "支付剩余60%款项，即人民币1,137,000.00 元。"
    )
    cleaned_split = engine.clean_record(
        [RawFieldInput(raw_key="payment_terms", raw_value=raw_split)]
    )
    gate_split = gatekeeper.evaluate_record(
        cleaning_result=cleaned_split,
        anchored_fields=[
            AnchoredFieldExtraction(
                raw_key="payment_terms",
                raw_value=raw_split,
                evidence_quote=chunk_a.content,
                source_chunk_index=0,
                source_chunk_valid=True,
                source_chunk_content=chunk_a.content,
            )
        ],
        all_chunks=[chunk_a, chunk_b],
    )
    assert gate_split.field_evaluations["payment_terms"].needs_review is False

    # 4. 列表序号（1.预付款 / 2.尾款）中的点号不视为小数点，
    # 但真正小数（1.5 / 1000.05）仍严禁子串混过
    assert _contains_numeric_token("1.\n预付款（40%）\n2.\n尾款（60%）", "1") is True
    assert _contains_numeric_token("1.\n预付款（40%）\n2.\n尾款（60%）", "2") is True
    assert _contains_numeric_token("比例为 1.5 倍", "1") is False
    assert _contains_numeric_token("比例为 1.5 倍", "5") is False
    assert _contains_numeric_token("金额 1000.05 元", "1000") is False
    assert _contains_numeric_token("金额 1000.00 元", "1000") is True


def test_t3_11_gatekeeper_fiscal_period_equivalence_and_cross_period_block() -> None:
    rules_path = Path("configs/mappings/report_rules.yaml")
    engine = DeclarativeCleaningEngine(load_mapping_ruleset(rules_path))
    gatekeeper = ThreeTierGatekeeper(engine)

    annual_source = (
        "| 项目 | 2024年 | 2023年 |\n"
        "| 营业收入 | 407,149,511,000.00 | 372,037,280,000.00 |"
    )
    annual_chunk = ChunkSourceRef(
        chunk_index=0,
        chunk_type="table",
        section_title="主要会计数据",
        content=annual_source,
        page_num=5,
        bbox=[],
    )

    # 2024年度 / 2024年末 相对表头 2024年 应放行
    for raw_p in ("2024年度", "2024年末"):
        cleaned = engine.clean_record([RawFieldInput(raw_key="fiscal_period", raw_value=raw_p)])
        gate = gatekeeper.evaluate_record(
            cleaning_result=cleaned,
            anchored_fields=[
                AnchoredFieldExtraction(
                    raw_key="fiscal_period",
                    raw_value=raw_p,
                    evidence_quote="| 项目 | 2024年 | 2023年 |",
                    source_chunk_index=0,
                    source_chunk_valid=True,
                    source_chunk_content=annual_source,
                )
            ],
            all_chunks=[annual_chunk],
        )
        assert gate.field_evaluations["fiscal_period"].needs_review is False

    # 严禁跨期间混同：原文为 2024年6月30日（H1），抽取 2024年度（FY）必须触发 TIER2
    h1_source = "截至2024年6月30日，资产总计为 100,000,000.00 元。"
    h1_chunk = ChunkSourceRef(
        chunk_index=0,
        chunk_type="text",
        section_title="资产负债表",
        content=h1_source,
        page_num=5,
        bbox=[],
    )
    cleaned_h1_bad = engine.clean_record(
        [RawFieldInput(raw_key="fiscal_period", raw_value="2024年度")]
    )
    gate_h1_bad = gatekeeper.evaluate_record(
        cleaning_result=cleaned_h1_bad,
        anchored_fields=[
            AnchoredFieldExtraction(
                raw_key="fiscal_period",
                raw_value="2024年度",
                evidence_quote=h1_source,
                source_chunk_index=0,
                source_chunk_valid=True,
                source_chunk_content=h1_source,
            )
        ],
        all_chunks=[h1_chunk],
    )
    assert gate_h1_bad.field_evaluations["fiscal_period"].needs_review is True


def test_t3_12_strip_unanswerable_prefix_and_stream_filter() -> None:
    raw = "[UNANSWERABLE] 现有制度仅规定常规标准，未单列北京住宿限额。"
    assert is_layer2_unanswerable(raw) is True
    assert strip_unanswerable_prefix(raw) == "现有制度仅规定常规标准，未单列北京住宿限额。"
    assert strip_unanswerable_prefix("  [unanswerable]：") != ""
    assert "[UNANSWERABLE]" not in strip_unanswerable_prefix("  [unanswerable]：")

    # 碎片化流式输出剥离前缀
    flt = _UnanswerableStreamFilter()
    emitted = []
    for piece in ["[UN", "ANSWER", "ABLE]", " ", "现有文档未披露该项数据。"]:
        out = flt.feed(piece)
        if out:
            emitted.append(out)
    tail = flt.finish()
    if tail:
        emitted.append(tail)
    assert flt.detected_prefix is True
    assert "".join(emitted) == "现有文档未披露该项数据。"

    # 正常回答首块立即零延迟透传
    flt_normal = _UnanswerableStreamFilter()
    assert flt_normal.feed("根据") == "根据"
    assert flt_normal.feed("管理办法 [C1]。") == "管理办法 [C1]。"
    assert flt_normal.finish() == ""
    assert flt_normal.detected_prefix is False

    # 仅输出 [UNANSWERABLE] 时兜底输出可读中文拒答文案
    flt_empty = _UnanswerableStreamFilter()
    assert flt_empty.feed("[UNANSWERABLE]") == ""
    fallback = flt_empty.finish()
    assert flt_empty.detected_prefix is True
    assert fallback and "[UNANSWERABLE]" not in fallback
