from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from app.config import Settings, get_settings
from app.schemas.parsing import BBox, ChunkDraft, ParsedBlock, ParsedDocument
from app.services.ingestion.pdf_parser import sanitize_control_chars

# 常见中文章节与数字编号标题模式
_HEADING_PATTERNS: list[tuple[int, re.Pattern[str]]] = [
    (1, re.compile(r"^第[一二三四五六七八九十百千0-9]+章(?:[\s：:]+.*)?$")),
    (2, re.compile(r"^第[一二三四五六七八九十百千0-9]+节(?:[\s：:]+.*)?$")),
    (2, re.compile(r"^[一二三四五六七八九十]+、.+")),
    (3, re.compile(r"^第[一二三四五六七八九十百千0-9]+条(?:[\s：:]+.*)?$")),
    (3, re.compile(r"^[（(][一二三四五六七八九十]+[）)].+")),
    (3, re.compile(r"^\d+、[\u4e00-\u9fff].*$")),
    (3, re.compile(r"^\d+\.\d+(?!\.\d)(?:[\s、]+.+|[\u4e00-\u9fff].*)")),
    (4, re.compile(r"^\d+\.\d+\.\d+(?:[\s、]+.+|[\u4e00-\u9fff].*)")),
]

_ARABIC_SUBHEADING_RE = re.compile(r"^\d+、[\u4e00-\u9fff].*$")
_CN_ARTICLE_HEADING_RE = re.compile(
    r"^第[一二三四五六七八九十百千0-9]+条(?:[\s：:]+(.*))?$"
)
_CN_PAREN_HEADING_RE = re.compile(r"^[（(][一二三四五六七八九十]+[）)].+")
_CN_PAREN_DISALLOWED_PUNCT_RE = re.compile(r"[，,。.;；：:？?！!]")
_INLINE_ARTICLE_PUNCT = (
    "，", ",", "。", "；", ";", "：", ":", "、",
    "《", "》", "（", "）", "(", ")", "“", "”",
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；\n])|(?<!\d)(?<=[.!?])\s+")
_MD_SEPARATOR_RE = re.compile(r"^\|\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?$")
_PRE_TABLE_PREFIX_RE = re.compile(
    r"^(?:附?表\s*\d+|附件\s*\d+|(?:货币|貨幣|金额|金額|计量|計量)?[单單]位|（续表|\(续表)"
)
_PRE_TABLE_ANCHOR_STOP_RE = re.compile(r"^(?:附?表|附件)\s*\d+")
_PRE_TABLE_UNIT_LINE_RE = re.compile(
    r"^(?:(?:货币|貨幣|金额|金額|计量|計量)?[单單]位\s*[:：]|(?:币种|幣種)\s*[:：])"
)
_PRE_TABLE_SENTENCE_END = ("。", "！", "!", "？", "?", "；", ";")


def _is_pre_table_short_attr(text: str) -> bool:
    """判断同页紧邻表格前的短文本是否属于表前属性/表名/附件编号/单位声明（<=40字，<=2行）。"""
    cleaned = text.strip()
    if not cleaned or len(cleaned) > 40:
        return False
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if not lines or len(lines) > 2:
        return False
    if len(lines) == 2:
        # 多行短块仅当包含明确单位/币种/表前属性/附件标识且不以句末标点结尾时绑定
        if any(ln.endswith(_PRE_TABLE_SENTENCE_END) for ln in lines):
            return False
        return any(
            ":" in ln or "：" in ln or _PRE_TABLE_PREFIX_RE.match(ln)
            for ln in lines
        )
    single = lines[0]
    if ":" in single or "：" in single:
        return True
    if _PRE_TABLE_PREFIX_RE.match(single):
        return True
    return not single.endswith(_PRE_TABLE_SENTENCE_END)


