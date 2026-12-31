"""
PDF 分级解析器：
1. 逐页判定是否为扫描页（有效字符数 + 内嵌图像覆盖占比），仅将扫描页路由至 OCR。
2. 电子页先过滤 Word 纯填充底纹矩形与嵌套伪小表，再由 pdfplumber 提取表格及 table_bboxes，
   仅按物理单元格几何包含关系回填真实合并单元格（严禁对独立空单元格抄数）；再用 PyMuPDF
   提取正文并剔除落入 table_bbox 的行及高频页眉/孤立页码，最后按垂直坐标合并回阅读顺序。
3. 针对跨页无表头续表，在满足严格 4 条件时保守继承上一页末尾表格的表头。
4. 每页解析后显式释放 pdfplumber 缓存控制峰值内存；统一以展示方向归一化 bbox 至 [0.0, 1.0]。

已知边界声明（v1）：
- 当前版本以单栏文档优先保证从上到下的阅读顺序；复杂双栏排版可能出现跨栏错序，属 v1 已知限制。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pdfplumber
import pymupdf as fitz

from app.config import Settings, get_settings
from app.errors import DocumentParseError, NotFoundError
from app.schemas.parsing import BBox, ParsedBlock, ParsedDocument, full_page_bbox, normalize_bbox
from app.services.ingestion.ocr_router import OCRBlockResult, OCRProvider, StubOCRProvider
from app.services.ingestion.office_parser import rows_to_markdown_table, sanitize_md_cell

# 页眉/页脚窄带范围与孤立页码模式
_TOP_MARGIN_Y1_MAX = 0.08
_BOTTOM_MARGIN_Y0_MIN = 0.92
_PAGE_NUMBER_BOTTOM_Y0_MIN = 0.87
_INVISIBLE_TEXT_RENDER_MODE_RE = re.compile(rb"(?:^|[\s\r\n])3\s+Tr(?:$|[\s\r\n])")
_INVISIBLE_OCR_IMAGE_COVERAGE_MIN = 0.70
_PAGE_NUMBER_RE = re.compile(
    r"^(?:[-—–·\s]*\d{1,4}[-—–·\s]*|"
    r"第\s*\d{1,4}\s*页(?:\s*/\s*共\s*\d{1,4}\s*页)?|"
    r"\d{1,4}\s*/\s*\d{1,4})$"
)
# PostgreSQL UTF-8 严禁 NUL(\x00)，一并清理其余非法 ASCII 控制字符（保留 \t、\n、\r）
_ILLEGAL_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def sanitize_control_chars(text: str) -> str:
    """剥离 NUL（\\x00）及非法 ASCII 控制字符（保留 \\t、\\n、\\r），避免 PostgreSQL UTF-8 拒写。"""
    if not text:
        return text
    return _ILLEGAL_CONTROL_CHARS_RE.sub("", text)

# 用于识别新表头而非续表数据行的典型中文表头关键词（不含“合计”等数据汇总行标签）
_TABLE_HEADER_KEYWORDS: tuple[str, ...] = (
    "项目",
    "类别",
    "账龄",
    "科目",
    "名称",
    "序号",
    "期末余额",
    "期初余额",
    "本期发生额",
    "上期发生额",
    "合同分类",
    "分部",
    "指标",
    "期间",
    "单位",
)

_PDFPLUMBER_TABLE_SETTINGS: dict[str, int] = {
    "snap_tolerance": 3,
    "join_tolerance": 3,
}

_BORDERLESS_TABLE_SETTINGS: dict[str, str | int] = {
    "vertical_strategy": "text",
    "horizontal_strategy": "lines",
    "snap_tolerance": 3,
    "join_tolerance": 3,
    "intersection_y_tolerance": 8,
}

_STROKE_CHAR_DEDUPE_TOLERANCE = 0.8
_FINANCIAL_TABLE_ANCHOR_RE = re.compile(
    r"(?:(?:货币|貨幣|金额|金額|计量|計量)?[单單]位\s*[:：]"
    r"|人民币\s*(?:百万元|万元|千元|亿元|元)"
    r"|人民幣\s*(?:百萬元|萬元|千元|億元|元)"
    r"|营业收入|營業收入|净利润|淨利潤|主要会计数据|主要會計數據"
    r"|项目|項目)"
)
_NUMERIC_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])\d[\d,]*(?:\.\d+)?%?")
_TOC_DOT_LEADER_RE = re.compile(r"[.·…]{6,}")


def dedupe_overlapping_char_records(
    chars: list[tuple[str, float, float]],
    *,
    tolerance: float = _STROKE_CHAR_DEDUPE_TOLERANCE,
) -> list[tuple[str, float, float]]:
    """
    基于字符坐标去重 PDF 描边伪加粗产生的同坐标重影字符（如 期期次次 -> 期次）：
    仅当同一字符与已保留同类字符的 |dx| < tolerance 且 |dy| < tolerance（默认 0.8 pt）时剔除；
    正常连续重复字（如 1000、2024、年年）因水平字距显著大于 0.8 pt，100% 完整保留。
    """
    seen_buckets: dict[tuple[str, int], list[tuple[float, float]]] = {}
    kept: list[tuple[str, float, float]] = []
    bucket_size = max(tolerance * 2.0, 1.0)

    for text, x0, top in chars:
        if not text or not text.strip():
            kept.append((text, x0, top))
            continue

        b_y = int(math.floor(top / bucket_size))
        is_dup = False
        for dy in (-1, 0, 1):
            for sx, sy in seen_buckets.get((text, b_y + dy), ()):
                if abs(x0 - sx) < tolerance and abs(top - sy) < tolerance:
                    is_dup = True
                    break
            if is_dup:
                break
        if is_dup:
            continue

        seen_buckets.setdefault((text, b_y), []).append((x0, top))
        kept.append((text, x0, top))

    return kept


def _make_electronic_page_object_filter(
    *,
    tolerance: float = _STROKE_CHAR_DEDUPE_TOLERANCE,
):
    """
    构造单页 pdfplumber 对象过滤器：
    1. 过滤 Word/WPS 纯填充底纹矩形（_keep_non_shading_objects）；
    2. 对同页坐标重合（|dx| < 0.8pt 且 |dy| < 0.8pt）的描边伪加粗重影字符执行去重。
    """
    seen_buckets: dict[tuple[str, int], list[tuple[float, float]]] = {}
    bucket_size = max(tolerance * 2.0, 1.0)

    def _keep_object(obj: dict) -> bool:
        if not _keep_non_shading_objects(obj):
            return False
        if obj.get("object_type") == "char":
            text = str(obj.get("text") or "")
            if text.strip():
                x0 = float(obj["x0"])
                top = float(obj["top"])
                b_y = int(math.floor(top / bucket_size))
                for dy in (-1, 0, 1):
                    for sx, sy in seen_buckets.get((text, b_y + dy), ()):
                        if abs(x0 - sx) < tolerance and abs(top - sy) < tolerance:
                            return False
                seen_buckets.setdefault((text, b_y), []).append((x0, top))
        return True

    return _keep_object


def _fitz_span_text(span: dict) -> str:
    """兼容 PyMuPDF dict（span['text']）与 rawdict（span['chars']）提取 span 原始文本。"""
    if "text" in span:
        return str(span.get("text") or "")
    chars = span.get("chars") or ()
    return "".join(str(ch.get("c") or "") for ch in chars)


def _has_overlapping_spans(
    spans: list[dict],
    *,
    tolerance: float = _STROKE_CHAR_DEDUPE_TOLERANCE,
) -> bool:
    """检测行内是否存在同坐标重叠 span（|dx| < tolerance 且 |dy| < tolerance）。"""
    coords: list[tuple[float, float]] = []
    for span in spans:
        sb = span.get("bbox")
        if not sb or len(sb) != 4:
            continue
        sx0, sy0 = float(sb[0]), float(sb[1])
        for px, py in coords:
            if abs(sx0 - px) < tolerance and abs(sy0 - py) < tolerance:
                return True
        coords.append((sx0, sy0))
    return False


def _has_overlapping_char_records(
    chars: list[tuple[str, float, float]],
    *,
    tolerance: float = _STROKE_CHAR_DEDUPE_TOLERANCE,
) -> bool:
    """检测字符记录列表中是否存在同坐标重叠非空白字符（|dx| < tolerance 且 |dy| < tolerance）。"""
    seen_buckets: dict[tuple[str, int], list[tuple[float, float]]] = {}
    bucket_size = max(tolerance * 2.0, 1.0)
    for text, x0, top in chars:
        if not text or not text.strip():
            continue
        b_y = int(math.floor(top / bucket_size))
        for dy in (-1, 0, 1):
            for sx, sy in seen_buckets.get((text, b_y + dy), ()):
                if abs(x0 - sx) < tolerance and abs(top - sy) < tolerance:
                    return True
        seen_buckets.setdefault((text, b_y), []).append((x0, top))
    return False


def _extract_deduped_fitz_line_text(fitz_page: fitz.Page, line: dict) -> str:
    """
    提取 PyMuPDF 单行文本，并仅在真实检测到同坐标重叠字符/span（|dx| < 0.8pt 且 |dy| < 0.8pt）
    时触发描边伪加粗重影去重：
    - 严禁依赖文本正则（防 22.3%/100%/800G 及正常中文叠词误触发重排）；
    - 若 line 来自 rawdict，直接基于行内 chars 坐标检测与去重，零裁剪外扩、零相邻行串字；
    - 若 line 来自 dict，仅当检测到重叠 span 时按精确 line bbox（不外扩 ±1.0pt）提取 chars，
      并校验字符垂直中心严格落于 line bbox 内；
    - 行内字符排序仅按纯水平坐标 x0 升序（取消 round(y0/3.0) 分桶，根治中西文字体基线撕裂）。
    """
    spans = line.get("spans") or []
    raw_line_text = "".join(_fitz_span_text(span) for span in spans).strip()
    if not raw_line_text:
        return ""

    has_raw_chars = any("chars" in span for span in spans)
    has_overlap_span = _has_overlapping_spans(spans)

    if has_raw_chars:
        char_records: list[tuple[str, float, float]] = []
        for span in spans:
            for ch in span.get("chars") or ():
                c_text = str(ch.get("c") or "")
                cb = ch.get("bbox")
                if not cb or len(cb) != 4:
                    continue
                char_records.append((c_text, float(cb[0]), float(cb[1])))

        if not char_records:
            return raw_line_text
        if not has_overlap_span and not _has_overlapping_char_records(char_records):
            return raw_line_text

        char_records.sort(key=lambda item: item[1])
        deduped = dedupe_overlapping_char_records(char_records)
        cleaned = "".join(item[0] for item in deduped).strip()
        return cleaned or raw_line_text

    if not has_overlap_span:
        return raw_line_text

    lb = line.get("bbox")
    if not lb or len(lb) != 4:
        return raw_line_text

    ly0, ly1 = float(lb[1]), float(lb[3])
    clip_rect = fitz.Rect(float(lb[0]), ly0, float(lb[2]), ly1)
    rawdict = fitz_page.get_text("rawdict", clip=clip_rect)
    char_records = []
    for blk in rawdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for r_line in blk.get("lines") or []:
            for span in r_line.get("spans") or []:
                for ch in span.get("chars") or []:
                    c_text = str(ch.get("c") or "")
                    cb = ch.get("bbox")
                    if not cb or len(cb) != 4:
                        continue
                    cy = (float(cb[1]) + float(cb[3])) / 2.0
                    if ly0 <= cy <= ly1:
                        char_records.append((c_text, float(cb[0]), float(cb[1])))

    if not char_records or not _has_overlapping_char_records(char_records):
        return raw_line_text

    char_records.sort(key=lambda item: item[1])
    deduped = dedupe_overlapping_char_records(char_records)
    cleaned = "".join(item[0] for item in deduped).strip()
    return cleaned or raw_line_text


def _has_horizontal_rule_lines(plumber_page) -> bool:
    """快速检查页面是否存在至少 2 条有效水平线（宽 >= 40pt、高 <= 3pt），避免无横线页空跑。"""
    h_count = 0
    for ln in getattr(plumber_page, "lines", None) or ():
        width = abs(float(ln["x1"]) - float(ln["x0"]))
        height = abs(float(ln["bottom"]) - float(ln["top"]))
        if width >= 40.0 and height <= 3.0:
            h_count += 1
            if h_count >= 2:
                return True
    for rect in getattr(plumber_page, "rects", None) or ():
        width = abs(float(rect["x1"]) - float(rect["x0"]))
        height = abs(float(rect["bottom"]) - float(rect["top"]))
        if width >= 40.0 and height <= 3.0:
            h_count += 1
            if h_count >= 2:
                return True
    return False


def _has_consecutive_numeric_rows(raw_page_text: str, *, min_rows: int = 3) -> bool:
    """检测页面文本是否存在连续 >= min_rows 行包含多列数字（或财报按列堆叠的连续多数字行）。"""
    lines = [ln.strip() for ln in raw_page_text.splitlines() if ln.strip()]
    consec_multi = 0
    consec_single_amount = 0
    for line in lines:
        nums = _NUMERIC_TOKEN_RE.findall(line)
        if len(nums) >= 2:
            consec_multi += 1
            if consec_multi >= min_rows:
                return True
        else:
            consec_multi = 0

        # 兼容部分无竖线财报经纯文本按列读取时每行 1 个金额/百分比的形态
        if len(nums) == 1 and ("," in nums[0] or "." in nums[0]) and len(line) <= 24:
            consec_single_amount += 1
            if consec_single_amount >= min_rows * 2:
                return True
        else:
            consec_single_amount = 0
    return False


def _should_try_borderless_table_fallback(
    raw_page_text: str,
    *,
    doc_category: str | None,
) -> bool:
    """
    受门控的无竖线三线表回退准入条件（严禁对普通文档/双栏正文/目录全局放开）：
    - 排除明显目录页（大量点状引导线）；
    - 当 doc_category == 'financial_report'（且页内存在数字行），或页面同时命中财务表强锚词
      与连续 >= 3 行多列数字时，才允许尝试单页轻量三线表回退。
    """
    if not raw_page_text or not raw_page_text.strip():
        return False
    if len(_TOC_DOT_LEADER_RE.findall(raw_page_text)) >= 3:
        return False
    if doc_category == "financial_report":
        return bool(_NUMERIC_TOKEN_RE.search(raw_page_text))
    return bool(
        _FINANCIAL_TABLE_ANCHOR_RE.search(raw_page_text)
        and _has_consecutive_numeric_rows(raw_page_text, min_rows=3)
    )


def _is_valid_borderless_table(grid: list[list[str]]) -> bool:
    """校验无竖线三线表回退候选结果：列数 in [2, 12]、至少 2 行、非空占比 >= 0.35 且含数值。"""
    non_empty_rows = [row for row in grid if any(cell.strip() for cell in row)]
    if len(non_empty_rows) < 2:
        return False
    num_cols = max((len(row) for row in non_empty_rows), default=0)
    if num_cols < 2 or num_cols > 12:
        return False
    total_cells = len(non_empty_rows) * num_cols
    non_empty_cells = sum(1 for row in non_empty_rows for cell in row if cell.strip())
    if total_cells <= 0 or (non_empty_cells / total_cells) < 0.35:
        return False
    # 防双栏纯正文被上下横线夹成伪表：表格内必须至少包含 1 个数字单元格
    return any(
        _NUMERIC_TOKEN_RE.search(cell)
        for row in non_empty_rows
        for cell in row
        if cell.strip()
    )


def _split_aligned_stacked_rows(
    raw_grid: list[list[str | None]],
) -> list[list[str]]:
    """
    若 PyMuPDF 无竖线表格回退将多行水平记录压入同一逻辑行（各非空多行列均含相同行数 N >= 2），
    先按行拆分为 N 行独立记录再做单元格清洗，防止多行财务科目与金额堆叠在单单元格内。
    """
    expanded: list[list[str]] = []
    for raw_row in raw_grid:
        if raw_row is None:
            continue
        split_cells: list[list[str]] = []
        multi_counts: set[int] = set()
        for cell in raw_row:
            cleaned = sanitize_control_chars(str(cell or ""))
            lines = [ln.strip() for ln in re.split(r"[\r\n]+", cleaned) if ln.strip()]
            split_cells.append(lines)
            if len(lines) >= 2:
                multi_counts.add(len(lines))

        # 仅当至少 2 列具有完全一致的多行数 N >= 2 且无其他冲突多行数时执行行展开
        if (
            len(multi_counts) == 1
            and sum(1 for lines in split_cells if len(lines) >= 2) >= 2
        ):
            n_sub = next(iter(multi_counts))
            for sub_idx in range(n_sub):
                sub_row: list[str] = []
                for lines in split_cells:
                    if len(lines) == n_sub:
                        sub_row.append(sanitize_md_cell(lines[sub_idx]))
                    elif len(lines) == 1 and sub_idx == 0:
                        sub_row.append(sanitize_md_cell(lines[0]))
                    else:
                        sub_row.append("")
                if any(sub_row):
                    expanded.append(sub_row)
        else:
            row_cells = [
                sanitize_md_cell(sanitize_control_chars(str(cell or "")))
                for cell in raw_row
            ]
            if any(row_cells):
                expanded.append(row_cells)
    return expanded


def _looks_like_numeric_or_blank_cell(cell: str) -> bool:
    stripped = cell.strip()
    if not stripped or stripped in {"-", "—", "–", "/", "N/A", "n/a", "不适用", "不適用"}:
        return True
    cleaned = re.sub(r"[(),，.%％+\-—\s¥￥$€HKUSCNYRMB]+", "", stripped)
    return bool(cleaned) and cleaned.isdigit()


def _recover_dropped_left_label_column(
    fitz_page: fitz.Page,
    table,
    raw_grid: list[list[str | None]],
    tb_raw: tuple[float, float, float, float],
    *,
    f_width: float,
    origin_x: float,
) -> tuple[list[list[str | None]], tuple[float, float, float, float]]:
    """
    修复 PyMuPDF 无竖线表格检测常见缺陷：当仅捕获右侧数值列（左边界明显偏右且首列几乎全为数值）
    而将左侧科目/行标签遗漏在 table.bbox 之外时，按物理行 y 坐标从同页文本行中回收左侧行标签列，
    并同步扩展表格外接框 x0 避免后续正文提取重复输出。
    """
    if not raw_grid or f_width <= 0:
        return raw_grid, tb_raw

    rel_x0 = (float(tb_raw[0]) - origin_x) / f_width
    if rel_x0 < 0.18:
        return raw_grid, tb_raw

    # 检查首列数据行（跳过表头第 0 行）是否几乎全为数值/空白（不含文字科目名）
    data_rows = raw_grid[1:] if len(raw_grid) > 1 else raw_grid
    first_col_vals = [
        sanitize_control_chars(str(r[0] or "")).strip()
        for r in data_rows
        if r and len(r) > 0
    ]
    non_empty_first = [v for v in first_col_vals if v]
    if not non_empty_first:
        return raw_grid, tb_raw
    numeric_ratio = sum(
        1 for v in non_empty_first if _looks_like_numeric_or_blank_cell(v)
    ) / len(non_empty_first)
    if numeric_ratio < 0.70:
        return raw_grid, tb_raw

    rows_obj = getattr(table, "rows", None) or []
    if len(rows_obj) != len(raw_grid):
        return raw_grid, tb_raw

    row_y_ranges: list[tuple[float, float]] = []
    for r_obj in rows_obj:
        rb = getattr(r_obj, "bbox", None)
        if not rb or len(rb) != 4:
            return raw_grid, tb_raw
        row_y_ranges.append((float(rb[1]), float(rb[3])))

    text_dict = fitz_page.get_text("rawdict") or {}
    left_lines: list[tuple[float, float, float, str]] = []
    for blk in text_dict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or []:
            lb = line.get("bbox")
            if not lb or len(lb) != 4:
                continue
            lx0, ly0, lx1, ly1 = float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3])
            if lx1 > float(tb_raw[0]) + 6.0:
                continue
            if ly1 < float(tb_raw[1]) - 4.0 or ly0 > float(tb_raw[3]) + 4.0:
                continue
            text = sanitize_control_chars(
                _extract_deduped_fitz_line_text(fitz_page, line)
            ).strip()
            if not text or _looks_like_numeric_or_blank_cell(text):
                continue
            left_lines.append((lx0, (ly0 + ly1) / 2.0, ly1 - ly0, text))

    if len(left_lines) < 2:
        return raw_grid, tb_raw

    left_lines.sort(key=lambda item: (item[1], item[0]))
    row_labels: list[list[str]] = [[] for _ in range(len(raw_grid))]
    used_x0: list[float] = []

    for lx0, lcy, _lh, text in left_lines:
        matched_idx: int | None = None
        best_dist = float("inf")
        for idx, (ry0, ry1) in enumerate(row_y_ranges):
            if ry0 - 3.0 <= lcy <= ry1 + 3.0:
                dist = abs(lcy - (ry0 + ry1) / 2.0)
                if dist < best_dist:
                    best_dist = dist
                    matched_idx = idx
        if matched_idx is not None:
            row_labels[matched_idx].append(text)
            used_x0.append(lx0)

    matched_rows = sum(1 for lbls in row_labels if lbls)
    if matched_rows < 2:
        return raw_grid, tb_raw

    augmented: list[list[str | None]] = []
    for idx, row in enumerate(raw_grid):
        lbl = "\n".join(row_labels[idx]) if row_labels[idx] else ""
        augmented.append([lbl, *list(row)])
    new_x0 = min(float(tb_raw[0]), min(used_x0))
    return augmented, (new_x0, float(tb_raw[1]), float(tb_raw[2]), float(tb_raw[3]))


def _extract_fitz_borderless_tables(
    fitz_page: fitz.Page,
    page_num: int,
) -> list[_ExtractedTable]:
    """
    面向无任何矢量线条/矩形的纯文本对齐财报表格（如部分港股繁体季报/年报公告）的受门控回退：
    调用 PyMuPDF `find_tables()` 检测对齐表格，自动回收被截断的左侧科目列并展开对齐多行记录，
    再经 `_is_valid_borderless_table` 严格过滤，仅保留合法数值表并归一化 bbox 至展示页面坐标系。
    """
    rect = fitz_page.rect
    f_width = float(rect.width)
    f_height = float(rect.height)
    if f_width <= 0 or f_height <= 0:
        return []
    origin_x = float(rect.x0)
    origin_y = float(rect.y0)

    try:
        finder = fitz_page.find_tables()
    except Exception:
        return []

    results: list[_ExtractedTable] = []
    for table in getattr(finder, "tables", None) or ():
        tb_raw = getattr(table, "bbox", None)
        if not tb_raw or len(tb_raw) != 4:
            continue
        try:
            raw_grid = table.extract() or []
        except Exception:
            continue
        recovered_grid, eff_tb = _recover_dropped_left_label_column(
            fitz_page,
            table,
            raw_grid,
            (float(tb_raw[0]), float(tb_raw[1]), float(tb_raw[2]), float(tb_raw[3])),
            f_width=f_width,
            origin_x=origin_x,
        )
        norm_tb = normalize_bbox(
            page_num,
            eff_tb[0],
            eff_tb[1],
            eff_tb[2],
            eff_tb[3],
            f_width,
            f_height,
            origin_x=origin_x,
            origin_y=origin_y,
        )
        if norm_tb is None:
            continue
        non_empty_rows = _split_aligned_stacked_rows(recovered_grid)
        if not _is_valid_borderless_table(non_empty_rows):
            continue
        results.append(_ExtractedTable(bbox=norm_tb, grid=non_empty_rows))
    return results


@dataclass
class _ExtractedTable:
    bbox: BBox
    grid: list[list[str]]


def _rect_union_area(rects: list[tuple[float, float, float, float]]) -> float:
    """使用扫描线计算多个轴对齐矩形的精确并集面积，避免重叠图像被重复统计。"""
    valid = [(x0, y0, x1, y1) for x0, y0, x1, y1 in rects if x1 > x0 and y1 > y0]
    if not valid:
        return 0.0

    xs = sorted({r[0] for r in valid} | {r[2] for r in valid})
    total_area = 0.0
    for i in range(len(xs) - 1):
        lx, rx = xs[i], xs[i + 1]
        width = rx - lx
        if width <= 0:
            continue
        intervals = sorted(
            (y0, y1) for x0, y0, x1, y1 in valid if x0 <= lx and x1 >= rx
        )
        if not intervals:
            continue
        merged_y = 0.0
        cur_start, cur_end = intervals[0]
        for y0, y1 in intervals[1:]:
            if y0 <= cur_end:
                cur_end = max(cur_end, y1)
            else:
                merged_y += cur_end - cur_start
                cur_start, cur_end = y0, y1
        merged_y += cur_end - cur_start
        total_area += width * merged_y
    return total_area


def _compute_image_coverage_ratio(page: fitz.Page) -> float:
    page_rect = page.rect
    page_area = float(page_rect.width * page_rect.height)
    if page_area <= 0:
        return 0.0

    clipped: list[tuple[float, float, float, float]] = []
    for info in page.get_image_info(xrefs=True):
        bbox = info.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x0 = max(float(page_rect.x0), float(bbox[0]))
        y0 = max(float(page_rect.y0), float(bbox[1]))
        x1 = min(float(page_rect.x1), float(bbox[2]))
        y1 = min(float(page_rect.y1), float(bbox[3]))
        if x1 > x0 and y1 > y0:
            clipped.append((x0, y0, x1, y1))

    if not clipped:
        for img in page.get_images(full=True):
            xref = img[0]
            for rect in page.get_image_rects(xref):
                x0 = max(float(page_rect.x0), float(rect.x0))
                y0 = max(float(page_rect.y0), float(rect.y0))
                x1 = min(float(page_rect.x1), float(rect.x1))
                y1 = min(float(page_rect.y1), float(rect.y1))
                if x1 > x0 and y1 > y0:
                    clipped.append((x0, y0, x1, y1))

    union_area = _rect_union_area(clipped)
    return max(0.0, min(1.0, union_area / page_area))


def _keep_non_shading_objects(obj: dict) -> bool:
    """
    过滤 Word / WPS / 浏览器导出的纯填充底纹图形（rect/curve 且 stroke=False、宽高均 > 2.5pt），
    同时保留所有有描边边框（stroke=True）以及用极细填充条绘制的真实表格边框线。
    """
    if obj.get("object_type") in {"rect", "curve"}:
        width = abs(float(obj["x1"]) - float(obj["x0"]))
        height = abs(float(obj["bottom"]) - float(obj["top"]))
        if not obj.get("stroke") and width > 2.5 and height > 2.5:
            return False
    return True


def _bbox_area(box: BBox) -> float:
    return max(0.0, (box.x1 - box.x0) * (box.y1 - box.y0))


def _bbox_intersection_area(a: BBox, b: BBox) -> float:
    ix0 = max(a.x0, b.x0)
    iy0 = max(a.y0, b.y0)
    ix1 = min(a.x1, b.x1)
    iy1 = min(a.y1, b.y1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return (ix1 - ix0) * (iy1 - iy0)


def _filter_nested_tables(tables: list[_ExtractedTable]) -> list[_ExtractedTable]:
    """剔除几乎完全被同页更大表格包含（覆盖率 > 85%）的嵌套伪小表。"""
    if len(tables) <= 1:
        return tables

    kept: list[_ExtractedTable] = []
    for idx, candidate in enumerate(tables):
        cand_area = _bbox_area(candidate.bbox)
        is_nested = False
        if cand_area > 0:
            for other_idx, other in enumerate(tables):
                if idx == other_idx:
                    continue
                other_area = _bbox_area(other.bbox)
                if other_area <= cand_area:
                    continue
                coverage = _bbox_intersection_area(candidate.bbox, other.bbox) / cand_area
                if coverage > 0.85:
                    is_nested = True
                    break
        if not is_nested:
            kept.append(candidate)
    return kept


def _resolve_pdfplumber_table_grid(table) -> list[list[str]]:
    """
    提取 pdfplumber 表格并仅按物理单元格几何包含关系回填真实合并单元格，
    严禁对独立空单元格进行无几何依据的向左/向下抄数。
    """
    raw_grid = table.extract() or []
    if not raw_grid:
        return []

    num_rows = len(raw_grid)
    num_cols = max((len(r) for r in raw_grid), default=0)
    if num_cols == 0:
        return []

    padded_raw: list[list[str | None]] = [
        list(r) + [None] * (num_cols - len(r)) for r in raw_grid
    ]

    rows_obj = getattr(table, "rows", None) or []
    cell_origin_info: dict[tuple[float, float, float, float], tuple[str, int, int]] = {}
    row_y_bounds: list[tuple[float, float] | None] = []
    col_x_bounds: list[tuple[float, float] | None] = [None] * num_cols

    for r_idx in range(min(num_rows, len(rows_obj))):
        row_cells = rows_obj[r_idx].cells
        valid_cells = [c for c in row_cells if c is not None]
        if valid_cells:
            # 取本行高度最小的物理单元格作为单行 y 边界，避免被跨行合并大格拉长
            shortest = min(valid_cells, key=lambda c: c[3] - c[1])
            row_y_bounds.append((shortest[1], shortest[3]))
        else:
            row_y_bounds.append(None)

        for c_idx in range(min(num_cols, len(row_cells))):
            cell_box = row_cells[c_idx]
            if cell_box is not None:
                text = sanitize_md_cell(padded_raw[r_idx][c_idx])
                if cell_box not in cell_origin_info:
                    cell_origin_info[cell_box] = (text, r_idx, c_idx)
                existing_x = col_x_bounds[c_idx]
                if existing_x is None or (cell_box[2] - cell_box[0]) < (
                    existing_x[1] - existing_x[0]
                ):
                    col_x_bounds[c_idx] = (cell_box[0], cell_box[2])

    resolved: list[list[str]] = [[""] * num_cols for _ in range(num_rows)]
    for r_idx in range(num_rows):
        for c_idx in range(num_cols):
            val = padded_raw[r_idx][c_idx]
            if val is not None:
                resolved[r_idx][c_idx] = sanitize_md_cell(val)
                continue

            # val is None：仅当物理单元格几何框真实覆盖目标网格中心点时才回填合并值。
            # 数据行（r_idx >= 1）的纯横向跨列合并格（origin_row == r_idx, c_idx > origin_col）
            # 仅保留首列文案，后续横向延伸子列置空，避免担保/衍生品宽表同行文案重复污染；
            # 第 0 行多级父表头与纵向跨行合并（origin_row < r_idx）保持回填以维持语义对齐。
            filled = ""
            if (
                r_idx < len(row_y_bounds)
                and row_y_bounds[r_idx] is not None
                and col_x_bounds[c_idx] is not None
            ):
                ry0, ry1 = row_y_bounds[r_idx]  # type: ignore[misc]
                cx0, cx1 = col_x_bounds[c_idx]  # type: ignore[misc]
                mid_x = (cx0 + cx1) / 2.0
                mid_y = (ry0 + ry1) / 2.0
                for box, (origin_txt, origin_r, origin_c) in cell_origin_info.items():
                    if (
                        box[0] - 1.0 <= mid_x <= box[2] + 1.0
                        and box[1] - 1.0 <= mid_y <= box[3] + 1.0
                        and origin_txt
                    ):
                        if (
                            r_idx >= 1
                            and origin_r == r_idx
                            and c_idx > origin_c
                            and (
                                c_idx >= origin_c + 2
                                or len(origin_txt) >= 16
                                or any(ch.isdigit() for ch in origin_txt)
                            )
                        ):
                            filled = ""
                        else:
                            filled = origin_txt
                        break

            resolved[r_idx][c_idx] = filled

    return resolved


def _point_in_any_bbox(
    cx: float,
    cy: float,
    bboxes: list[BBox],
    eps: float = 0.002,
) -> bool:
    for box in bboxes:
        if (box.x0 - eps) <= cx <= (box.x1 + eps) and (box.y0 - eps) <= cy <= (box.y1 + eps):
            return True
    return False


def _normalize_margin_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _detect_repeated_margin_lines(fitz_doc: fitz.Document) -> set[tuple[str, str]]:
    """
    文档级轻量预扫描：仅当总页数 >= 3 时，统计顶部窄带（y1 < 0.08）和底部窄带（y0 > 0.92）
    中在 >= max(3, ceil(30%)) 页重复出现的固定页眉/页脚短文本，防止短文档误删真实标题。
    """
    page_count = fitz_doc.page_count
    if page_count < 3:
        return set()

    min_pages = max(3, math.ceil(page_count * 0.30))
    margin_counts: Counter[tuple[str, str]] = Counter()

    for page_idx in range(page_count):
        page = fitz_doc.load_page(page_idx)
        rect = page.rect
        width = float(rect.width)
        height = float(rect.height)
        if width <= 0 or height <= 0:
            continue
        oy = float(rect.y0)

        seen_on_page: set[tuple[str, str]] = set()
        for blk in (page.get_text("dict").get("blocks") or []):
            if blk.get("type") != 0:
                continue
            for line in blk.get("lines") or []:
                lb = line.get("bbox")
                if not lb or len(lb) != 4:
                    continue
                ny0 = (float(lb[1]) - oy) / height
                ny1 = (float(lb[3]) - oy) / height
                band: str | None = None
                if ny1 < _TOP_MARGIN_Y1_MAX:
                    band = "top"
                elif ny0 > _BOTTOM_MARGIN_Y0_MIN:
                    band = "bottom"
                if band is None:
                    continue
                line_text = "".join(str(s.get("text") or "") for s in (line.get("spans") or []))
                norm = _normalize_margin_text(line_text)
                if norm and len(norm) <= 80:
                    seen_on_page.add((band, norm))

        for item in seen_on_page:
            margin_counts[item] += 1

    return {item for item, cnt in margin_counts.items() if cnt >= min_pages}


def _dedupe_horizontal_header_colspan(grid: list[list[str]]) -> list[list[str]]:
    """
    对表头行（前 1-2 行）执行水平连续重复单元格去重：
    当 cell[j] == cell[j-1] 且非空时仅保留首次出现，消除 colspan 宽表父表头重复噪声
    （如“住宿费标准”×3、“旺季浮动标准”×4）；数据行（含数字的第 2 行及以后）保持原样。
    """
    if not grid:
        return grid
    result = [list(row) for row in grid]
    max_header_rows = min(2, len(result))
    for r_idx in range(max_header_rows):
        orig_row = result[r_idx]
        if r_idx == 1 and any(re.search(r"\d", cell) for cell in orig_row):
            break
        deduped = list(orig_row)
        for j in range(1, len(orig_row)):
            if orig_row[j] and orig_row[j] == orig_row[j - 1]:
                deduped[j] = ""
        result[r_idx] = deduped
    return result


def _looks_like_continuation_data_row(row0: list[str]) -> bool:
    """
    保守判定跨页页首表格第 0 行是否为无表头数据行（而非新表头）：
    1. 不包含典型表头关键字（项目/类别/账龄/科目/名称等）；
    2. 包含数字/金额，或呈现“首列非空、其余列全空”的无余额续表行形态（如 `拆出资金 | |`）。
    """
    non_empty = [c.strip() for c in row0 if c.strip()]
    if not non_empty:
        return False

    joined_row = " ".join(non_empty)
    if any(kw in joined_row for kw in _TABLE_HEADER_KEYWORDS):
        return False

    has_digit = any(re.search(r"\d", cell) for cell in non_empty)
    if has_digit:
        return True

    # 资产负债表等续表首行（如 ['拆出资金', '', '']）：首列为科目名，右侧多列全空
    return len(row0) >= 2 and bool(row0[0].strip()) and all(not c.strip() for c in row0[1:])


def _validate_pdf_file(file_path: Path) -> None:
    if not file_path.exists():
        raise DocumentParseError("PDF 文件不存在")
    if file_path.stat().st_size <= 0:
        raise DocumentParseError("PDF 文件为空（0 字节）")
    with file_path.open("rb") as f:
        header = f.read(5)
    if not header.startswith(b"%PDF-"):
        raise DocumentParseError("文件头无效，不是合法的 PDF 文档")


def _has_invisible_ocr_text_layer(fitz_doc: fitz.Document, fitz_page: fitz.Page) -> bool:
    """
    检测扫描件内嵌隐藏 OCR 文字层（PDF 规范文本渲染模式 `3 Tr`，invisible text）：
    典型扫描软件/政府采购平台生成的带章扫描 PDF 会叠加一层低质量不可见 OCR 文字，
    若仅按字符数阈值放行将跳过多模态 OCR 并引入大面积乱码。
    """
    try:
        content_xrefs = fitz_page.get_contents() or []
        for xref in content_xrefs:
            stream = fitz_doc.xref_stream(xref)
            if stream and _INVISIBLE_TEXT_RENDER_MODE_RE.search(stream):
                return True
    except Exception:
        return False
    return False


def _drain_pending_ocr(
    pending_ocr: dict[concurrent.futures.Future[list[OCRBlockResult]], tuple[int, int]],
    blocks_by_page: list[list[ParsedBlock]],
    *,
    wait_all: bool,
) -> None:
    """回收已完成的 OCR 任务并按原页索引写入 blocks_by_page，异常时取消其余未完成任务。"""
    if not pending_ocr:
        return
    return_when = (
        concurrent.futures.ALL_COMPLETED if wait_all else concurrent.futures.FIRST_COMPLETED
    )
    done, _ = concurrent.futures.wait(list(pending_ocr.keys()), return_when=return_when)
    for fut in done:
        page_idx, page_num = pending_ocr.pop(fut)
        ocr_results = fut.result()
        page_blocks: list[ParsedBlock] = []
        for item in ocr_results:
            text = sanitize_control_chars(item.text).strip()
            if not text:
                continue
            item_bboxes = item.bbox if item.bbox else [full_page_bbox(page_num)]
            page_blocks.append(
                ParsedBlock(
                    block_type="ocr_block",
                    content=text,
                    page_num=page_num,
                    bbox=item_bboxes,
                    ocr_confidence=item.confidence,
                )
            )
        blocks_by_page[page_idx] = page_blocks


def compute_document_is_scanned(total_pages: int, ocr_pages: int) -> bool:
    """
    按 OCR 页占比判定文档级 is_scanned：
    - 满足 ocr_pages / total_pages >= 0.30，或 (ocr_pages >= 3 且占比 >= 0.10) 时判为扫描件；
    - 避免电子年报仅单页封面图走 OCR 即把整份文档误标为 is_scanned=True。
    """
    if total_pages <= 0 or ocr_pages <= 0:
        return False
    ratio = ocr_pages / total_pages
    return ratio >= 0.30 or (ocr_pages >= 3 and ratio >= 0.10)


def _parse_pdf_in_worker(
    file_path: Path,
    *,
    cfg: Settings,
    provider: OCRProvider,
    loop: asyncio.AbstractEventLoop,
    doc_category: str | None = None,
) -> ParsedDocument:
    """在独立工作线程内执行全部 PyMuPDF / pdfplumber 同步解析，绝不阻塞主事件循环。"""
    _validate_pdf_file(file_path)

    try:
        fitz_doc = fitz.open(str(file_path))
    except Exception as exc:
        raise DocumentParseError("PDF 文件已损坏或无法解析") from exc

    try:
        if fitz_doc.is_encrypted or fitz_doc.needs_pass:
            raise DocumentParseError("暂不支持加密 PDF 文档，请先解除密码保护")
        if fitz_doc.page_count <= 0:
            raise DocumentParseError("PDF 文档不包含有效页面")

        repeated_margins = _detect_repeated_margin_lines(fitz_doc)

        try:
            plumber_doc = pdfplumber.open(str(file_path))
        except Exception as exc:
            raise DocumentParseError("PDF 表格解析引擎无法打开该文档") from exc

        page_count = fitz_doc.page_count
        blocks_by_page: list[list[ParsedBlock]] = [[] for _ in range(page_count)]
        pending_ocr: dict[
            concurrent.futures.Future[list[OCRBlockResult]], tuple[int, int]
        ] = {}
        ocr_concurrency = max(1, int(cfg.ocr_max_concurrency))
        ocr_pages = 0
        # 追踪上一页最后一个块是否为表格及其表头行（用于保守跨页无表头续表继承）
        prev_page_last_table_header: list[str] | None = None

        try:
            for page_idx in range(page_count):
                page_num = page_idx + 1
                fitz_page = fitz_doc.load_page(page_idx)
                plumber_page = plumber_doc.pages[page_idx]

                try:
                    raw_text = sanitize_control_chars(fitz_page.get_text("text") or "")
                    effective_chars = len(re.sub(r"\s+", "", raw_text))
                    image_coverage = _compute_image_coverage_ratio(fitz_page)

                    is_invisible_ocr_scan = (
                        image_coverage >= _INVISIBLE_OCR_IMAGE_COVERAGE_MIN
                        and _has_invisible_ocr_text_layer(fitz_doc, fitz_page)
                    )
                    is_page_scanned = (
                        effective_chars < cfg.pdf_scanned_char_threshold
                        and image_coverage >= cfg.pdf_scanned_image_coverage_threshold
                    ) or is_invisible_ocr_scan

                    if is_page_scanned:
                        ocr_pages += 1
                        prev_page_last_table_header = None
                        pix = fitz_page.get_pixmap(dpi=cfg.pdf_render_dpi)
                        png_bytes = pix.tobytes("png")
                        ocr_future = asyncio.run_coroutine_threadsafe(
                            provider.recognize_page(png_bytes, page_num),
                            loop,
                        )
                        pending_ocr[ocr_future] = (page_idx, page_num)
                        if len(pending_ocr) >= ocr_concurrency:
                            _drain_pending_ocr(pending_ocr, blocks_by_page, wait_all=False)
                        continue

                    page_blocks, last_table_header = _parse_electronic_page(
                        fitz_page,
                        plumber_page,
                        page_num,
                        page_count=page_count,
                        repeated_margins=repeated_margins,
                        prev_page_last_table_header=prev_page_last_table_header,
                        raw_page_text=raw_text,
                        doc_category=doc_category,
                    )
                    blocks_by_page[page_idx] = page_blocks
                    prev_page_last_table_header = last_table_header
                finally:
                    # 显式释放单页 pdfplumber 对象缓存，防止长文档峰值内存飙升
                    plumber_page.flush_cache()
                    if hasattr(plumber_page, "close"):
                        plumber_page.close()
                    if (page_idx + 1) % 20 == 0:
                        gc.collect()

            while pending_ocr:
                _drain_pending_ocr(pending_ocr, blocks_by_page, wait_all=True)
        except Exception:
            for fut in pending_ocr:
                fut.cancel()
            raise
        finally:
            plumber_doc.close()

        blocks: list[ParsedBlock] = []
        for page_blks in blocks_by_page:
            for blk in page_blks:
                cleaned_content = sanitize_control_chars(blk.content)
                if cleaned_content != blk.content:
                    blk = blk.model_copy(update={"content": cleaned_content})
                blocks.append(blk)
        return ParsedDocument(
            file_type="pdf",
            page_count=page_count,
            is_scanned=compute_document_is_scanned(page_count, ocr_pages),
            blocks=blocks,
        )
    finally:
        fitz_doc.close()


async def parse_pdf(
    file_path: Path,
    *,
    ocr_provider: OCRProvider | None = None,
    settings: Settings | None = None,
    doc_category: str | None = None,
) -> ParsedDocument:
    """分级解析 PDF：整文档卸载至工作线程执行，逐页扫描判定、去底纹建表与续表表头继承。"""
    cfg = settings or get_settings()
    provider = ocr_provider or StubOCRProvider()
    loop = asyncio.get_running_loop()
    return await asyncio.to_thread(
        _parse_pdf_in_worker,
        file_path,
        cfg=cfg,
        provider=provider,
        loop=loop,
        doc_category=doc_category,
    )


def _parse_electronic_page(
    fitz_page: fitz.Page,
    plumber_page,
    page_num: int,
    *,
    page_count: int,
    repeated_margins: set[tuple[str, str]],
    prev_page_last_table_header: list[str] | None,
    raw_page_text: str = "",
    doc_category: str | None = None,
) -> tuple[list[ParsedBlock], list[str] | None]:
    # 1. 过滤 Word 纯填充底纹矩形与描边伪加粗重影字符后再提取表格与归一化外接框
    p_x0, p_y0, p_x1, p_y1 = plumber_page.bbox
    p_width = float(p_x1 - p_x0)
    p_height = float(p_y1 - p_y0)

    filtered_page = plumber_page.filter(_make_electronic_page_object_filter())
    raw_extracted_tables: list[_ExtractedTable] = []
    try:
        found_tables = (
            filtered_page.find_tables(table_settings=_PDFPLUMBER_TABLE_SETTINGS) or []
        )
        for table in found_tables:
            tb_raw = table.bbox
            norm_tb = normalize_bbox(
                page_num,
                float(tb_raw[0]),
                float(tb_raw[1]),
                float(tb_raw[2]),
                float(tb_raw[3]),
                p_width,
                p_height,
                origin_x=float(p_x0),
                origin_y=float(p_y0),
            )
            if norm_tb is None:
                continue
            grid = _resolve_pdfplumber_table_grid(table)
            non_empty_rows = [r for r in grid if any(cell for cell in r)]
            if not non_empty_rows:
                continue
            raw_extracted_tables.append(_ExtractedTable(bbox=norm_tb, grid=non_empty_rows))

        # 仅当默认有框线表为空且满足严格财务/三线表门控时，尝试单页轻量无竖线三线表回退
        if (
            not raw_extracted_tables
            and _should_try_borderless_table_fallback(
                raw_page_text,
                doc_category=doc_category,
            )
            and _has_horizontal_rule_lines(filtered_page)
        ):
            fallback_tables = (
                filtered_page.find_tables(table_settings=_BORDERLESS_TABLE_SETTINGS) or []
            )
            for table in fallback_tables:
                tb_raw = table.bbox
                norm_tb = normalize_bbox(
                    page_num,
                    float(tb_raw[0]),
                    float(tb_raw[1]),
                    float(tb_raw[2]),
                    float(tb_raw[3]),
                    p_width,
                    p_height,
                    origin_x=float(p_x0),
                    origin_y=float(p_y0),
                )
                if norm_tb is None:
                    continue
                grid = _resolve_pdfplumber_table_grid(table)
                non_empty_rows = [r for r in grid if any(cell for cell in r)]
                if not _is_valid_borderless_table(non_empty_rows):
                    continue
                raw_extracted_tables.append(
                    _ExtractedTable(bbox=norm_tb, grid=non_empty_rows)
                )

        # 二级受门控回退：部分港股/繁体公告财报连水平横线也缺失（lines=0, rects=0），
        # 仅在仍未抽到任何表格且满足同一财务表门控时，回退至 PyMuPDF 对齐表格检测
        if (
            not raw_extracted_tables
            and _should_try_borderless_table_fallback(
                raw_page_text,
                doc_category=doc_category,
            )
        ):
            raw_extracted_tables.extend(_extract_fitz_borderless_tables(fitz_page, page_num))
    finally:
        filtered_page.flush_cache()

    extracted_tables = _filter_nested_tables(raw_extracted_tables)
    table_bboxes = [t.bbox for t in extracted_tables]

    # 2. 提取正文文本块，剔除落入 table_bbox 的行以及高频页眉/页脚与孤立页码
    f_rect = fitz_page.rect
    f_width = float(f_rect.width)
    f_height = float(f_rect.height)
    f_ox = float(f_rect.x0)
    f_oy = float(f_rect.y0)

    text_dict = fitz_page.get_text("rawdict")
    raw_blocks = text_dict.get("blocks") or []

    font_sizes: list[float] = []
    candidate_blocks: list[tuple[str, BBox, float, bool]] = []

    for blk in raw_blocks:
        if blk.get("type") != 0:
            continue
        kept_lines: list[str] = []
        kept_boxes: list[BBox] = []
        block_max_size = 0.0
        block_bold_chars = 0
        block_total_chars = 0

        for line in blk.get("lines") or []:
            lb = line.get("bbox")
            if not lb or len(lb) != 4:
                continue
            norm_lb = normalize_bbox(
                page_num,
                float(lb[0]),
                float(lb[1]),
                float(lb[2]),
                float(lb[3]),
                f_width,
                f_height,
                origin_x=f_ox,
                origin_y=f_oy,
            )
            if norm_lb is None:
                continue

            cx = (norm_lb.x0 + norm_lb.x1) / 2.0
            cy = (norm_lb.y0 + norm_lb.y1) / 2.0
            if _point_in_any_bbox(cx, cy, table_bboxes):
                continue

            raw_line_text = sanitize_control_chars(
                _extract_deduped_fitz_line_text(fitz_page, line)
            )
            if not raw_line_text:
                continue

            # 多页文档（>=3 页）在页眉/页脚窄带内剔除高频重复页眉及孤立页码
            # 公文格式（GB/T 9704）底部页码“— N —”通常位于 y0 ≈ 0.88，单独放宽纯页码检测阈值
            if page_count >= 3:
                norm_margin = _normalize_margin_text(raw_line_text)
                if (
                    norm_lb.y1 < _TOP_MARGIN_Y1_MAX or norm_lb.y0 >= _PAGE_NUMBER_BOTTOM_Y0_MIN
                ) and _PAGE_NUMBER_RE.match(norm_margin):
                    continue
                band: str | None = None
                if norm_lb.y1 < _TOP_MARGIN_Y1_MAX:
                    band = "top"
                elif norm_lb.y0 > _BOTTOM_MARGIN_Y0_MIN:
                    band = "bottom"
                if band is not None and (band, norm_margin) in repeated_margins:
                    continue

            for span in line.get("spans") or []:
                stripped = _fitz_span_text(span).strip()
                if stripped:
                    size = float(span.get("size") or 0.0)
                    if size > 0:
                        font_sizes.append(size)
                        block_max_size = max(block_max_size, size)
                    flags = int(span.get("flags") or 0)
                    font_name = str(span.get("font") or "").lower()
                    is_bold = bool(flags & 16) or ("bold" in font_name) or ("heavy" in font_name)
                    block_total_chars += len(stripped)
                    if is_bold:
                        block_bold_chars += len(stripped)

            kept_lines.append(raw_line_text)
            kept_boxes.append(norm_lb)

        if not kept_lines or not kept_boxes:
            continue

        merged_text = "\n".join(kept_lines).strip()
        if not merged_text:
            continue

        union_box = BBox(
            page=page_num,
            x0=min(b.x0 for b in kept_boxes),
            y0=min(b.y0 for b in kept_boxes),
            x1=max(b.x1 for b in kept_boxes),
            y1=max(b.y1 for b in kept_boxes),
        )
        is_block_bold = block_total_chars > 0 and (block_bold_chars / block_total_chars) >= 0.6
        candidate_blocks.append((merged_text, union_box, block_max_size, is_block_bold))

    median_size = statistics.median(font_sizes) if font_sizes else 11.0
    text_items: list[tuple[float, float, ParsedBlock, list[str] | None]] = []
    for text, box, max_size, is_bold in candidate_blocks:
        single_line_len = len(text.replace("\n", ""))
        looks_like_heading = (
            single_line_len <= 60
            and "\n" not in text
            and not text.endswith(("。", "；", ";"))
            and (
                (max_size >= median_size * 1.18 and is_bold)
                or max_size >= median_size * 1.35
            )
        )
        if looks_like_heading:
            level = 1 if max_size >= median_size * 1.45 else 2
            blk_obj = ParsedBlock(
                block_type="heading",
                content=text,
                page_num=page_num,
                bbox=[box],
                heading_level=level,
            )
        else:
            blk_obj = ParsedBlock(
                block_type="text",
                content=text,
                page_num=page_num,
                bbox=[box],
            )
        text_items.append((box.y0, box.x0, blk_obj, None))

    # 3. 结合阅读顺序处理保守跨页无表头续表继承
    table_items_raw: list[tuple[float, float, _ExtractedTable]] = [
        (t.bbox.y0, t.bbox.x0, t) for t in extracted_tables
    ]
    combined_order: list[tuple[float, float, str, object]] = [
        (y0, x0, "text", blk) for y0, x0, blk, _ in text_items
    ] + [(y0, x0, "table", tbl) for y0, x0, tbl in table_items_raw]
    combined_order.sort(key=lambda item: (item[0], item[1]))

    final_blocks: list[ParsedBlock] = []
    last_table_header: list[str] | None = None

    for idx, (_y0, _x0, kind, payload) in enumerate(combined_order):
        if kind == "text":
            final_blocks.append(payload)  # type: ignore[arg-type]
            last_table_header = None
            continue

        ext_tbl: _ExtractedTable = payload  # type: ignore[assignment]
        grid = ext_tbl.grid
        effective_grid = grid

        # 4 条件同时满足时，才判定为跨页无表头续表并继承上页表头
        if (
            idx == 0
            and prev_page_last_table_header is not None
            and len(grid[0]) == len(prev_page_last_table_header)
            and _looks_like_continuation_data_row(grid[0])
        ):
            effective_grid = [prev_page_last_table_header, *grid]

        effective_grid = _dedupe_horizontal_header_colspan(effective_grid)
        md_table = sanitize_control_chars(rows_to_markdown_table(effective_grid))
        if not md_table:
            last_table_header = None
            continue

        final_blocks.append(
            ParsedBlock(
                block_type="table",
                content=md_table,
                page_num=page_num,
                bbox=[ext_tbl.bbox],
            )
        )
        # 记录本表原始列宽的表头行，供下一页可能的续表继承
        last_table_header = list(effective_grid[0])

    return final_blocks, last_table_header


def render_pdf_page_png(file_path: Path, page_num: int, *, dpi: int = 150) -> bytes:
    """将 PDF 指定页渲染为 PNG 字节流，供坐标叠加核验使用。"""
    _validate_pdf_file(file_path)
    try:
        doc = fitz.open(str(file_path))
    except Exception as exc:
        raise DocumentParseError("PDF 文件已损坏，无法渲染页面") from exc

    try:
        if doc.is_encrypted or doc.needs_pass:
            raise DocumentParseError("暂不支持渲染加密 PDF 页面")
        if page_num < 1 or page_num > doc.page_count:
            raise NotFoundError(
                f"页码超出范围：请求第 {page_num} 页，文档共 {doc.page_count} 页"
            )
        page = doc.load_page(page_num - 1)
        pix = page.get_pixmap(dpi=dpi)
        return pix.tobytes("png")
    finally:
        doc.close()
