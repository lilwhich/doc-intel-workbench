from __future__ import annotations

from pathlib import Path

import httpx
import pymupdf as fitz
import pytest

from app.errors import DocumentParseError, OCRProviderError
from app.services.ingestion.ocr_router import GeminiOCRProvider, StubOCRProvider
from app.services.ingestion.office_parser import parse_docx, parse_xlsx, sanitize_md_cell
from app.services.ingestion.pdf_parser import parse_pdf
from tests.conftest import (
    build_complex_table_pdf,
    build_encrypted_pdf,
    build_interleaved_docx,
    build_merged_xlsx,
    build_mixed_scanned_pdf,
    build_rotated_pdf,
)


def _assert_all_bboxes_valid(blocks) -> None:
    for block in blocks:
        for box in block.bbox:
            assert box.page >= 1
            assert 0.0 <= box.x0 < box.x1 <= 1.0
            assert 0.0 <= box.y0 < box.y1 <= 1.0


@pytest.mark.asyncio
async def test_parse_complex_table_pdf_no_duplicate_and_aligned_columns(tmp_path: Path) -> None:
    pdf_path = build_complex_table_pdf(tmp_path / "complex.pdf")
    parsed = await parse_pdf(pdf_path)

    assert parsed.file_type == "pdf"
    assert parsed.page_count == 1
    assert parsed.is_scanned is False
    _assert_all_bboxes_valid(parsed.blocks)

    table_blocks = [b for b in parsed.blocks if b.block_type == "table"]
    non_table_blocks = [b for b in parsed.blocks if b.block_type != "table"]
    assert len(table_blocks) == 1
    assert len(non_table_blocks) >= 2

    table_md = table_blocks[0].content
    # 核心表格数值必须出现在 Markdown 表格中，且严禁在正文中重复提取
    for unique_num in ("987654.32", "123456.78", "1111111.10"):
        assert unique_num in table_md
        for text_blk in non_table_blocks:
            assert unique_num not in text_blk.content

    # 验证 Markdown 表格每行列数严格对齐
    lines = [line.strip() for line in table_md.splitlines() if line.strip()]
    col_counts = [len(line.strip("|").split("|")) for line in lines]
    assert len(set(col_counts)) == 1
    assert col_counts[0] == 4

    # 验证合并单元格语义补齐（CloudSrv 跨行、SubtotalNote 跨列）
    assert table_md.count("CloudSrv") >= 2
    assert table_md.count("SubtotalNote") >= 2

    # 验证阅读顺序：开头标题在表格前，结尾付款条款在表格后
    table_idx = next(i for i, b in enumerate(parsed.blocks) if b.block_type == "table")
    assert table_idx > 0
    assert table_idx < len(parsed.blocks) - 1


@pytest.mark.asyncio
async def test_parse_mixed_pdf_routes_only_scanned_page_to_ocr(tmp_path: Path) -> None:
    pdf_path = build_mixed_scanned_pdf(tmp_path / "mixed.pdf")
    stub_ocr = StubOCRProvider(page_texts={2: "末页签章：示例甲方有限公司（盖章）"})
    parsed = await parse_pdf(pdf_path, ocr_provider=stub_ocr)

    assert parsed.page_count == 2
    assert parsed.is_scanned is True
    assert stub_ocr.called_pages == [2]

    p1_blocks = [b for b in parsed.blocks if b.page_num == 1]
    p2_blocks = [b for b in parsed.blocks if b.page_num == 2]
    assert any("HT-2026-0099" in b.content for b in p1_blocks)
    assert all(b.block_type != "ocr_block" for b in p1_blocks)

    assert len(p2_blocks) == 1
    assert p2_blocks[0].block_type == "ocr_block"
    assert "示例甲方有限公司" in p2_blocks[0].content
    assert p2_blocks[0].ocr_confidence is None
    assert p2_blocks[0].bbox[0].to_dict() == {
        "page": 2,
        "x0": 0.0,
        "y0": 0.0,
        "x1": 1.0,
        "y1": 1.0,
    }


@pytest.mark.asyncio
async def test_parse_rotated_pdf_produces_normalized_bboxes(tmp_path: Path) -> None:
    pdf_path = build_rotated_pdf(tmp_path / "rotated.pdf")
    parsed = await parse_pdf(pdf_path)

    assert parsed.page_count == 1
    assert len(parsed.blocks) >= 1
    _assert_all_bboxes_valid(parsed.blocks)


