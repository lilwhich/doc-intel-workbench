from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

import jieba
from rapidfuzz import fuzz

from app.schemas.chat import CitationItem, CitationsSummary
from app.schemas.parsing import BBox
from app.services.retrieval.hybrid_retriever import RetrievedEvidence

# 匹配 [C1]、[C1][C2]、[C1, C2]、[C1,C2] 等标准角标格式
_CITE_GROUP_RE = re.compile(r"\[(\s*C\d+(?:\s*[,，]\s*C\d+)*\s*)\]", re.IGNORECASE)
_SINGLE_CITE_RE = re.compile(r"C(\d+)", re.IGNORECASE)
_UNANSWERABLE_PREFIX_RE = re.compile(r"^\s*\[UNANSWERABLE\]", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；\n])")
_PIPE_OR_SPACE_RE = re.compile(r"[|\t\r\n]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

# 关键数值提取：完整日期、百分比、含小数/千分位/单位金额、字母数字编码
_ISO_DATE_RE = re.compile(r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b")
_CN_DATE_RE = re.compile(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]")
_PERCENT_RE = re.compile(r"\d+(?:\.\d+)?%")
_CODE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{1,6}[-_/][A-Za-z0-9\-_/]*\d+[A-Za-z0-9\-_/]*(?![A-Za-z0-9])"
)
_CLAUSE_REF_RE = re.compile(r"(?:条款|第)\s*(\d+(?:\.\d+)+)\s*条?")
_NUMERIC_LITERAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d+(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d{2,})(?:\s*(亿元|万元|元))?"
)

_STOP_TOKENS = frozenset(
    {
        "根据",
        "依据",
        "文档",
        "材料",
        "内容",
        "所示",
        "显示",
        "分别",
        "具体",
        "如下",
        "以及",
        "其中",
        "关于",
        "报告",
        "公司",
        "年度",
        "多少",
        "什么",
        "包括",
        "合计",
        "总计",
    }
)


def is_layer2_unanswerable(answer_text: str) -> bool:
    return bool(_UNANSWERABLE_PREFIX_RE.match(answer_text or ""))


def _normalize_text(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text)
    cleaned = _PIPE_OR_SPACE_RE.sub(" ", nfkc)
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def _strip_citations(sentence: str) -> str:
    # 兼容清理偶发反引号包裹的 `[C1]`，避免残留孤立反引号干扰句级锚定
    cleaned = re.sub(
        r"`\s*(\[\s*C\d+(?:\s*[,，]\s*C\d+)*\s*\])\s*`",
        "",
        sentence,
        flags=re.IGNORECASE,
    )
    return _MULTI_SPACE_RE.sub(" ", _CITE_GROUP_RE.sub("", cleaned)).strip()


def _extract_cite_keys(text: str) -> list[str]:
    keys: list[str] = []
    for grp in _CITE_GROUP_RE.finditer(text):
        for m in _SINGLE_CITE_RE.finditer(grp.group(1)):
            keys.append(f"C{int(m.group(1))}")
    return keys


def _normalize_source_for_numeric_check(raw_content: str) -> str:
    nfkc = unicodedata.normalize("NFKC", raw_content)
    # 去掉数字内部千分位逗号和数字间空白
    no_commas = re.sub(r"(?<=\d),(?=\d)", "", nfkc)
    return no_commas


_UNIT_FACTOR: dict[str, Decimal] = {
    "亿元": Decimal("100000000"),
    "亿": Decimal("100000000"),
    "万元": Decimal("10000"),
    "万": Decimal("10000"),
    "元": Decimal("1"),
    "%": Decimal("0.01"),
}
_SOURCE_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(亿元|万元|亿|万|元|%)?")


