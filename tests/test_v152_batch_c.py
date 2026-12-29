from __future__ import annotations

from pathlib import Path

import pymupdf as fitz
import pytest

from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.schemas.parsing import BBox, ParsedBlock, ParsedDocument
from app.services.cleaning.engine import DeclarativeCleaningEngine
from app.services.cleaning.gatekeeper import (
    ThreeTierGatekeeper,
    _compute_partial_fuzzy_score,
    _is_fiscal_period_anchored,
)
from app.services.ingestion.chunker import chunk_document, detect_heading_level
from app.services.ingestion.pdf_parser import (
    _is_valid_borderless_table,
    _should_try_borderless_table_fallback,
    dedupe_overlapping_char_records,
    parse_pdf,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _bbox(page: int = 1, y0: float = 0.1, y1: float = 0.2) -> BBox:
    return BBox(page=page, x0=0.1, y0=y0, x1=0.9, y1=y1)


# =============================================================================
# T4-06: PDF 描边伪加粗重叠字符去重（保留正常连续重复字符 1000 / 2024 / 年年）
# =============================================================================


def test_t4_06_dedupe_overlapping_char_records_removes_stroke_shadows_only() -> None:
    # 模拟 PDF 描边加粗：同一词组偏移 0.28pt 重画两遍（期, 次, 期, 次）
    stroke_chars = [
        ("期", 49.76, 33.81),
        ("次", 59.52, 33.81),
        ("期", 49.47, 33.81),
        ("次", 59.24, 33.81),
        ("支", 143.98, 33.81),
        ("付", 153.75, 33.81),
        ("金", 163.51, 33.81),
        ("额", 173.28, 33.81),
        ("支", 143.69, 33.81),
        ("付", 153.46, 33.81),
        ("金", 163.22, 33.81),
        ("额", 172.99, 33.81),
    ]
    deduped = dedupe_overlapping_char_records(stroke_chars)
    assert "".join(c[0] for c in deduped) == "期次支付金额"

    # 正常连续重复字符（1000 / 2024 / 年年）字距远大于 0.8pt，必须 100% 保留
    normal_chars = [
        ("1", 50.0, 100.0),
        ("0", 56.0, 100.0),
        ("0", 62.0, 100.0),
        ("0", 68.0, 100.0),
        (" ", 74.0, 100.0),
        ("2", 80.0, 100.0),
        ("0", 86.0, 100.0),
        ("2", 92.0, 100.0),
        ("4", 98.0, 100.0),
        ("年", 108.0, 100.0),
        ("年", 118.0, 100.0),
    ]
    kept = dedupe_overlapping_char_records(normal_chars)
    assert "".join(c[0] for c in kept) == "1000 2024年年"


@pytest.mark.asyncio
async def test_t4_06_pdf_parser_dedupes_stroke_table_headers_and_preserves_numbers(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "stroke_shadow_table.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    # 绘制 2x2 有框线表格
    xs = [60, 260, 500]
    ys = [80, 110, 145]
    for y in ys:
        page.draw_line((xs[0], y), (xs[-1], y), color=(0, 0, 0), width=1)
    for x in xs:
        page.draw_line((x, ys[0]), (x, ys[-1]), color=(0, 0, 0), width=1)

    # 表头用 0.3pt 偏移绘制两遍模拟描边伪加粗（ASCII 字体确保无字库依赖）
    page.insert_text((70.0, 100.0), "ITEM", fontsize=11)
    page.insert_text((70.3, 100.0), "ITEM", fontsize=11)
    page.insert_text((270.0, 100.0), "AMOUNT", fontsize=11)
    page.insert_text((270.3, 100.0), "AMOUNT", fontsize=11)

    # 数据行含正常连续重复字符 1000 与 2024
    page.insert_text((70.0, 132.0), "2024 FEE", fontsize=11)
    page.insert_text((270.0, 132.0), "1000.00", fontsize=11)

    # 表外正文同样构造描边伪加粗与正常重复数字
    page.insert_text((60.0, 200.0), "TOTAL", fontsize=11)
    page.insert_text((60.25, 200.0), "TOTAL", fontsize=11)
    page.insert_text((60.0, 225.0), "Year 2024 amount 1000", fontsize=11)

    doc.save(str(pdf_path))
    doc.close()

    parsed = await parse_pdf(pdf_path, doc_category="contract")
    full_text = "\n".join(b.content for b in parsed.blocks)
    table_blocks = [b for b in parsed.blocks if b.block_type == "table"]

    assert len(table_blocks) == 1
    assert "IITT" not in table_blocks[0].content
    assert "AAMM" not in table_blocks[0].content
    assert "ITEM" in table_blocks[0].content
    assert "AMOUNT" in table_blocks[0].content
    assert "1000.00" in table_blocks[0].content
    assert "2024" in table_blocks[0].content
    assert "TTOOTT" not in full_text
    assert "TOTAL" in full_text
    assert "Year 2024 amount 1000" in full_text


# =============================================================================
# T4-07: 跨行季度表头归一化 + 受门控无竖线三线表回退（防双栏正文误建表）
# =============================================================================


def test_t4_07_gatekeeper_multiline_quarterly_header_passes_tier2() -> None:
    source_multiline = (
        "（人民币百万元）\n"
        "2024年\n第一季度\n2024年\n第二季度\n"
        "营业收入 86,417 86,528"
    )
    assert _is_fiscal_period_anchored("2024年第一季度", source_multiline)
    assert _is_fiscal_period_anchored("2024-Q1", source_multiline)
    assert _is_fiscal_period_anchored("2024年\r\n第二季度", source_multiline)
    assert not _is_fiscal_period_anchored("2024-Q3", source_multiline)
    assert _compute_partial_fuzzy_score("2024年第一季度", source_multiline) == 1

    engine = DeclarativeCleaningEngine.from_yaml(
        PROJECT_ROOT / "configs" / "mappings" / "report_rules.yaml"
    )
    gatekeeper = ThreeTierGatekeeper(engine)

    chunk = ChunkSourceRef(
        chunk_index=0,
        chunk_type="text",
        page_num=15,
        content=source_multiline,
        bbox=[{"page": 15, "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.5}],
    )
    raw_fields = {
        "entity_name": "招商银行股份有限公司",
        "fiscal_period": "2024年第一季度",
        "metric_name": "营业收入",
        "metric_value": "86,417",
        "unit": "人民币百万元",
    }
    anchored = [
        AnchoredFieldExtraction(
            raw_key="entity_name",
            raw_value="招商银行股份有限公司",
            evidence_quote="招商银行股份有限公司",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content="招商银行股份有限公司\n" + source_multiline,
            evidence_bbox=chunk.bbox,
        ),
        AnchoredFieldExtraction(
            raw_key="fiscal_period",
            raw_value="2024年第一季度",
            evidence_quote="2024年\n第一季度",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=source_multiline,
            evidence_bbox=chunk.bbox,
        ),
        AnchoredFieldExtraction(
            raw_key="metric_name",
            raw_value="营业收入",
            evidence_quote="营业收入 86,417",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=source_multiline,
            evidence_bbox=chunk.bbox,
        ),
        AnchoredFieldExtraction(
            raw_key="metric_value",
            raw_value="86,417",
            evidence_quote="营业收入 86,417",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=source_multiline,
            evidence_bbox=chunk.bbox,
        ),
        AnchoredFieldExtraction(
            raw_key="unit",
            raw_value="人民币百万元",
            evidence_quote="（人民币百万元）",
            source_chunk_index=0,
            source_chunk_valid=True,
            source_chunk_content=source_multiline,
            evidence_bbox=chunk.bbox,
        ),
    ]
    cleaning_res = engine.clean_record(raw_fields)
    gate_res = gatekeeper.evaluate_record(
        cleaning_result=cleaning_res,
        anchored_fields=anchored,
        all_chunks=[chunk],
    )
    fp_eval = gate_res.field_evaluations["fiscal_period"]
    assert fp_eval.needs_review is False
    assert cleaning_res.fields["fiscal_period"].cleaned_value == "2024-Q1"


def test_t4_07_borderless_fallback_gating_rules() -> None:
    two_col_prose = (
        "Chapter One General Provisions\n"
        "Left column policy paragraph explaining administrative workflow\n"
        "Right column commentary on compliance and daily governance\n"
        "Both columns contain only prose without financial table anchors."
    )
    assert not _should_try_borderless_table_fallback(two_col_prose, doc_category="policy")
    assert not _should_try_borderless_table_fallback(two_col_prose, doc_category=None)

    toc_page = (
        "目录\n"
        "第一章 公司简介..................1\n"
        "第二章 财务摘要..................14\n"
        "第三章 管理层讨论................35\n"
    )
    assert not _should_try_borderless_table_fallback(toc_page, doc_category="financial_report")

    fin_table_text = (
        "单位：人民币百万元\n"
        "营业收入 337,488 339,123 -0.48\n"
        "净利润 149,559 148,006 1.05\n"
        "总资产 12,152,036 11,028,483 10.19\n"
    )
    assert _should_try_borderless_table_fallback(fin_table_text, doc_category=None)
    assert _should_try_borderless_table_fallback(fin_table_text, doc_category="financial_report")

    # 质量门槛：双栏纯文本（无数字）或稀疏表（非空占比 < 0.35）或超宽表（>12 列）一律拒绝
    assert not _is_valid_borderless_table([["Left prose", "Right prose"], ["More", "Text"]])
    assert not _is_valid_borderless_table([["A", "", "", "", ""], ["100", "", "", "", ""]])
    wide_row = [str(i) for i in range(13)]
    assert not _is_valid_borderless_table([wide_row, wide_row])
    assert _is_valid_borderless_table(
        [
            ["Metric", "2024-Q1", "2024-Q2"],
            ["Revenue", "86,417", "86,528"],
            ["Net Profit", "38,077", "36,666"],
        ]
    )


@pytest.mark.asyncio
async def test_t4_07_borderless_three_line_table_fallback_only_for_financial_pages(
    tmp_path: Path,
) -> None:
    # 1. 构造无竖线三线表财报页 -> financial_report 模式下应提取为 table
    fin_pdf = tmp_path / "three_line_financial.pdf"
    doc = fitz.open()
    p = doc.new_page(width=595, height=842)
    p.draw_line((60, 108), (520, 108), width=1.2)
    p.draw_line((60, 125), (520, 125), width=0.8)
    p.draw_line((60, 189), (520, 189), width=1.2)
    p.insert_text((70, 120), "Metric", fontsize=10)
    p.insert_text((250, 120), "2024-Q1", fontsize=10)
    p.insert_text((400, 120), "2024-Q2", fontsize=10)
    p.insert_text((70, 145), "Revenue", fontsize=10)
    p.insert_text((250, 145), "86,417", fontsize=10)
    p.insert_text((400, 145), "86,528", fontsize=10)
    p.insert_text((70, 165), "NetProfit", fontsize=10)
    p.insert_text((250, 165), "38,077", fontsize=10)
    p.insert_text((400, 165), "36,666", fontsize=10)
    p.insert_text((70, 185), "CashFlow", fontsize=10)
    p.insert_text((250, 185), "109,388", fontsize=10)
    p.insert_text((400, 185), "179,053", fontsize=10)
    doc.save(str(fin_pdf))
    doc.close()

    parsed_fin = await parse_pdf(fin_pdf, doc_category="financial_report")
    fin_tables = [b for b in parsed_fin.blocks if b.block_type == "table"]
    assert len(fin_tables) == 1
    assert "86,417" in fin_tables[0].content
    assert "86,528" in fin_tables[0].content

    # 2. 构造带页眉/页脚两条横线的普通双栏正文（非财报）-> 绝不能误触发三线表回退
    prose_pdf = tmp_path / "two_column_policy.pdf"
    doc2 = fitz.open()
    p2 = doc2.new_page(width=595, height=842)
    p2.draw_line((60, 90), (520, 90), width=0.8)
    p2.draw_line((60, 260), (520, 260), width=0.8)
    for row_idx in range(4):
        y = 120 + row_idx * 25
        p2.insert_text((70, y), "Left column policy statement text", fontsize=10)
        p2.insert_text((320, y), "Right column administrative guidance", fontsize=10)
    doc2.save(str(prose_pdf))
    doc2.close()

    parsed_prose = await parse_pdf(prose_pdf, doc_category="policy")
    assert [b for b in parsed_prose.blocks if b.block_type == "table"] == []
    assert any(b.block_type == "text" for b in parsed_prose.blocks)


# =============================================================================
# T4-10: 合同抽取 Prompt 显式隔离采购预算/最高限价与已签合同成交总金额
# =============================================================================


def test_t4_10_contract_prompt_separates_budget_ceiling_from_signed_contract_amount() -> None:
    prompt = (PROJECT_ROOT / "configs" / "prompts" / "extract_contract_v1.txt").read_text(
        encoding="utf-8"
    )
    dual_prompt = (
        PROJECT_ROOT / "configs" / "prompts" / "extract_contract_dual_v1.txt"
    ).read_text(encoding="utf-8")

    for required_term in ("采购预算", "预算金额", "最高限价", "竞争性磋商文件", "null"):
        assert required_term in prompt, f"extract_contract_v1.txt 缺少关键约束词：{required_term}"
    assert "contract_amount" in prompt
    assert "最高限价" in dual_prompt and "contract_amount" in dual_prompt


# =============================================================================
# T4-11: 收紧 chunker 括弧序号标题判定（长条款句不得污染 section_title）
# =============================================================================


def test_t4_11_parenthesized_clause_sentences_do_not_pollute_section_title() -> None:
    long_clause = (
        "（四）年满60周岁以上的退休人员出差时，经批准可乘坐高铁一等座或软卧并据实报销。"
    )
    short_clause_with_punct = "（二）交纳交通费用时，按标准报销。"
    short_valid_heading = "（二）住宿费标准"

    assert (
        detect_heading_level(ParsedBlock(block_type="text", content=long_clause, page_num=4))
        is None
    )
    assert (
        detect_heading_level(
            ParsedBlock(block_type="text", content=short_clause_with_punct, page_num=6)
        )
        is None
    )
    assert (
        detect_heading_level(
            ParsedBlock(block_type="text", content=short_valid_heading, page_num=5)
        )
        == 3
    )

    doc = ParsedDocument(
        file_type="pdf",
        page_count=2,
        blocks=[
            ParsedBlock(
                block_type="text",
                content="第三章 城市间交通费",
                page_num=1,
                bbox=[_bbox(1, 0.08, 0.12)],
            ),
            ParsedBlock(
                block_type="text",
                content=long_clause,
                page_num=1,
                bbox=[_bbox(1, 0.15, 0.25)],
            ),
            ParsedBlock(
                block_type="text",
                content=short_valid_heading,
                page_num=2,
                bbox=[_bbox(2, 0.08, 0.12)],
            ),
            ParsedBlock(
                block_type="text",
                content="出差人员住宿费按照财政部发布的分地区标准执行。",
                page_num=2,
                bbox=[_bbox(2, 0.15, 0.22)],
            ),
        ],
    )
    chunks = chunk_document(doc, "差旅费管理办法.pdf")
    assert len(chunks) == 2
    # 长条文作为正文保留，未写入 section_title
    assert chunks[0].section_title == "第三章 城市间交通费"
    assert "年满60周岁以上" in chunks[0].content
    # 短无标点标题（二）住宿费标准 正常更新 section_title
    assert chunks[1].section_title == "第三章 城市间交通费 / （二）住宿费标准"