@pytest.mark.asyncio
async def test_gemini_ocr_provider_with_mocked_http() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == "test-key"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": "OCR 识别结果：总金额 880,000 元"}]}}
                ]
            },
        )

    provider = GeminiOCRProvider(
        api_key="test-key",
        model="gemini-2.5-flash",
        base_url="https://mock.gemini.local",
        transport=httpx.MockTransport(handler),
    )
    results = await provider.recognize_page(b"\x89PNG\r\n\x1a\nfake", page_num=3)
    assert len(results) == 1
    assert "880,000" in results[0].text
    assert results[0].confidence is None
    assert results[0].bbox[0].page == 3
    assert results[0].bbox[0].x0 == 0.0 and results[0].bbox[0].x1 == 1.0


def test_parse_docx_preserves_interleaved_xml_order(tmp_path: Path) -> None:
    docx_path = build_interleaved_docx(tmp_path / "sample.docx")
    parsed = parse_docx(docx_path)

    assert parsed.file_type == "docx"
    assert parsed.page_count == 1
    assert parsed.is_scanned is False
    assert all(b.bbox == [] and b.page_num == 1 for b in parsed.blocks)

    block_types = [b.block_type for b in parsed.blocks]
    assert block_types == ["heading", "text", "table", "heading", "text", "table", "text"]
    assert parsed.blocks[0].heading_level == 1
    assert parsed.blocks[3].heading_level == 2
    assert "第一段" in parsed.blocks[1].content
    assert "研发服务" in parsed.blocks[2].content
    assert "第二段" in parsed.blocks[4].content
    assert "验收款" in parsed.blocks[5].content
    assert "第三段" in parsed.blocks[6].content


def test_parse_xlsx_trims_empty_rows_cols_and_fills_merged_cells(tmp_path: Path) -> None:
    xlsx_path = build_merged_xlsx(tmp_path / "metrics.xlsx")
    parsed = parse_xlsx(xlsx_path)

    assert parsed.file_type == "xlsx"
    assert parsed.is_scanned is False
    # 空工作表应被跳过，仅保留两个非空工作表
    assert len(parsed.blocks) == 2
    assert all(b.bbox == [] and b.page_num == 1 for b in parsed.blocks)

    sheet1 = parsed.blocks[0]
    assert sheet1.section_hint == "财务指标"
    assert sheet1.content.count("华东区") == 2  # 纵向合并填充
    assert sheet1.content.count("合计") == 2  # 横向合并填充
    # 全空列已被剔除，应恰好 3 列
    lines = [line.strip() for line in sheet1.content.splitlines() if line.strip()]
    assert all(len(line.strip("|").split("|")) == 3 for line in lines)

    sheet2 = parsed.blocks[1]
    assert sheet2.section_hint == "费用明细"
    assert "88000" in sheet2.content


def test_parse_xlsx_respects_max_rows_guard(tmp_path: Path) -> None:
    xlsx_path = build_merged_xlsx(tmp_path / "metrics.xlsx")
    parsed = parse_xlsx(xlsx_path, max_rows_per_sheet=3)
    # 前 3 行（第 1 行为空，第 2 行为表头，第 3 行为营业收入），第 4 行净利润应被截断保护
    sheet1 = parsed.blocks[0]
    assert "营业收入" in sheet1.content
    assert "净利润" not in sheet1.content


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_parse_pdf_rejects_empty_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    with pytest.raises(DocumentParseError, match="为空"):
        await parse_pdf(empty)


@pytest.mark.asyncio
async def test_parse_pdf_rejects_fake_extension(tmp_path: Path) -> None:
    fake = tmp_path / "fake.pdf"
    fake.write_text("this is plain text disguised as pdf", encoding="utf-8")
    with pytest.raises(DocumentParseError, match="文件头"):
        await parse_pdf(fake)


@pytest.mark.asyncio
async def test_parse_pdf_rejects_corrupted_bytes(tmp_path: Path) -> None:
    corrupted = tmp_path / "corrupted.pdf"
    corrupted.write_bytes(b"%PDF-1.7\n\x00\xffcorrupted-stream-without-xref")
    with pytest.raises(DocumentParseError):
        await parse_pdf(corrupted)