def _safe_decimal(raw: str) -> Decimal | None:
    try:
        value = Decimal(raw.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def prepare_tool_derived_numbers(
    raw_values: Iterable[object] | None,
) -> tuple[list[Decimal], set[str]]:
    """
    将当次 Trace 中 safe_calc / sql_results 的真实返回值标准化为 Decimal 基准值与编号集合。
    同时保留 v、v/100（百分数展示口径）及其绝对值（兼容“下降 7.92%”口径）。
    """
    numbers: list[Decimal] = []
    codes: set[str] = set()
    for item in raw_values or ():
        if item is None or isinstance(item, bool):
            continue
        if isinstance(item, str):
            norm = unicodedata.normalize("NFKC", item).strip()
            for code_m in _CODE_TOKEN_RE.finditer(norm):
                codes.add(code_m.group(0).lower())
            for m in _SOURCE_NUMBER_RE.finditer(norm.replace(",", "")):
                dec = _safe_decimal(m.group(1))
                if dec is not None:
                    numbers.append(dec * _UNIT_FACTOR.get(m.group(2) or "", Decimal(1)))
            continue
        dec = _safe_decimal(str(item))
        if dec is not None:
            numbers.append(dec)
    expanded: list[Decimal] = []
    for n in numbers:
        for v in (n, n / Decimal(100)):
            expanded.append(v)
            expanded.append(abs(v))
    return list(dict.fromkeys(expanded)), codes


def _claim_base_and_tolerance(raw_num: str, unit: str) -> tuple[Decimal, Decimal] | None:
    """金额/百分比 -> (基准值, 容差)。容差仅为所写精度的半个末位（确定性四舍五入口径）。"""
    plain = raw_num.replace(",", "")
    dec = _safe_decimal(plain)
    if dec is None:
        return None
    factor = _UNIT_FACTOR.get(unit, Decimal(1))
    decimals = len(plain.split(".")[1]) if "." in plain else 0
    has_precision_marker = bool(decimals or unit or "," in raw_num)
    tol = (
        Decimal("0.5") * (Decimal(10) ** -decimals) * factor if has_precision_marker else Decimal(0)
    )
    return dec * factor, tol


def _within(base: Decimal, tol: Decimal, candidates: Iterable[Decimal]) -> bool:
    for cand in candidates:
        diff = abs(base - cand)
        if diff == 0 or diff < tol:
            return True
    return False


def _source_base_values(norm_source: str) -> list[Decimal]:
    """
    原文数值全集（含单位标注）。
    仅当原文显式出现“万元”/“亿元”单位口径时，才为无单位表格数值补充相应倍率，
    严禁在纯“元”文本上无条件放大 10,000 倍，守住反幻觉红线。
    """
    has_wan_context = "万元" in norm_source
    has_yi_context = "亿元" in norm_source
    values: list[Decimal] = []
    for m in _SOURCE_NUMBER_RE.finditer(norm_source):
        dec = _safe_decimal(m.group(1))
        if dec is None:
            continue
        unit = m.group(2) or ""
        if unit:
            values.append(dec * _UNIT_FACTOR[unit])
        else:
            values.append(dec)
            if has_wan_context:
                values.append(dec * Decimal(10000))
            if has_yi_context:
                values.append(dec * Decimal(100000000))
    return values


def _check_numeric_anchoring(
    claim_sentence: str,
    combined_raw_content: str,
    *,
    metadata_year_text: str = "",
    tool_numbers: list[Decimal] | None = None,
    tool_codes: set[str] | None = None,
) -> tuple[bool, str | None]:
    """
    关键数字硬核验：
    金额、百分比、完整日期与编号 100% 仅针对原始 content（不含 context_prefix）；
    仅对孤立 4 位报告年份（如 2024年）允许回退匹配 section_title / file_name。
    """
    norm_claim = unicodedata.normalize("NFKC", claim_sentence)
    norm_source = _normalize_source_for_numeric_check(combined_raw_content)
    compact_source = re.sub(r"\s+", "", norm_source)
    source_values = _source_base_values(norm_source)
    tool_vals = tool_numbers or []
    tool_code_set = tool_codes or set()

    # 1. 字母数字编码（如 HT-2026-001）
    for code_m in _CODE_TOKEN_RE.finditer(norm_claim):
        code = code_m.group(0).lower()
        if code not in compact_source.lower() and code not in tool_code_set:
            return False, f"编号 {code_m.group(0)} 未在引用原文中出现"

    # 2. 完整日期核验（ISO 与中文日期）
    for d_m in _ISO_DATE_RE.finditer(norm_claim):
        d_str = d_m.group(0)
        parts = re.split(r"[-/.]", d_str)
        y, mo, da = int(parts[0]), int(parts[1]), int(parts[2])
        variants = (
            f"{y}-{mo:02d}-{da:02d}",
            f"{y}-{mo}-{da}",
            f"{y}.{mo:02d}.{da:02d}",
            f"{y}/{mo:02d}/{da:02d}",
            f"{y}年{mo}月{da}日",
            f"{y}年{mo:02d}月{da:02d}日",
        )
        if not any(v in compact_source for v in variants):
            return False, f"日期 {d_str} 未在引用原文中出现"

    for d_m in _CN_DATE_RE.finditer(norm_claim):
        compact_d = re.sub(r"\s+", "", d_m.group(0))
        nums = re.findall(r"\d+", compact_d)
        if len(nums) == 3:
            y, mo, da = int(nums[0]), int(nums[1]), int(nums[2])
            variants = (
                f"{y}年{mo}月{da}日",
                f"{y}年{mo:02d}月{da:02d}日",
                f"{y}-{mo:02d}-{da:02d}",
                f"{y}.{mo:02d}.{da:02d}",
                f"{y}/{mo:02d}/{da:02d}",
            )
            if not any(v in compact_source for v in variants):
                return False, f"日期 {compact_d} 未在引用原文中出现"

    # 3. 百分比核验
    for pct_m in _PERCENT_RE.finditer(norm_claim):
        pct = pct_m.group(0)
        num_part = pct[:-1]
        stripped_num = num_part.rstrip("0").rstrip(".") if "." in num_part else num_part
        if pct not in compact_source and f"{stripped_num}%" not in compact_source:
            # 也兼容原文为小数表示（如 0.0600 对应 6%）
            try:
                dec_ratio = Decimal(num_part) / Decimal("100")
                ratio_variants = {
                    format(dec_ratio.normalize(), "f"),
                    format(dec_ratio, ".4f"),
                    format(dec_ratio, ".2f"),
                }
            except InvalidOperation:
                ratio_variants = set()
            if not any(v in compact_source for v in ratio_variants):
                bt = _claim_base_and_tolerance(num_part, "%")
                if bt is not None and (
                    _within(bt[0], bt[1], source_values) or _within(bt[0], bt[1], tool_vals)
                ):
                    continue
                return False, f"百分比 {pct} 未在引用原文中出现"

    # 4. 金额与核心数值核验
    source_has_four_digit_year = bool(re.search(r"\b(?:19|20)\d{2}\b", norm_source))
    # 剔除已核验的日期、百分比、编码；条款号（如“条款3.1”）仅在原文或章节标题命中时放行
    masked_claim = _ISO_DATE_RE.sub(" ", norm_claim)
    masked_claim = _CN_DATE_RE.sub(" ", masked_claim)
    masked_claim = _PERCENT_RE.sub(" ", masked_claim)
    masked_claim = _CODE_TOKEN_RE.sub(" ", masked_claim)

    def _check_clause_ref(m: re.Match[str]) -> str:
        clause_no = m.group(1)
        if _contains_number(compact_source, clause_no) or (
            metadata_year_text and _contains_number(metadata_year_text, clause_no)
        ):
            return " "
        return m.group(0)

    masked_claim = _CLAUSE_REF_RE.sub(_check_clause_ref, masked_claim)

    for num_m in _NUMERIC_LITERAL_RE.finditer(masked_claim):
        raw_num = num_m.group(1)
        unit = num_m.group(2) or ""
        plain = raw_num.replace(",", "")

        # 孤立 4 位报告年份（如 “2024年年报”）：允许在原文无年份时放行，
        # 或回退匹配 section_title/file_name（完整日期、金额、百分比、编号仍 100% 仅查原文）
        if not unit and re.fullmatch(r"(?:19|20)\d{2}", plain):
            if not source_has_four_digit_year:
                continue
            if metadata_year_text and plain in metadata_year_text:
                continue

        if _number_matches_source(plain, unit, compact_source):
            continue
        bt = _claim_base_and_tolerance(raw_num, unit)
        if bt is not None and (
            _within(bt[0], bt[1], source_values) or _within(bt[0], bt[1], tool_vals)
        ):
            continue
        return False, f"关键数值 {raw_num}{unit} 未在引用原文中锚定"

    return True, None


def _contains_number(compact_source: str, cand: str) -> bool:
    """数字边界匹配：禁止把 128 误当作 1285000 的子串（防止“数字片段”假锚定）。"""
    pattern = r"(?<![\d.])" + re.escape(cand) + r"(?!\d)(?!\.\d)"
    return re.search(pattern, compact_source) is not None


def _number_matches_source(plain: str, unit: str, compact_source: str) -> bool:
    candidates = {plain}
    if "." in plain:
        trimmed = plain.rstrip("0").rstrip(".")
        if trimmed:
            candidates.add(trimmed)
    try:
        dec = Decimal(plain)
        # 兼容元 / 万元 / 亿元合理等价换算（如台账摘要里是元，回答写成万元，或反之）
        if unit == "万元":
            scaled = dec * Decimal("10000")
            candidates.add(format(scaled.normalize(), "f"))
            candidates.add(format(scaled, ".2f"))
        elif unit == "亿元":
            scaled = dec * Decimal("100000000")
            candidates.add(format(scaled.normalize(), "f"))
            candidates.add(format(scaled, ".2f"))
        elif (unit == "元" or not unit) and dec >= Decimal("10000"):
            # 原文为万元而回答为元时
            in_wan = dec / Decimal("10000")
            candidates.add(format(in_wan.normalize(), "f"))
            candidates.add(format(in_wan, ".2f"))
    except InvalidOperation:
        pass

    return any(cand and _contains_number(compact_source, cand) for cand in candidates)


def _compute_sentence_grounding_score(claim_sentence: str, raw_content: str) -> float:
    """
    仅针对原始 content（不含 context_prefix）计算句级词面锚定分（0.000 - 1.000）。
    结合 rapidfuzz partial_ratio 与实义分词覆盖率，兼顾正文原句与 Markdown 表格回答。
    """
    norm_claim = _normalize_text(claim_sentence)
    norm_source = _normalize_text(raw_content)
    if not norm_claim or not norm_source:
        return 0.0

    # 1. rapidfuzz 原文片段模糊匹配
    partial = fuzz.partial_ratio(norm_claim, norm_source) / 100.0

    # 2. 实义词/数字覆盖率（针对表格转自然语言句子，剔除常见虚词避免误抬高）
    norm_source_no_comma = _normalize_source_for_numeric_check(norm_source).lower()
    norm_claim_no_comma = _normalize_source_for_numeric_check(norm_claim).lower()

    substantive_tokens: list[str] = []
    for tok in jieba.lcut(norm_claim_no_comma):
        t = tok.strip()
        if len(t) < 2 or t in _STOP_TOKENS:
            continue
        if re.fullmatch(r"[\W_]+", t):
            continue
        substantive_tokens.append(t)

    coverage = 0.0
    if len(substantive_tokens) >= 2:
        total_weight = sum(len(t) for t in substantive_tokens)
        matched_weight = sum(
            len(t) for t in substantive_tokens if t in norm_source_no_comma
        )
        if total_weight > 0:
            coverage = matched_weight / total_weight

    return round(min(1.0, max(partial, coverage)), 4)


def _extract_best_quote(raw_content: str, max_len: int = 160) -> str:
    cleaned = _normalize_text(raw_content)
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[:max_len].rstrip() + "..."


class CitationVerifier:
    """
    流尾确定性引用核验器（纯 Python 算法，不调用任何 LLM）：
    1. 校验 [C#] 是否在召回池 {C1..CK} 内；
    2. 仅对比原始 content（严禁拼入 context_prefix）；
    3. 关键数字硬核验 + rapidfuzz 句级模糊锚定；
    4. 标记无引用非拒答（uncited_answer）。
    """

    def __init__(self, *, min_fuzzy_score: float = 0.55) -> None:
        self._min_fuzzy_score = min_fuzzy_score

    def verify(
        self,
        *,
        answer_text: str,
        evidences: list[RetrievedEvidence],
        is_refused: bool = False,
        refusal_layer: str | None = None,
        tool_derived_numbers: Iterable[object] | None = None,
    ) -> CitationsSummary:
        tool_numbers, tool_codes = prepare_tool_derived_numbers(tool_derived_numbers)
        if is_refused:
            return CitationsSummary(
                citations=[],
                is_refused=True,
                refusal_layer=refusal_layer,  # type: ignore[arg-type]
                verified_count=0,
                dropped_count=0,
                uncited_answer=False,
                sentence_verified_count=0,
                sentence_dropped_count=0,
            )

        evidence_map = {ev.cite_key.upper(): ev for ev in evidences}
        raw_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(answer_text) if s.strip()]

        # 先执行句级逐条核验，再按 cite_key 聚合去重返回前端，并在 summary 中保留句级原始计数
        raw_items: list[CitationItem] = []
        seen_entries: set[tuple[str, str]] = set()

        for sentence in raw_sentences:
            cite_keys = _extract_cite_keys(sentence)
            if not cite_keys:
                continue

            claim_text = _strip_citations(sentence)
            valid_in_sentence = [
                evidence_map[k] for k in dict.fromkeys(cite_keys) if k in evidence_map
            ]
            # 同句并列 [Ci][Cj] 共享合并原文（严格仅 raw content，不含 context_prefix）
            combined_raw_content = "\n".join(ev.content for ev in valid_in_sentence)
            # 仅用于孤立 4 位报告年份的元数据锚定（严禁用于金额/日期/百分比/词面模糊打分）
            combined_meta_year_text = "\n".join(
                f"{ev.section_title} {ev.file_name}" for ev in valid_in_sentence
            )

            for key in dict.fromkeys(cite_keys):
                dedup_sig = (key, claim_text)
                if dedup_sig in seen_entries:
                    continue
                seen_entries.add(dedup_sig)

                ev = evidence_map.get(key)
                if ev is None:
                    raw_items.append(
                        CitationItem(
                            cite_key=key,
                            chunk_id=None,
                            doc_id=None,
                            file_name=None,
                            page_num=None,
                            section_title=None,
                            bbox=[],
                            quote="",
                            verified=False,
                            fuzzy_score=None,
                            drop_reason="CHUNK_ID_NOT_IN_RETRIEVED_POOL",
                        )
                    )
                    continue

                # 1. 关键数字硬核验（金额/完整日期/百分比/编号严格仅对原始 content）
                num_ok, num_err = _check_numeric_anchoring(
                    claim_text,
                    combined_raw_content,
                    metadata_year_text=combined_meta_year_text,
                    tool_numbers=tool_numbers,
                    tool_codes=tool_codes,
                )
                # 2. 词面模糊锚定分（仅对原始 content）
                score_single = _compute_sentence_grounding_score(claim_text, ev.content)
                score_combined = (
                    _compute_sentence_grounding_score(claim_text, combined_raw_content)
                    if len(valid_in_sentence) > 1
                    else score_single
                )
                fuzzy_score = max(score_single, score_combined)

                verified = True
                drop_reason: str | None = None
                if not num_ok:
                    verified = False
                    drop_reason = f"NUMERIC_MISMATCH_IN_SOURCE: {num_err}"
                elif fuzzy_score < self._min_fuzzy_score:
                    verified = False
                    drop_reason = (
                        f"LOW_SOURCE_GROUNDING({fuzzy_score:.3f}<{self._min_fuzzy_score:.3f})"
                    )

                bboxes = [BBox.model_validate(b) for b in (ev.bbox or [])]
                raw_items.append(
                    CitationItem(
                        cite_key=key,
                        chunk_id=ev.chunk_id,
                        doc_id=ev.doc_id,
                        file_name=ev.file_name,
                        page_num=ev.page_num,
                        section_title=ev.section_title,
                        bbox=bboxes,
                        quote=_extract_best_quote(ev.content),
                        verified=verified,
                        fuzzy_score=fuzzy_score,
                        drop_reason=drop_reason,
                    )
                )

        sentence_verified_count = sum(1 for item in raw_items if item.verified)
        sentence_dropped_count = sum(1 for item in raw_items if not item.verified)

        # 按 cite_key 聚合去重：全通过保留最低 fuzzy_score；任一句失败则判未通过并汇总 drop_reason
        grouped: dict[str, list[CitationItem]] = {}
        for item in raw_items:
            grouped.setdefault(item.cite_key, []).append(item)

        merged_items: list[CitationItem] = []
        for group in grouped.values():
            first = group[0]
            all_verified = all(item.verified for item in group)
            scores = [item.fuzzy_score for item in group if item.fuzzy_score is not None]
            min_score = min(scores) if scores else None
            drop_reasons = list(
                dict.fromkeys(item.drop_reason for item in group if item.drop_reason)
            )
            merged_drop_reason = (
                "；".join(drop_reasons) if (not all_verified and drop_reasons) else None
            )
            merged_items.append(
                CitationItem(
                    cite_key=first.cite_key,
                    chunk_id=first.chunk_id,
                    doc_id=first.doc_id,
                    file_name=first.file_name,
                    page_num=first.page_num,
                    section_title=first.section_title,
                    bbox=first.bbox,
                    quote=first.quote,
                    verified=all_verified,
                    fuzzy_score=min_score,
                    drop_reason=merged_drop_reason,
                )
            )

        verified_count = sum(1 for item in merged_items if item.verified)
        dropped_count = sum(1 for item in merged_items if not item.verified)
        uncited_answer = (not is_refused) and (verified_count == 0)

        return CitationsSummary(
            citations=merged_items,
            is_refused=False,
            refusal_layer=None,
            verified_count=verified_count,
            dropped_count=dropped_count,
            uncited_answer=uncited_answer,
            sentence_verified_count=sentence_verified_count,
            sentence_dropped_count=sentence_dropped_count,
        )