def _extract_trailing_table_unit_lines(text: str) -> str:
    """从表前多行文本块末尾提取显式表格单位声明（如“单位：千元/币种：人民币”）供紧邻表继承。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    tail = lines[-4:]
    matched = [ln for ln in tail if _PRE_TABLE_UNIT_LINE_RE.match(ln) and len(ln) <= 40]
    if not matched:
        return ""
    if not any("单位" in ln or "單位" in ln for ln in matched):
        return ""
    return "\n".join(matched)


def _parse_md_row_cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def _is_composite_sub_header_row(row: str, prev_header_rows: list[list[str]]) -> bool:
    """
    判定紧接 Markdown 分隔线后的行是否属于多层复合子表头（如武大 P13 3 层表头）：
    1. 行内不含阿拉伯数字（确保数据行绝不被误判为表头）；
    2. 至少包含 2 个非空单元格（避免将“一、经营活动产生的现金流量：”类单列分组行误判为子表头）；
    3. 与前序表头行存在重复主列词（如 序号/地区/项目/部级），或填补了前一行合并父表头的空白列。
    """
    if re.search(r"\d", row):
        return False
    cells = _parse_md_row_cells(row)
    non_empty = [c for c in cells if c]
    if len(non_empty) < 2:
        return False

    prev_non_empty = {c for hr in prev_header_rows for c in hr if c}
    if any(c in prev_non_empty for c in non_empty):
        return True

    last_header = prev_header_rows[-1]
    if len(last_header) == len(cells):
        filled_colspan = any(
            (not last_header[idx]) and bool(cells[idx])
            for idx in range(len(cells))
        )
        if filled_colspan:
            return True

    return False


@dataclass
class _TextUnit:
    text: str
    page_num: int
    bboxes: list[BBox]


def detect_heading_level(block: ParsedBlock) -> int | None:
    text = block.content.strip()
    if not text:
        return None
    if block.block_type == "heading":
        if block.heading_level is not None:
            return block.heading_level
        for level, pattern in _HEADING_PATTERNS:
            if pattern.match(text):
                return level
        return 1

    if block.block_type != "text":
        return None

    # 正文块仅在单行短标题形态下触发章节识别，避免把整段条款首行误判为标题
    if "\n" in text or len(text) > 50 or text.endswith(("。", "；", ";", "！", "!", "？", "?")):
        return None
    if _ARABIC_SUBHEADING_RE.match(text):
        # 阿拉伯数字三级标题（如 `1、合并资产负债表`）加严格长度与标点保护
        if len(text) <= 35 and not text.endswith(("：", ":")):
            return 3
        return None
    for level, pattern in _HEADING_PATTERNS:
        if pattern.match(text):
            # 对公文/制度“第X条 正文首句同行”排版（如 `第一条 为进一步加强...，依据《...`），
            # 仅在独立无标点短标题（条后正文 <= 16 字且无句内标点）时识别为标题，
            # 避免把条款首行剥离进 section_title 导致 content 残缺。
            article_m = _CN_ARTICLE_HEADING_RE.match(text)
            if article_m is not None:
                article_tail = (article_m.group(1) or "").strip()
                if article_tail and (
                    len(article_tail) > 16
                    or any(p in article_tail for p in _INLINE_ARTICLE_PUNCT)
                ):
                    return None
                return level
            # 对中文括弧编号（如 `（一）`/`（二）`/`（四）`）：仅当为独立短行（<= 20 字符）
            # 且不含句内标点（，,。.;；：:？?！!）时才识别为标题，避免长条款污染 section_title
            if _CN_PAREN_HEADING_RE.match(text):
                if len(text) <= 20 and not _CN_PAREN_DISALLOWED_PUNCT_RE.search(text):
                    return level
                return None
            # 对数字子条款（如 3.1 / 4.2 / 5.1）：含句内标点（：/，/；）或超 35 字视为条款正文，
            # 严禁吞入 section_title 导致首行金额/税率/条件从原始 content 中丢失
            if (
                level >= 3
                and re.match(r"^\d+\.\d+", text)
                and (len(text) > 35 or any(p in text for p in ("：", ":", "，", ",", "；", ";")))
            ):
                return None
            return level
    return None


def build_context_prefix(file_name: str, section_title: str, page_num: int) -> str:
    section = section_title.strip() or "正文"
    return f"[文件: {file_name} | 章节: {section} | 页码: P{page_num}]"


def _dedupe_and_sort_bboxes(bboxes: list[BBox]) -> list[BBox]:
    seen: set[tuple[int, float, float, float, float]] = set()
    unique: list[BBox] = []
    for box in bboxes:
        key = (box.page, box.x0, box.y0, box.x1, box.y1)
        if key not in seen:
            seen.add(key)
            unique.append(box)
    unique.sort(key=lambda b: (b.page, b.y0, b.x0))
    return unique


def _split_long_piece_safely(text: str, max_chars: int, min_chars: int) -> list[str]:
    """不含句号等标点的连续超长文本安全兜底切分，保证游标严格递增不死循环。"""
    step_limit = max(1, max_chars)
    search_floor = max(1, min(min_chars, step_limit - 1))
    pieces: list[str] = []
    pos = 0
    total = len(text)
    while pos < total:
        remaining = total - pos
        if remaining <= step_limit:
            tail = text[pos:].strip()
            if tail:
                pieces.append(tail)
            break
        window = text[pos : pos + step_limit]
        # 优先在窗口后半段的逗号、顿号或空白处断开，避免无谓硬截断数字或词组
        cut = -1
        for sep in ("，", ",", "、", " ", "\t"):
            idx = window.rfind(sep, search_floor)
            if idx > cut:
                cut = idx + 1
        if cut <= 0:
            cut = step_limit
        chunk_text = text[pos : pos + cut].strip()
        if chunk_text:
            pieces.append(chunk_text)
        pos += cut
    return pieces


def _split_into_sentences(text: str, max_chars: int, min_chars: int) -> list[str]:
    raw_parts = _SENTENCE_SPLIT_RE.split(text)
    sentences: list[str] = []
    for part in raw_parts:
        cleaned = part.strip()
        if not cleaned:
            continue
        if len(cleaned) <= max_chars:
            sentences.append(cleaned)
        else:
            sentences.extend(_split_long_piece_safely(cleaned, max_chars, min_chars))
    return sentences


def _split_markdown_table(table_md: str, max_chars: int) -> list[str]:
    """完整表格保护：未超限时整表保留；超限时仅按行拆分并每块顶部重复表头与分隔线。"""
    cleaned = table_md.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    lines = [line.rstrip() for line in cleaned.splitlines() if line.strip()]
    if len(lines) <= 2:
        return [cleaned]

    has_md_header = len(lines) >= 2 and bool(_MD_SEPARATOR_RE.match(lines[1].strip()))
    if not has_md_header:
        # 非标准 Markdown 表格兜底按行切分，避免崩溃
        chunks: list[str] = []
        current_lines: list[str] = []
        current_len = 0
        for line in lines:
            add_len = len(line) + (1 if current_lines else 0)
            if current_lines and current_len + add_len > max_chars:
                chunks.append("\n".join(current_lines))
                current_lines = [line]
                current_len = len(line)
            else:
                current_lines.append(line)
                current_len += add_len
        if current_lines:
            chunks.append("\n".join(current_lines))
        return chunks

    header_lines = [lines[0], lines[1]]
    prev_header_rows = [_parse_md_row_cells(lines[0])]
    data_start_idx = 2

    # 向后探测最多 2 行多层复合子表头（如 3 层宽表），保证拆表后任意子块独立召回均具完整列义
    while data_start_idx < min(len(lines) - 1, 4):
        cand_row = lines[data_start_idx]
        if not _is_composite_sub_header_row(cand_row, prev_header_rows):
            break
        candidate_header = "\n".join([*header_lines, cand_row])
        if len(candidate_header) >= int(max_chars * 0.6):
            break
        header_lines.append(cand_row)
        prev_header_rows.append(_parse_md_row_cells(cand_row))
        data_start_idx += 1

    header_block = "\n".join(header_lines)
    data_rows = lines[data_start_idx:]
    if not data_rows:
        return [header_block]

    sub_tables: list[str] = []
    current_rows: list[str] = []
    current_len = len(header_block)

    for row in data_rows:
        candidate_len = current_len + 1 + len(row)
        if current_rows and candidate_len > max_chars:
            sub_tables.append(header_block + "\n" + "\n".join(current_rows))
            current_rows = [row]
            current_len = len(header_block) + 1 + len(row)
        else:
            current_rows.append(row)
            current_len = candidate_len

    if current_rows:
        sub_tables.append(header_block + "\n" + "\n".join(current_rows))

    return sub_tables


def chunk_document(
    parsed_doc: ParsedDocument,
    file_name: str,
    *,
    settings: Settings | None = None,
) -> list[ChunkDraft]:
    """
    结构感知切分器：
    - 标题层级状态机与自动继承
    - 完整表格保护 + 超长表格按行带表头拆分
    - context_prefix 与原始 content 严格分离
    - 同章节短段合并、句子边界切分、句子级 Overlap 与多页 bbox 聚合
    """
    cfg = settings or get_settings()
    target_min = cfg.chunk_target_min_chars
    target_max = max(cfg.chunk_target_max_chars, target_min)
    overlap_chars = min(cfg.chunk_overlap_chars, target_max // 2)
    table_max = cfg.chunk_table_max_chars

    heading_stack: dict[int, str] = {}
    current_section = ""
    text_buffer: list[_TextUnit] = []
    drafts: list[ChunkDraft] = []
    table_group_seq = 0

    def emit_chunk(
        *,
        chunk_type: str,
        content: str,
        section_title: str,
        page_num: int,
        bboxes: list[BBox],
        ocr_confidence: Decimal | None = None,
        table_group_id: str | None = None,
    ) -> None:
        cleaned = content.strip()
        if not cleaned:
            return
        safe_page = max(1, page_num)
        drafts.append(
            ChunkDraft(
                chunk_index=len(drafts),
                section_title=section_title,
                chunk_type=chunk_type,  # type: ignore[arg-type]
                context_prefix=build_context_prefix(file_name, section_title, safe_page),
                content=cleaned,
                page_num=safe_page,
                bbox=_dedupe_and_sort_bboxes(bboxes),
                ocr_confidence=ocr_confidence,
                table_group_id=table_group_id,
            )
        )

    def flush_text_buffer(section_title: str) -> None:
        if not text_buffer:
            return

        sentence_units: list[_TextUnit] = []
        for unit in text_buffer:
            for sent in _split_into_sentences(unit.text, target_max, target_min):
                sentence_units.append(
                    _TextUnit(text=sent, page_num=unit.page_num, bboxes=unit.bboxes)
                )
        text_buffer.clear()

        if not sentence_units:
            return

        grouped: list[list[_TextUnit]] = []
        current_group: list[_TextUnit] = []
        current_len = 0

        for unit in sentence_units:
            # 严格按页封口：不将不同页的正文并入同一切片，杜绝引用页码偏移（PAGE_MISMATCH）
            if current_group and unit.page_num != current_group[-1].page_num:
                grouped.append(current_group)
                current_group = [unit]
                current_len = len(unit.text)
                continue

            sep_len = 1 if current_group else 0
            if current_group and current_len + sep_len + len(unit.text) > target_max:
                grouped.append(current_group)
                # 从上一块末尾提取同页完整句子级 overlap（不超过 overlap_chars 且保证前进）
                overlap_units: list[_TextUnit] = []
                if overlap_chars > 0:
                    acc = 0
                    for prev in reversed(current_group):
                        if prev.page_num != unit.page_num:
                            break
                        add = len(prev.text) + (1 if overlap_units else 0)
                        if acc + add > overlap_chars:
                            break
                        if acc + add + 1 + len(unit.text) > target_max:
                            break
                        overlap_units.insert(0, prev)
                        acc += add
                current_group = overlap_units + [unit]
                current_len = sum(len(u.text) for u in current_group) + max(
                    0, len(current_group) - 1
                )
            else:
                current_group.append(unit)
                current_len += sep_len + len(unit.text)

        if current_group:
            grouped.append(current_group)

        for group in grouped:
            content = "\n".join(u.text for u in group)
            page_num = min(u.page_num for u in group)
            all_bboxes: list[BBox] = []
            for u in group:
                all_bboxes.extend(u.bboxes)
            emit_chunk(
                chunk_type="text",
                content=content,
                section_title=section_title,
                page_num=page_num,
                bboxes=all_bboxes,
            )

    for block in parsed_doc.blocks:
        raw_text = sanitize_control_chars(block.content).strip()
        if not raw_text:
            continue

        # Excel 工作表名等显式章节提示
        if block.section_hint:
            flush_text_buffer(current_section)
            heading_stack.clear()
            heading_stack[1] = sanitize_control_chars(block.section_hint).strip()
            current_section = heading_stack[1]

        heading_level = detect_heading_level(block)
        if heading_level is not None:
            flush_text_buffer(current_section)
            heading_stack[heading_level] = raw_text
            for lvl in list(heading_stack.keys()):
                if lvl > heading_level:
                    del heading_stack[lvl]
            current_section = " / ".join(heading_stack[k] for k in sorted(heading_stack))
            continue

        if block.block_type == "table":
            # 表前短句绑定：仅同页紧邻表前最多 3 条短属性/表名/附件编号/单位声明（累计 <=80 字），
            # 命中“附件N / 附表N”即止，严禁跨页或跨前序附件吞并；
            # 若表前为较长多行文本且末尾含显式单位声明（如“单位：千元”），同步复制单位行给表块。
            bound_units: list[_TextUnit] = []
            bound_chars = 0
            while (
                len(bound_units) < 3
                and text_buffer
                and text_buffer[-1].page_num == block.page_num
                and _is_pre_table_short_attr(text_buffer[-1].text)
            ):
                cand_text = text_buffer[-1].text.strip()
                if bound_units and (bound_chars + len(cand_text) + 1) > 80:
                    break
                popped = text_buffer.pop()
                bound_units.insert(0, popped)
                bound_chars += len(cand_text) + (1 if len(bound_units) > 1 else 0)
                if _PRE_TABLE_ANCHOR_STOP_RE.match(cand_text):
                    break

            pre_table_prefix_parts = [u.text.strip() for u in bound_units if u.text.strip()]
            pre_table_bboxes: list[BBox] = [
                b for u in bound_units for b in u.bboxes if b.page == block.page_num
            ]

            if (
                not any(_extract_trailing_table_unit_lines(p) for p in pre_table_prefix_parts)
                and text_buffer
                and text_buffer[-1].page_num == block.page_num
            ):
                tail_unit = _extract_trailing_table_unit_lines(text_buffer[-1].text)
                if tail_unit:
                    pre_table_prefix_parts.append(tail_unit)

            pre_table_prefix = "\n".join(pre_table_prefix_parts)
            propagated_unit_prefix = _extract_trailing_table_unit_lines(pre_table_prefix)

            flush_text_buffer(current_section)
            sub_tables = _split_markdown_table(raw_text, table_max)
            group_id: str | None = None
            if len(sub_tables) > 1:
                table_group_seq += 1
                group_id = f"tbl_{table_group_seq}"

            for sub_idx, sub_table in enumerate(sub_tables):
                if sub_idx == 0 and pre_table_prefix:
                    sub_content = f"{pre_table_prefix}\n{sub_table}"
                    sub_bboxes = [*pre_table_bboxes, *block.bbox]
                elif sub_idx > 0 and propagated_unit_prefix:
                    sub_content = f"{propagated_unit_prefix}\n{sub_table}"
                    sub_bboxes = list(block.bbox)
                else:
                    sub_content = sub_table
                    sub_bboxes = list(block.bbox)
                emit_chunk(
                    chunk_type="table",
                    content=sub_content,
                    section_title=current_section,
                    page_num=block.page_num,
                    bboxes=sub_bboxes,
                    table_group_id=group_id,
                )
            continue

        if block.block_type == "ocr_block":
            flush_text_buffer(current_section)
            ocr_sentences = _split_into_sentences(raw_text, target_max, target_min)
            if not ocr_sentences:
                continue
            # 与普通正文保持一致的分组合并策略（按 target_max 与句子级 overlap 聚合），
            # 防止多页扫描件 OCR 退化为数百个单句微切片并引发跨句 GROUNDING 误报
            ocr_groups: list[list[str]] = []
            cur_group: list[str] = []
            cur_len = 0
            for sent in ocr_sentences:
                sep_len = 1 if cur_group else 0
                if cur_group and cur_len + sep_len + len(sent) > target_max:
                    ocr_groups.append(cur_group)
                    ov_sents: list[str] = []
                    if overlap_chars > 0:
                        acc = 0
                        for prev in reversed(cur_group):
                            add = len(prev) + (1 if ov_sents else 0)
                            if acc + add > overlap_chars:
                                break
                            if acc + add + 1 + len(sent) > target_max:
                                break
                            ov_sents.insert(0, prev)
                            acc += add
                    cur_group = ov_sents + [sent]
                    cur_len = sum(len(s) for s in cur_group) + max(0, len(cur_group) - 1)
                else:
                    cur_group.append(sent)
                    cur_len += sep_len + len(sent)
            if cur_group:
                ocr_groups.append(cur_group)

            for grp in ocr_groups:
                emit_chunk(
                    chunk_type="ocr_block",
                    content="\n".join(grp),
                    section_title=current_section,
                    page_num=block.page_num,
                    bboxes=block.bbox,
                    ocr_confidence=block.ocr_confidence,
                )
            continue

        # 普通正文段落
        text_buffer.append(
            _TextUnit(text=raw_text, page_num=block.page_num, bboxes=list(block.bbox))
        )

    flush_text_buffer(current_section)

    # 若整份文档仅含标题而无任何正文/表格，保留标题作为最小文本块，避免空丢弃
    if not drafts and current_section:
        first_non_empty = next((b for b in parsed_doc.blocks if b.content.strip()), None)
        if first_non_empty is not None:
            emit_chunk(
                chunk_type="text",
                content=current_section,
                section_title=current_section,
                page_num=first_non_empty.page_num,
                bboxes=first_non_empty.bbox,
            )

    return drafts