@pytest.mark.asyncio
async def test_parse_pdf_rejects_encrypted_pdf(tmp_path: Path) -> None:
    enc = build_encrypted_pdf(tmp_path / "encrypted.pdf")
    with pytest.raises(DocumentParseError, match="加密"):
        await parse_pdf(enc)


@pytest.mark.asyncio
async def test_parse_pdf_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(DocumentParseError, match="不存在"):
        await parse_pdf(tmp_path / "does_not_exist.pdf")


def test_parse_docx_rejects_empty_and_corrupted_and_fake(tmp_path: Path) -> None:
    empty = tmp_path / "empty.docx"
    empty.write_bytes(b"")
    with pytest.raises(DocumentParseError):
        parse_docx(empty)

    fake = tmp_path / "fake.docx"
    fake.write_text("not a zip", encoding="utf-8")
    with pytest.raises(DocumentParseError):
        parse_docx(fake)

    corrupted = tmp_path / "corrupted.docx"
    corrupted.write_bytes(b"PK\x03\x04broken-zip-body")
    with pytest.raises(DocumentParseError):
        parse_docx(corrupted)


def test_parse_xlsx_rejects_empty_and_corrupted_and_fake(tmp_path: Path) -> None:
    empty = tmp_path / "empty.xlsx"
    empty.write_bytes(b"")
    with pytest.raises(DocumentParseError):
        parse_xlsx(empty)

    fake = tmp_path / "fake.xlsx"
    fake.write_text("plain text", encoding="utf-8")
    with pytest.raises(DocumentParseError):
        parse_xlsx(fake)

    corrupted = tmp_path / "corrupted.xlsx"
    corrupted.write_bytes(b"PK\x03\x04broken-xlsx-body")
    with pytest.raises(DocumentParseError):
        parse_xlsx(corrupted)


@pytest.mark.asyncio
async def test_gemini_ocr_provider_missing_key_and_http_error() -> None:
    no_key = GeminiOCRProvider(
        api_key="",
        model="gemini-2.5-flash",
        base_url="https://mock.gemini.local",
    )
    with pytest.raises(OCRProviderError, match="GEMINI_API_KEY"):
        await no_key.recognize_page(b"png", page_num=1)

    failing = GeminiOCRProvider(
        api_key="test-key",
        model="gemini-2.5-flash",
        base_url="https://mock.gemini.local",
        max_retries=0,
        transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="server error")),
    )
    with pytest.raises(OCRProviderError, match="500"):
        await failing.recognize_page(b"png", page_num=1)


# ---------------- M1.5 定点修复回归测试（真实算法，不 Mock 解析器） ----------------


