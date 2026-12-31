from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

import docx
import openpyxl
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from docx.text.paragraph import Paragraph
from openpyxl.utils import range_boundaries

from app.errors import DocumentParseError
from app.schemas.parsing import ParsedBlock, ParsedDocument

ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

_HEADING_STYLE_RE = re.compile(r"^(?:heading|标题)\s*(\d+)$", re.IGNORECASE)
_ILLEGAL_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_NUM_FRAG_LEFT_RE = re.compile(r"^[+-]?[0-9,.]+%?$")
_NUM_FRAG_RIGHT_RE = re.compile(r"^[0-9,.]+%?$")
_VALID_SINGLE_NUMBER_RE = re.compile(
    r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?$"
)
_VALID_NUMBER_PREFIX_RE = re.compile(
    r"^[+-]?(?:\d{1,3}(?:,\d{3})*(?:,\d{0,3})?|\d+)(?:\.\d*)?%?$"
)
_CJK_OR_PUNCT_CHARS = "，、：（）()《》“”‘’—-"


def _strip_illegal_control_chars(text: str) -> str:
    if not text:
        return text
    return _ILLEGAL_CONTROL_CHARS_RE.sub("", text)


def _is_cjk_char(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _join_cell_lines(raw_text: str) -> str:
    """
    智能合并单元格内换行：
    - 窄列硬折断的数值片段（含逗号/小数点/百分号）无缝拼接；
    - 窄列硬折断的中文词内换行无缝拼接；
    - 英文短语、独立句子（以句末标点结尾）或非数值多行保留单个空格。
    """
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in re.split(r"[\r\n]+", raw_text)]
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""
    if len(lines) == 1:
        return lines[0]

    merged = lines[0]
    for nxt in lines[1:]:
        prev_tail = merged[-1]
        nxt_head = nxt[0]

        # 规则 1：窄列折断的数值片段——仅当无缝拼接构成合法单数值（或折行中间前缀，如
        # 2,464 + ,511, -> 2,464,511,、1,56 + 7,19 -> 1,567,19）且非两个独立完整格式化数值时
        # 无缝拼接；严禁将多行独立数值（如 192,869 与 95,860）粘连为 192,86995,860。
        prev_token = merged.rsplit(" ", 1)[-1]
        nxt_token = nxt.split(" ", 1)[0]
        joined_num = prev_token + nxt_token
        prev_is_complete_formatted = bool(
            _VALID_SINGLE_NUMBER_RE.fullmatch(prev_token)
            and any(ch in prev_token for ch in (",", ".", "%"))
        )
        nxt_is_complete_formatted = bool(
            _VALID_SINGLE_NUMBER_RE.fullmatch(nxt_token)
            and any(ch in nxt_token for ch in (",", ".", "%"))
        )
        is_wrapped_number = (
            bool(_NUM_FRAG_LEFT_RE.fullmatch(prev_token))
            and bool(_NUM_FRAG_RIGHT_RE.fullmatch(nxt_token))
            and any(ch in prev_token or ch in nxt_token for ch in (",", ".", "%"))
            and bool(_VALID_NUMBER_PREFIX_RE.fullmatch(joined_num))
            and not (prev_is_complete_formatted and nxt_is_complete_formatted)
        )

        # 规则 2：窄列折断的中文词内换行（句末标点不无缝粘连）
        is_wrapped_cjk = (
            (_is_cjk_char(prev_tail) or prev_tail in _CJK_OR_PUNCT_CHARS)
            and (_is_cjk_char(nxt_head) or nxt_head in _CJK_OR_PUNCT_CHARS)
            and prev_tail not in "。！？；"
            and (_is_cjk_char(prev_tail) or _is_cjk_char(nxt_head))
        )

        if is_wrapped_number or is_wrapped_cjk:
            merged += nxt
        else:
            merged += " " + nxt
    return merged


def sanitize_md_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        text = value.isoformat(sep=" ", timespec="seconds")
    elif isinstance(value, date):
        text = value.isoformat()
    elif isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value)
    text = _strip_illegal_control_chars(text)
    text = _join_cell_lines(text)
    return text.replace("|", "\\|")


