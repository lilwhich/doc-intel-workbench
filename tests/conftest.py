from __future__ import annotations

import io
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import docx
import openpyxl
import pymupdf as fitz
import pytest
import pytest_asyncio
from PIL import Image, ImageDraw

from app.config import Settings, get_settings
from app.db.migrate import apply_migrations
from app.db.session import DatabaseManager

_CJK_FONT_CANDIDATES = (
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/simhei.ttf"),
    Path("C:/Windows/Fonts/simsun.ttc"),
)


def _find_cjk_font() -> Path | None:
    for candidate in _CJK_FONT_CANDIDATES:
        if candidate.exists():
            return candidate
    return None


def _insert_text(
    page: fitz.Page,
    point: tuple[float, float],
    text: str,
    *,
    fontsize: float = 11.0,
    font_path: Path | None = None,
) -> None:
    if font_path is not None:
        page.insert_text(
            point,
            text,
            fontsize=fontsize,
            fontname="cjk",
            fontfile=str(font_path),
            color=(0, 0, 0),
        )
    else:
        page.insert_text(point, text, fontsize=fontsize, fontname="helv", color=(0, 0, 0))


def build_complex_table_pdf(output_path: Path) -> Path:
    """
    生成包含正文、合并单元格（跨列 + 跨行）表格和后续段落的真实 PDF，
    用于核验表格不重复提取、合并单元格对齐以及 bbox 坐标准确性。
    """
    font_path = _find_cjk_font()
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    _insert_text(
        page, (50, 70), "第一章 合同核心条款" if font_path else "Chapter 1 Contract Terms",
        fontsize=18, font_path=font_path,
    )
    _insert_text(
        page,
        (50, 105),
        (
            "甲方与乙方于2026年签署本采购服务合同，下列费用明细以本表约定为准。"
            if font_path
            else "Party A and Party B sign this procurement contract as detailed below."
        ),
        fontsize=11,
        font_path=font_path,
    )

    # 绘制带跨列和跨行合并单元格的表格框线（pdfplumber 可精确识别）
    # 4 列: x = [50, 170, 290, 410, 530], 4 行: y = [140, 175, 210, 245, 280]
    # 含 Row 1-2 Col 0 跨行合并、Row 3 Col 1-2 跨列合并
    xs = [50, 170, 290, 410, 530]
    ys = [140, 175, 210, 245, 280]

    shape = page.new_shape()
    # 外框
    shape.draw_rect(fitz.Rect(xs[0], ys[0], xs[-1], ys[-1]))
    # 水平线：
    # y1 (175): 全宽
    shape.draw_line((xs[0], ys[1]), (xs[-1], ys[1]))
    # y2 (210): 从 xs[1] 开始（让 Col 0 在 Row 1 & Row 2 垂直合并）
    shape.draw_line((xs[1], ys[2]), (xs[-1], ys[2]))
    # y3 (245): 全宽
    shape.draw_line((xs[0], ys[3]), (xs[-1], ys[3]))

    # 垂直线：
    # x1 (170): 全高
    shape.draw_line((xs[1], ys[0]), (xs[1], ys[-1]))
    # x2 (290): ys[0] 到 ys[3]（让 Row 3 的 Col 1 & Col 2 水平合并）
    shape.draw_line((xs[2], ys[0]), (xs[2], ys[3]))
    # x3 (410): 全高
    shape.draw_line((xs[3], ys[0]), (xs[3], ys[-1]))
    shape.finish(color=(0, 0, 0), width=1.0)
    shape.commit()

    # 表头 (Row 0)
    headers = ["Category", "Item", "Rate", "Amount"]
    for idx, h in enumerate(headers):
        _insert_text(page, (xs[idx] + 10, ys[0] + 22), h, fontsize=10)

    # Row 1 & Row 2 (Col 0 vertically merged: "CloudSrv")
    _insert_text(page, (xs[0] + 10, ys[1] + 40), "CloudSrv", fontsize=10)
    _insert_text(page, (xs[1] + 10, ys[1] + 22), "Compute", fontsize=10)
    _insert_text(page, (xs[2] + 10, ys[1] + 22), "13%", fontsize=10)
    _insert_text(page, (xs[3] + 10, ys[1] + 22), "987654.32", fontsize=10)

    _insert_text(page, (xs[1] + 10, ys[2] + 22), "Storage", fontsize=10)
    _insert_text(page, (xs[2] + 10, ys[2] + 22), "6%", fontsize=10)
    _insert_text(page, (xs[3] + 10, ys[2] + 22), "123456.78", fontsize=10)

    # Row 3 (Col 1 & Col 2 horizontally merged: "SubtotalNote")
    _insert_text(page, (xs[0] + 10, ys[3] + 22), "Total", fontsize=10)
    _insert_text(page, (xs[1] + 10, ys[3] + 22), "SubtotalNote", fontsize=10)
    _insert_text(page, (xs[3] + 10, ys[3] + 22), "1111111.10", fontsize=10)

    # 表格下方正文段落（用于验证阅读顺序）
    _insert_text(
        page,
        (50, 330),
        (
            "第二章 付款与验收条款：乙方完成交付后30天内由甲方一次性结清尾款。"
            if font_path
            else "Chapter 2 Payment Terms: Final payment due within 30 days after acceptance."
        ),
        fontsize=11,
        font_path=font_path,
    )

    doc.subset_fonts()
    doc.save(str(output_path), garbage=4, deflate=True)
    doc.close()
    return output_path