@pytest.mark.asyncio
async def test_word_shading_rects_no_phantom_cols_and_empty_cells_stay_empty(
    tmp_path: Path,
) -> None:
    """
    构造模拟 Word 2016 的 PDF：
    - 极细黑色填充矩形作为表格边框（stroke=False）
    - 单元格内缩灰色纯填充底纹矩形（stroke=False, w>2.5, h>2.5）
    - 同时包含：真实纵向合并单元格 + 有数值行 + 独立空单元格行
    断言：保持精确 3 列无幻影膨胀、真实合并格正确填充、独立空单元格绝不向下抄数。
    """
    pdf_path = tmp_path / "word_shading_table.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    xs = [50.0, 210.0, 370.0, 530.0]
    ys = [120.0, 150.0, 180.0, 210.0, 240.0]

    # 1. 绘制 Word 风格的内缩灰色底纹矩形（stroke=False, fill=gray）
    for r_idx in range(4):
        for c_idx in range(3):
            if r_idx in (0, 2) or c_idx == 0:
                sh = page.new_shape()
                sh.draw_rect(
                    fitz.Rect(
                        xs[c_idx] + 4.0,
                        ys[r_idx] + 2.0,
                        xs[c_idx + 1] - 4.0,
                        ys[r_idx + 1] - 2.0,
                    )
                )
                sh.finish(color=None, fill=(0.83, 0.83, 0.83))
                sh.commit()

    # 2. 绘制 Word 风格的极细黑色填充线框（stroke=False, fill=black, 0.6pt）
    def draw_h_bar(x0: float, x1: float, y: float) -> None:
        sh = page.new_shape()
        sh.draw_rect(fitz.Rect(x0, y - 0.3, x1, y + 0.3))
        sh.finish(color=None, fill=(0.0, 0.0, 0.0))
        sh.commit()

    def draw_v_bar(x: float, y0: float, y1: float) -> None:
        sh = page.new_shape()
        sh.draw_rect(fitz.Rect(x - 0.3, y0, x + 0.3, y1))
        sh.finish(color=None, fill=(0.0, 0.0, 0.0))
        sh.commit()

    draw_h_bar(xs[0], xs[-1], ys[0])
    draw_h_bar(xs[0], xs[-1], ys[1])
    draw_h_bar(xs[0], xs[-1], ys[2])
    # ys[3] 仅从 xs[1] 开始 -> 让 Row 2 & Row 3 的 Col 0 形成真实纵向合并单元格
    draw_h_bar(xs[1], xs[-1], ys[3])
    draw_h_bar(xs[0], xs[-1], ys[4])
    for x in xs:
        draw_v_bar(x, ys[0], ys[-1])

    # Row 0: 表头
    page.insert_text((xs[0] + 8, ys[0] + 20), "Item", fontsize=10)
    page.insert_text((xs[1] + 8, ys[0] + 20), "Ending", fontsize=10)
    page.insert_text((xs[2] + 8, ys[0] + 20), "Beginning", fontsize=10)

    # Row 1: 有数值行
    page.insert_text((xs[0] + 8, ys[1] + 20), "Cash", fontsize=10)
    page.insert_text((xs[1] + 8, ys[1] + 20), "230,736,071.85", fontsize=10)
    page.insert_text((xs[2] + 8, ys[1] + 20), "149,397,653.74", fontsize=10)

    # Row 2 & Row 3: Col 0 真实纵向合并（GroupA）；Row 2 Col 1-2 为独立空单元格，Row 3 Col 1 有数值
    page.insert_text((xs[0] + 8, ys[2] + 35), "GroupA", fontsize=10)
    page.insert_text((xs[1] + 8, ys[3] + 20), "55,000.00", fontsize=10)
    page.insert_text((xs[2] + 8, ys[3] + 20), "44,000.00", fontsize=10)

    doc.save(str(pdf_path))
    doc.close()

    parsed = await parse_pdf(pdf_path)
    tables = [b for b in parsed.blocks if b.block_type == "table"]
    assert len(tables) == 1

    lines = [ln.strip() for ln in tables[0].content.splitlines() if ln.strip()]
    # 必须保持精确 3 列，无幻影列膨胀
    for ln in lines:
        assert len(ln.strip("|").split("|")) == 3

    # 行 2（独立空单元格）：Col 0 真实合并为 GroupA，但 Col 1/2 严格为空、不抄 Cash 数值
    row_cash = [c.strip() for c in lines[2].strip("|").split("|")]
    row_empty = [c.strip() for c in lines[3].strip("|").split("|")]
    row_merged_bottom = [c.strip() for c in lines[4].strip("|").split("|")]

    assert row_cash == ["Cash", "230,736,071.85", "149,397,653.74"]
    assert row_empty == ["GroupA", "", ""]
    assert row_merged_bottom == ["GroupA", "55,000.00", "44,000.00"]