def rows_to_markdown_table(rows: list[list[str]]) -> str:
    """将二维字符串矩阵转为列数严格对齐的标准 Markdown 表格。"""
    cleaned_rows = [
        [sanitize_md_cell(cell) for cell in row]
        for row in rows
        if any(sanitize_md_cell(cell) for cell in row)
    ]
    if not cleaned_rows:
        return ""

    col_count = max(len(r) for r in cleaned_rows)
    if col_count == 0:
        return ""

    padded = [r + [""] * (col_count - len(r)) for r in cleaned_rows]

    # 若存在全空列，剔除以保持 Markdown 紧凑清晰
    non_empty_cols = [
        c for c in range(col_count) if any(row[c] != "" for row in padded)
    ]
    if not non_empty_cols:
        return ""

    trimmed = [[row[c] for c in non_empty_cols] for row in padded]
    final_cols = len(non_empty_cols)
    header = trimmed[0]
    separator = ["---"] * final_cols
    body = trimmed[1:]

    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(separator) + " |",
    ]
    for row in body:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _extract_heading_level(style_name: str | None) -> int | None:
    if not style_name:
        return None
    normalized = style_name.strip()
    if normalized.lower() == "title":
        return 1
    match = _HEADING_STYLE_RE.match(normalized)
    if match:
        level = int(match.group(1))
        return max(1, min(6, level))
    return None


def _check_zip_office_file(file_path: Path, label: str) -> None:
    if not file_path.exists():
        raise DocumentParseError(f"{label} 文件不存在")
    size = file_path.stat().st_size
    if size <= 0:
        raise DocumentParseError(f"{label} 文件为空（0 字节）")
    with file_path.open("rb") as f:
        header = f.read(4)
    if not header.startswith(ZIP_MAGICS):
        raise DocumentParseError(f"文件头无效，不是合法的 {label} 文档")


def parse_docx(file_path: Path) -> ParsedDocument:
    """按 XML 真实子节点顺序交替解析 Word 段落与表格。"""
    _check_zip_office_file(file_path, "Word (.docx)")

    try:
        document = docx.Document(str(file_path))
    except (PackageNotFoundError, zipfile.BadZipFile, ValueError, KeyError) as exc:
        raise DocumentParseError("Word (.docx) 文件已损坏或无法解析") from exc
    except Exception as exc:
        raise DocumentParseError("Word (.docx) 解析失败") from exc

    blocks: list[ParsedBlock] = []
    body = document.element.body
    for child in body.iterchildren():
        tag = child.tag
        if tag.endswith("}p"):
            para = Paragraph(child, document)
            text = _strip_illegal_control_chars(para.text).strip()
            if not text:
                continue
            style_name = para.style.name if para.style is not None else None
            heading_level = _extract_heading_level(style_name)
            blocks.append(
                ParsedBlock(
                    block_type="heading" if heading_level is not None else "text",
                    content=text,
                    page_num=1,
                    bbox=[],
                    heading_level=heading_level,
                )
            )
        elif tag.endswith("}tbl"):
            table = Table(child, document)
            matrix: list[list[str]] = []
            for row in table.rows:
                matrix.append([cell.text for cell in row.cells])
            md_table = rows_to_markdown_table(matrix)
            if md_table:
                blocks.append(
                    ParsedBlock(
                        block_type="table",
                        content=md_table,
                        page_num=1,
                        bbox=[],
                    )
                )

    return ParsedDocument(
        file_type="docx",
        page_count=1,
        is_scanned=False,
        blocks=blocks,
    )


