from __future__ import annotations

from app.config import Settings
from app.schemas.parsing import BBox, ParsedBlock, ParsedDocument
from app.services.ingestion.chunker import chunk_document


def _bbox(page: int, y0: float, y1: float) -> BBox:
    return BBox(page=page, x0=0.1, y0=y0, x1=0.9, y1=y1)


def test_heading_hierarchy_inheritance_and_prefix_separation() -> None:
    doc = ParsedDocument(
        file_type="pdf",
        page_count=2,
        blocks=[
            ParsedBlock(
                block_type="text",
                content="第一章 采购范围",
                page_num=1,
                bbox=[_bbox(1, 0.1, 0.15)],
            ),
            ParsedBlock(
                block_type="text",
                content="一、硬件清单",
                page_num=1,
                bbox=[_bbox(1, 0.16, 0.2)],
            ),
            ParsedBlock(
                block_type="text",
                content="乙方须按合同约定交付服务器设备。",
                page_num=1,
                bbox=[_bbox(1, 0.22, 0.28)],
            ),
            ParsedBlock(
                block_type="table",
                content="| 型号 | 数量 |\n| --- | --- |\n| S1 | 10 |",
                page_num=1,
                bbox=[_bbox(1, 0.30, 0.45)],
            ),
            ParsedBlock(
                block_type="text",
                content="第二章 违约责任",
                page_num=2,
                bbox=[_bbox(2, 0.1, 0.15)],
            ),
            ParsedBlock(
                block_type="text",
                content="逾期交付每日按合同总额万分之五计收违约金。",
                page_num=2,
                bbox=[_bbox(2, 0.18, 0.25)],
            ),
        ],
    )

    chunks = chunk_document(doc, "采购合同.pdf")
    assert len(chunks) == 3

    assert chunks[0].section_title == "第一章 采购范围 / 一、硬件清单"
    assert chunks[1].chunk_type == "table"
    assert chunks[1].section_title == "第一章 采购范围 / 一、硬件清单"
    # 新的一级章节应重置旧的二级标题
    assert chunks[2].section_title == "第二章 违约责任"

    for idx, ch in enumerate(chunks):
        assert ch.chunk_index == idx
        assert ch.context_prefix.startswith("[文件: 采购合同.pdf | 章节: ")
        assert f"| 页码: P{ch.page_num}]" in ch.context_prefix
        # 严禁将 context_prefix 混写进原始 content
        assert "[文件:" not in ch.content


def test_oversized_table_splits_by_row_with_repeated_header() -> None:
    header = "| 编号 | 费用名称 | 金额（元） |"
    sep = "| --- | --- | --- |"
    rows = [f"| R{i:03d} | 企业云主机运维服务费第{i}期 | {10000 + i}.00 |" for i in range(1, 25)]
    big_table = "\n".join([header, sep, *rows])

    doc = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[
            ParsedBlock(
                block_type="heading",
                content="第三章 报价清单",
                page_num=1,
                heading_level=1,
            ),
            ParsedBlock(
                block_type="table",
                content=big_table,
                page_num=1,
                bbox=[_bbox(1, 0.2, 0.8)],
            ),
        ],
    )
    settings = Settings(chunk_table_max_chars=260)
    chunks = chunk_document(doc, "报价单.pdf", settings=settings)

    assert len(chunks) > 2
    for ch in chunks:
        assert ch.chunk_type == "table"
        assert ch.section_title == "第三章 报价清单"
        lines = ch.content.splitlines()
        assert lines[0] == header
        assert lines[1] == sep
        assert len(lines) >= 3

    # 全部 24 行数据均完整保留，无丢失
    joined = "\n".join(c.content for c in chunks)
    for i in range(1, 25):
        assert f"| R{i:03d} |" in joined


def test_merged_text_chunks_preserve_all_pages_in_bbox() -> None:
    """跨页正文严格按页封口，杜绝第二页正文被归到第一页导致引用页码偏移（PAGE_MISMATCH）。"""
    doc = ParsedDocument(
        file_type="pdf",
        page_count=2,
        blocks=[
            ParsedBlock(block_type="heading", content="第一章 总则", page_num=1, heading_level=1),
            ParsedBlock(
                block_type="text",
                content="第一页末尾的短段落内容。",
                page_num=1,
                bbox=[_bbox(1, 0.80, 0.90)],
            ),
            ParsedBlock(
                block_type="text",
                content="第二页开头延续的短段落内容。",
                page_num=2,
                bbox=[_bbox(2, 0.10, 0.20)],
            ),
        ],
    )
    chunks = chunk_document(doc, "cross_page.pdf")
    assert len(chunks) == 2
    assert chunks[0].page_num == 1
    assert {b.page for b in chunks[0].bbox} == {1}
    assert chunks[1].page_num == 2
    assert {b.page for b in chunks[1].bbox} == {2}
    assert chunks[1].section_title == "第一章 总则"


def test_sentence_overlap_preserves_decimal_numbers() -> None:
    sentences = [
        f"第{i}条约定合同单价为人民币 1234.56 元，按季度结算。" for i in range(1, 15)
    ]
    doc = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[ParsedBlock(block_type="text", content="".join(sentences), page_num=1)],
    )
    settings = Settings(
        chunk_target_min_chars=120,
        chunk_target_max_chars=200,
        chunk_overlap_chars=60,
    )
    chunks = chunk_document(doc, "price.pdf", settings=settings)
    assert len(chunks) >= 2
    for ch in chunks:
        # 禁止把小数 1234.56 截断
        assert "1234." not in ch.content.replace("1234.56", "")
    # 相邻正文块存在句子级 overlap
    assert any(line in chunks[1].content for line in chunks[0].content.splitlines())


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