@pytest.mark.asyncio
async def test_wrapped_numeric_cell_and_cross_page_continuation_header(tmp_path: Path) -> None:
    # 1. 单元格折行清洗正反例测试
    assert sanitize_md_cell("2,464\n,511,\n024.6\n9") == "2,464,511,024.69"
    assert sanitize_md_cell("1,56\n7,19\n5,66\n4.71") == "1,567,195,664.71"
    assert sanitize_md_cell("一、\n上年\n期末\n余额") == "一、上年期末余额"
    # 反例防呆：英文短语、非逗号小数年份、独立句末换行不粘连
    assert sanitize_md_cell("Hello\nWorld") == "Hello World"
    assert sanitize_md_cell("2024\n2025") == "2024 2025"
    assert sanitize_md_cell("第一条约定。\n第二条约定。") == "第一条约定。 第二条约定。"

    # 2. 构造 2 页跨页无表头续表 PDF（含窄列折行数字）
    pdf_path = tmp_path / "continuation_table.pdf"
    doc = fitz.open()
    xs = [50.0, 210.0, 370.0, 530.0]

    def draw_grid(page: fitz.Page, ys: list[float]) -> None:
        sh = page.new_shape()
        for y in ys:
            sh.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            sh.draw_line((x, ys[0]), (x, ys[-1]))
        sh.finish(color=(0, 0, 0), width=1.0)
        sh.commit()

    # Page 1: 表格在页尾，带完整表头
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((50, 650), "Balance Sheet Overview", fontsize=12)
    ys1 = [680.0, 710.0, 740.0]
    draw_grid(p1, ys1)
    p1.insert_text((xs[0] + 8, ys1[0] + 20), "Account", fontsize=10)
    p1.insert_text((xs[1] + 8, ys1[0] + 20), "Ending", fontsize=10)
    p1.insert_text((xs[2] + 8, ys1[0] + 20), "Beginning", fontsize=10)
    p1.insert_text((xs[0] + 8, ys1[1] + 20), "Cash", fontsize=10)
    p1.insert_text((xs[1] + 8, ys1[1] + 20), "230,736,071.85", fontsize=10)
    p1.insert_text((xs[2] + 8, ys1[1] + 20), "149,397,653.74", fontsize=10)

    # Page 2: 页首直接为无表头续表（第 0 行为空白余额行，第 1 行为折行金额）
    p2 = doc.new_page(width=595, height=842)
    ys2 = [80.0, 110.0, 175.0]
    draw_grid(p2, ys2)
    p2.insert_text((xs[0] + 8, ys2[0] + 20), "Lendings", fontsize=10)
    p2.insert_text((xs[0] + 8, ys2[1] + 20), "Revenue", fontsize=10)
    # 模拟窄列折行金额
    p2.insert_text((xs[1] + 8, ys2[1] + 15), "2,464", fontsize=10)
    p2.insert_text((xs[1] + 8, ys2[1] + 30), ",511,", fontsize=10)
    p2.insert_text((xs[1] + 8, ys2[1] + 45), "024.6", fontsize=10)
    p2.insert_text((xs[1] + 8, ys2[1] + 60), "9", fontsize=10)
    p2.insert_text((xs[2] + 8, ys2[1] + 20), "1,875,775,850.73", fontsize=10)

    doc.save(str(pdf_path))
    doc.close()

    parsed = await parse_pdf(pdf_path)
    p2_tables = [b for b in parsed.blocks if b.page_num == 2 and b.block_type == "table"]
    assert len(p2_tables) == 1
    lines = p2_tables[0].content.splitlines()
    # 续表必须继承 P1 表头，而非把 Lendings 当表头
    assert lines[0] == "| Account | Ending | Beginning |"
    assert "Lendings" in lines[2]
    # 窄列折行数字必须无缝拼接为完整金额
    assert "2,464,511,024.69" in p2_tables[0].content


@pytest.mark.asyncio
async def test_multipage_header_footer_filtered_and_short_doc_untouched(tmp_path: Path) -> None:
    # 1. 4 页文档：顶部重复页眉 + 底部孤立页码应全部过滤，主体正文完整保留
    long_pdf = tmp_path / "four_pages.pdf"
    doc = fitz.open()
    for pno in range(1, 5):
        page = doc.new_page(width=595, height=842)
        # 顶部窄带 (y1 < 0.08 -> y < 67)
        page.insert_text((280, 42), "Demo Corp 2024 Annual Report Header", fontsize=9)
        # 主体区 (0.08 <= y <= 0.92)
        page.insert_text(
            (50, 200),
            f"Body paragraph on page {pno}: important contract obligation details here.",
            fontsize=11,
        )
        # 底部窄带 (y0 > 0.92 -> y > 775)
        page.insert_text((500, 800), str(pno), fontsize=9)
    doc.save(str(long_pdf))
    doc.close()

    parsed_long = await parse_pdf(long_pdf)
    all_text_long = "\n".join(b.content for b in parsed_long.blocks)
    assert "Demo Corp 2024 Annual Report Header" not in all_text_long
    for pno in range(1, 5):
        assert f"Body paragraph on page {pno}" in all_text_long
    # 确认没有孤立页码块
    assert not any(b.content.strip().isdigit() for b in parsed_long.blocks)

    # 2. 2 页短文档：顶部即使重复也不触发高频页眉误删
    short_pdf = tmp_path / "two_pages.pdf"
    doc2 = fitz.open()
    for pno in range(1, 3):
        page = doc2.new_page(width=595, height=842)
        page.insert_text((50, 42), "Short Contract Top Title", fontsize=11)
        page.insert_text((50, 200), f"Short contract clause {pno} content.", fontsize=11)
    doc2.save(str(short_pdf))
    doc2.close()

    parsed_short = await parse_pdf(short_pdf)
    all_text_short = "\n".join(b.content for b in parsed_short.blocks)
    assert all_text_short.count("Short Contract Top Title") == 2
    assert "Short contract clause 1" in all_text_short
    assert "Short contract clause 2" in all_text_short