def _read_xlsx_merged_ranges(file_path: Path) -> dict[str, list[tuple[int, int, int, int]]]:
    """在不放弃 openpyxl read_only 流式模式的前提下，从 xlsx XML 读取各工作表合并单元格范围。"""
    merged_by_sheet: dict[str, list[tuple[int, int, int, int]]] = {}
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            if "xl/workbook.xml" not in zf.namelist():
                return merged_by_sheet

            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in zf.namelist():
                rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rels_root:
                    if rel.tag.endswith("}Relationship"):
                        rid = rel.attrib.get("Id")
                        target = rel.attrib.get("Target")
                        if rid and target:
                            rels_map[rid] = target

            rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            for elem in wb_root.iter():
                if not elem.tag.endswith("}sheet"):
                    continue
                sheet_name = elem.attrib.get("name")
                rid = elem.attrib.get(rel_ns)
                if not sheet_name or not rid or rid not in rels_map:
                    continue
                target = rels_map[rid].lstrip("/")
                if not target.startswith("xl/"):
                    target = f"xl/{target}"
                if target not in zf.namelist():
                    continue
                sheet_root = ET.fromstring(zf.read(target))
                ranges: list[tuple[int, int, int, int]] = []
                for mc in sheet_root.iter():
                    if mc.tag.endswith("}mergeCell"):
                        ref = mc.attrib.get("ref")
                        if ref:
                            min_col, min_row, max_col, max_row = range_boundaries(ref)
                            ranges.append((min_row, min_col, max_row, max_col))
                merged_by_sheet[sheet_name] = ranges
    except Exception:
        return merged_by_sheet
    return merged_by_sheet


def parse_xlsx(
    file_path: Path,
    *,
    max_rows_per_sheet: int = 2000,
    max_cols_per_sheet: int = 100,
) -> ParsedDocument:
    """以 data_only=True, read_only=True 流式解析 Excel，裁剪全空行列并填充合并单元格。"""
    _check_zip_office_file(file_path, "Excel (.xlsx)")

    merged_map = _read_xlsx_merged_ranges(file_path)
    try:
        wb = openpyxl.load_workbook(str(file_path), data_only=True, read_only=True)
    except (zipfile.BadZipFile, ValueError, KeyError, OSError) as exc:
        raise DocumentParseError("Excel (.xlsx) 文件已损坏或无法解析") from exc
    except Exception as exc:
        raise DocumentParseError("Excel (.xlsx) 解析失败") from exc

    blocks: list[ParsedBlock] = []
    try:
        sheet_names = list(wb.sheetnames)
        for sheet_name in sheet_names:
            ws = wb[sheet_name]
            raw_rows: list[list[Any]] = []
            for row_idx, row in enumerate(
                ws.iter_rows(
                    min_row=1,
                    max_row=max_rows_per_sheet,
                    min_col=1,
                    max_col=max_cols_per_sheet,
                    values_only=True,
                ),
                start=1,
            ):
                if row_idx > max_rows_per_sheet:
                    break
                raw_rows.append(list(row))

            if not raw_rows:
                continue

            max_width = max(len(r) for r in raw_rows)
            if max_width == 0:
                continue

            # 若合并单元格跨度超过已读行/列，按上限补齐矩阵尺寸以便填充
            sheet_merges = merged_map.get(sheet_name, [])
            needed_rows = len(raw_rows)
            needed_cols = max_width
            for min_r, min_c, max_r, max_c in sheet_merges:
                if min_r <= max_rows_per_sheet and min_c <= max_cols_per_sheet:
                    needed_rows = max(needed_rows, min(max_r, max_rows_per_sheet))
                    needed_cols = max(needed_cols, min(max_c, max_cols_per_sheet))

            grid: list[list[Any]] = [
                row + [None] * (needed_cols - len(row)) for row in raw_rows
            ]
            while len(grid) < needed_rows:
                grid.append([None] * needed_cols)

            for min_r, min_c, max_r, max_c in sheet_merges:
                if min_r > len(grid) or min_c > needed_cols:
                    continue
                origin_val = grid[min_r - 1][min_c - 1]
                if origin_val is None:
                    continue
                r_end = min(max_r, len(grid))
                c_end = min(max_c, needed_cols)
                for r in range(min_r - 1, r_end):
                    for c in range(min_c - 1, c_end):
                        if grid[r][c] is None:
                            grid[r][c] = origin_val

            str_grid = [[sanitize_md_cell(cell) for cell in row] for row in grid]
            md_table = rows_to_markdown_table(str_grid)
            if md_table:
                blocks.append(
                    ParsedBlock(
                        block_type="table",
                        content=md_table,
                        page_num=1,
                        bbox=[],
                        section_hint=_strip_illegal_control_chars(sheet_name),
                    )
                )
    finally:
        wb.close()

    return ParsedDocument(
        file_type="xlsx",
        page_count=max(1, len(sheet_names)),
        is_scanned=False,
        blocks=blocks,
    )