def test_empty_and_whitespace_blocks_produce_no_chunks() -> None:
    empty_doc = ParsedDocument(file_type="pdf", page_count=1, blocks=[])
    assert chunk_document(empty_doc, "empty.pdf") == []

    blank_doc = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[
            ParsedBlock(block_type="text", content="   \n\t  ", page_num=1),
            ParsedBlock(block_type="table", content="   ", page_num=1),
        ],
    )
    assert chunk_document(blank_doc, "blank.pdf") == []


def test_continuous_text_without_punctuation_does_not_loop_infinitely() -> None:
    no_punct = "甲乙双方约定违约赔偿条款编号20260001" * 120  # 无任何句号标点，> 2000 字
    doc = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[ParsedBlock(block_type="text", content=no_punct, page_num=1)],
    )
    settings = Settings(
        chunk_target_min_chars=200,
        chunk_target_max_chars=300,
        chunk_overlap_chars=40,
    )
    chunks = chunk_document(doc, "no_punct.pdf", settings=settings)
    assert len(chunks) >= 6
    assert all(0 < len(c.content) <= 300 for c in chunks)


def test_single_ultra_long_table_row_does_not_hang() -> None:
    header = "| 列1 | 列2 |"
    sep = "| --- | --- |"
    huge_row = f"| A | {'超长说明文字' * 100} |"
    doc = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[
            ParsedBlock(
                block_type="table",
                content=f"{header}\n{sep}\n{huge_row}",
                page_num=1,
            )
        ],
    )
    settings = Settings(chunk_table_max_chars=150)
    chunks = chunk_document(doc, "huge_row.pdf", settings=settings)
    assert len(chunks) == 1
    assert chunks[0].content.startswith(f"{header}\n{sep}\n")


def test_malformed_table_without_separator_does_not_crash() -> None:
    raw = "\n".join(f"| 行{i} | 值{i} |" for i in range(40))
    doc = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[ParsedBlock(block_type="table", content=raw, page_num=1)],
    )
    settings = Settings(chunk_table_max_chars=120)
    chunks = chunk_document(doc, "malformed.pdf", settings=settings)
    assert len(chunks) >= 2
    assert all(c.chunk_type == "table" and c.content.strip() for c in chunks)


def test_heading_only_document_is_preserved_cleanly() -> None:
    doc = ParsedDocument(
        file_type="docx",
        page_count=1,
        blocks=[
            ParsedBlock(
                block_type="heading",
                content="第一章 仅标题文档",
                page_num=1,
                heading_level=1,
            )
        ],
    )
    chunks = chunk_document(doc, "heading_only.docx")
    assert len(chunks) == 1
    assert chunks[0].section_title == "第一章 仅标题文档"
    assert chunks[0].content == "第一章 仅标题文档"


def test_arabic_subheading_level3_and_long_sentence_guard() -> None:
    doc = ParsedDocument(
        file_type="pdf",
        page_count=2,
        blocks=[
            ParsedBlock(
                block_type="heading",
                content="2024 年年度财务报告",
                page_num=1,
                heading_level=1,
            ),
            ParsedBlock(block_type="text", content="二、财务报表", page_num=1),
            ParsedBlock(block_type="text", content="1、合并资产负债表", page_num=1),
            ParsedBlock(
                block_type="table",
                content="| 项目 | 期末余额 |\n| --- | --- |\n| 货币资金 | 230,736,071.85 |",
                page_num=1,
            ),
            ParsedBlock(block_type="text", content="七、合并财务报表项目注释", page_num=2),
            ParsedBlock(block_type="text", content="61、营业收入和营业成本", page_num=2),
            ParsedBlock(
                block_type="text",
                content=(
                    "1、本公司于2024年度实现营业收入人民币二十四亿六千四百五十一万元整，"
                    "全部符合企业会计准则收入确认要求。"
                ),
                page_num=2,
            ),
            ParsedBlock(block_type="text", content="2、说明完毕。", page_num=2),
        ],
    )
    chunks = chunk_document(doc, "年报.pdf")
    assert len(chunks) == 2
    assert chunks[0].chunk_type == "table"
    assert chunks[0].section_title == "2024 年年度财务报告 / 二、财务报表 / 1、合并资产负债表"
    assert chunks[1].chunk_type == "text"
    assert chunks[1].section_title == (
        "2024 年年度财务报告 / 七、合并财务报表项目注释 / 61、营业收入和营业成本"
    )
    assert "本公司于2024年度实现营业收入" in chunks[1].content
    assert "2、说明完毕。" in chunks[1].content


def test_numbered_clause_body_first_line_is_not_swallowed_into_section_title() -> None:
    """回归：形如 3.3 / 4.2 的条款正文首行不得被误判为标题吞入 section_title 而从 content 消失。"""
    doc = ParsedDocument(
        file_type="pdf",
        page_count=1,
        blocks=[
            ParsedBlock(
                block_type="heading", content="第四章 发票核验", page_num=1, heading_level=1
            ),
            ParsedBlock(
                block_type="text",
                content=(
                    "4.2 合同付款报销须同步关联已过审的合同编号、业务验收单"
                    "以及对应法定税率（现代服务业6%或"
                ),
                page_num=1,
            ),
            ParsedBlock(
                block_type="text",
                content="货物销售13%）的增值税专用发票，严禁无合同提前放款。",
                page_num=1,
            ),
        ],
    )
    chunks = chunk_document(doc, "制度.pdf")
    assert len(chunks) == 1
    assert chunks[0].section_title == "第四章 发票核验"
    assert "现代服务业6%" in chunks[0].content
    assert "货物销售13%" in chunks[0].content