def test_cell_line_joining_separates_stacked_numbers_and_strips_control_chars() -> None:
    """多行独立完整数值严禁粘连，同时保留窄列折断单数值拼接与 NUL 控制字符清理。"""
    from app.services.ingestion.pdf_parser import _split_aligned_stacked_rows

    # 1. 多行堆叠的独立格式化数值必须以空格分隔，严禁粘连为 192,86995,860...
    stacked = "192,869\n95,860\n36,242\n58,174\n2,593"
    assert sanitize_md_cell(stacked) == "192,869 95,860 36,242 58,174 2,593"
    assert sanitize_md_cell("12.34%\n56.78%") == "12.34% 56.78%"
    assert sanitize_md_cell("1,234.56\n7,890.12") == "1,234.56 7,890.12"
    # 2. 窄列折行单数值仍无缝拼接
    assert sanitize_md_cell("2,464\n,511,\n024.6\n9") == "2,464,511,024.69"
    assert sanitize_md_cell("1,56\n7,19\n5,66\n4.71") == "1,567,195,664.71"
    # 3. Office 单元格同步剥离 \x00 等非法控制字符
    assert sanitize_md_cell("项目\x00预算\x07：100\x1f万元") == "项目预算：100万元"
    # 4. PyMuPDF 对齐堆叠多行展开为独立行
    raw_grid = [
        ["科目", "2025年第三季", "2024年第三季"],
        ["收入\n毛利\n期内盈利", "192,869\n108,798\n64,943", "167,193\n88,828\n53,983"],
    ]
    expanded = _split_aligned_stacked_rows(raw_grid)
    assert expanded == [
        ["科目", "2025年第三季", "2024年第三季"],
        ["收入", "192,869", "167,193"],
        ["毛利", "108,798", "88,828"],
        ["期内盈利", "64,943", "53,983"],
    ]


def test_borderless_table_recovers_dropped_left_label_column() -> None:
    """当 PyMuPDF 无竖线表格仅捕获右侧数值列时，按行 y 坐标自动回收左侧科目列并扩展 bbox。"""
    from types import SimpleNamespace

    from app.services.ingestion.pdf_parser import _recover_dropped_left_label_column

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # 左侧科目列（x0=50..160）与右侧数值列（x0=240..500）
    page.insert_text((50, 120), "Revenue", fontsize=10)
    page.insert_text((250, 120), "192,869", fontsize=10)
    page.insert_text((380, 120), "167,193", fontsize=10)
    page.insert_text((50, 150), "Gross Profit", fontsize=10)
    page.insert_text((250, 150), "108,798", fontsize=10)
    page.insert_text((380, 150), "88,828", fontsize=10)

    fake_table = SimpleNamespace(
        rows=[
            SimpleNamespace(bbox=(240.0, 95.0, 500.0, 108.0)),
            SimpleNamespace(bbox=(240.0, 110.0, 500.0, 126.0)),
            SimpleNamespace(bbox=(240.0, 140.0, 500.0, 156.0)),
        ]
    )
    raw_grid = [
        ["2025 Q3", "2024 Q3"],
        ["192,869", "167,193"],
        ["108,798", "88,828"],
    ]
    recovered, eff_tb = _recover_dropped_left_label_column(
        page,
        fake_table,
        raw_grid,
        (240.0, 95.0, 500.0, 156.0),
        f_width=595.0,
        origin_x=0.0,
    )
    doc.close()

    assert len(recovered[1]) == 3
    assert recovered[1][0] == "Revenue"
    assert recovered[1][1] == "192,869"
    assert recovered[2][0] == "Gross Profit"
    assert recovered[2][1] == "108,798"
    assert eff_tb[0] < 100.0