def build_mixed_scanned_pdf(output_path: Path) -> Path:
    """Page 1 为电子文本页，Page 2 为纯图像扫描页（无文本层）。"""
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text(
        (50, 80),
        (
            "Electronic Page 1: Contract Number HT-2026-0099 "
            "with enough characters to stay electronic."
        ),
        fontsize=12,
    )

    # Page 2: 插入大面积位图，不插入任何文本层
    p2 = doc.new_page(width=595, height=842)
    img = Image.new("RGB", (600, 850), color=(248, 248, 248))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 560, 810], outline=(30, 30, 30), width=3)
    draw.text((80, 120), "SCANNED SIGNATURE PAGE SEAL", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    p2.insert_image(fitz.Rect(20, 20, 575, 822), stream=buf.getvalue())

    doc.subset_fonts()
    doc.save(str(output_path), garbage=4, deflate=True)
    doc.close()
    return output_path


def build_rotated_pdf(output_path: Path) -> Path:
    """生成 90° 旋转页 PDF，验证展示方向 bbox 归一化正确。"""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text(
        (60, 100),
        "Rotated page sample text with sufficient characters for electronic parsing.",
        fontsize=12,
    )
    page.set_rotation(90)
    doc.subset_fonts()
    doc.save(str(output_path), garbage=4, deflate=True)
    doc.close()
    return output_path


def build_encrypted_pdf(output_path: Path) -> Path:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 50), "Confidential Contract Content", fontsize=12)
    doc.save(
        str(output_path),
        encryption=fitz.PDF_ENCRYPT_AES_256,
        owner_pw="owner-secret",
        user_pw="user-secret",
    )
    doc.close()
    return output_path


def build_interleaved_docx(output_path: Path) -> Path:
    document = docx.Document()
    document.add_heading("第一章 项目概况", level=1)
    document.add_paragraph("第一段位于表格之前，用于验证交错顺序。")

    t1 = document.add_table(rows=2, cols=3)
    t1.cell(0, 0).text = "科目"
    t1.cell(0, 1).text = "税率"
    t1.cell(0, 2).text = "金额"
    t1.cell(1, 0).text = "研发服务"
    t1.cell(1, 1).text = "6%"
    t1.cell(1, 2).text = "500000"

    document.add_heading("1.1 补充说明", level=2)
    document.add_paragraph("第二段位于两个表格之间。")

    t2 = document.add_table(rows=2, cols=2)
    t2.cell(0, 0).text = "里程碑"
    t2.cell(0, 1).text = "比例"
    t2.cell(1, 0).text = "验收款"
    t2.cell(1, 1).text = "100%"

    document.add_paragraph("第三段位于最后一个表格之后。")
    document.save(str(output_path))
    return output_path


def build_merged_xlsx(output_path: Path) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "财务指标"
    # 刻意保留第 1 行和第 1 列全空，并在中间插一个空行与空列
    ws["B2"] = "部门"
    ws["C2"] = "指标"
    ws["E2"] = "数值"
    ws["B3"] = "华东区"
    ws.merge_cells("B3:B4")
    ws["C3"] = "营业收入"
    ws["E3"] = 1280000
    ws["C4"] = "净利润"
    ws["E4"] = 320000
    # 第 5 行全空
    ws["B6"] = "合计"
    ws.merge_cells("B6:C6")
    ws["E6"] = 1600000

    ws_empty = wb.create_sheet("空工作表")
    ws_empty["A1"] = None

    ws2 = wb.create_sheet("费用明细")
    ws2["A1"] = "项目"
    ws2["B1"] = "预算"
    ws2["A2"] = "云资源"
    ws2["B2"] = 88000

    wb.save(str(output_path))
    return output_path


def _build_test_db_url(base_url: str, test_db_name: str = "doc_intel_test") -> str:
    raw = base_url.replace("postgresql+asyncpg://", "postgresql://")
    parsed = urlparse(raw)
    replaced = parsed._replace(path=f"/{test_db_name}")
    return "postgresql+asyncpg://" + urlunparse(replaced).removeprefix("postgresql://")


async def _ensure_test_database(base_url: str, test_db_name: str = "doc_intel_test") -> str:
    admin_dsn = base_url.replace("postgresql+asyncpg://", "postgresql://")
    parsed = urlparse(admin_dsn)
    postgres_dsn = urlunparse(parsed._replace(path="/postgres"))
    conn = await asyncpg.connect(postgres_dsn, timeout=5)
    try:
        exists = await conn.fetchval(
            "SELECT 1 FROM pg_database WHERE datname = $1", test_db_name
        )
        if not exists:
            await conn.execute(f'CREATE DATABASE "{test_db_name}"')
    finally:
        await conn.close()
    return _build_test_db_url(base_url, test_db_name)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def pg_test_db_url() -> str:
    settings = get_settings()
    try:
        test_url = await _ensure_test_database(settings.effective_database_url)
        await apply_migrations(test_url, settings.migrations_dir)
    except Exception as exc:
        pytest.fail(
            f"PostgreSQL 16 测试数据库不可用（{exc}）。请确保 PostgreSQL 16 服务已启动。"
        )
    return test_url


@pytest_asyncio.fixture()
async def db_manager(pg_test_db_url: str) -> DatabaseManager:
    settings = Settings(database_url=pg_test_db_url)
    manager = DatabaseManager(settings)
    # 清理上个用例残留数据，保证隔离
    dsn = pg_test_db_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "TRUNCATE TABLE audit_logs, review_queue, cleaning_lineage_logs, "
            "financial_metrics_ledger, contract_ledger, document_chunks, "
            "documents, query_traces RESTART IDENTITY CASCADE"
        )
    finally:
        await conn.close()

    try:
        yield manager
    finally:
        await manager.dispose()
