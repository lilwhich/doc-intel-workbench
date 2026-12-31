from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

import jieba
from rapidfuzz import fuzz

from app.schemas.chat import CitationItem, CitationsSummary
from app.schemas.parsing import BBox
from app.services.cleaning.registry import infer_document_fiscal_period, to_simplified_finance
from app.services.retrieval.hybrid_retriever import RetrievedEvidence

# 匹配 [C1]、[C1][C2]、[C1, C2]、[C1,C2] 等标准角标格式
_CITE_GROUP_RE = re.compile(r"\[(\s*C\d+(?:\s*[,，]\s*C\d+)*\s*)\]", re.IGNORECASE)
_SINGLE_CITE_RE = re.compile(r"C(\d+)", re.IGNORECASE)
_UNANSWERABLE_PREFIX_RE = re.compile(r"^\s*\[UNANSWERABLE\]", re.IGNORECASE)
_UNANSWERABLE_STRIP_RE = re.compile(r"^\s*\[UNANSWERABLE\][\s:：\-—]*", re.IGNORECASE)
_UNANSWERABLE_INLINE_RE = re.compile(r"\s*\[UNANSWERABLE\]\s*", re.IGNORECASE)
_LAYER2_EMPTY_REFUSAL_FALLBACK = (
    "根据当前已索引的知识库文档，未找到足以支撑回答该问题的依据，无法提供准确答复。"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；\n])")
_PIPE_OR_SPACE_RE = re.compile(r"[|\t\r\n]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

# 关键数值提取：完整日期、百分比、含小数/千分位/一位数/单位金额、字母数字编码、中文常见数值
_ISO_DATE_RE = re.compile(r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b")
_CN_DATE_RE = re.compile(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]")
_PERCENT_RE = re.compile(r"(?<![A-Za-z0-9.,])([+-])?(\d+(?:,\d{3})*(?:\.\d+)?)%")
_CODE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{1,6}[-_/][A-Za-z0-9\-_/]*\d+[A-Za-z0-9\-_/]*(?![A-Za-z0-9])"
)
_CLAUSE_REF_RE = re.compile(r"(?:条款|第)\s*(\d+(?:\.\d+)+)\s*条?")
_LEADING_LIST_MARKER_RE = re.compile(r"^\s*(?:\d+[.、)）]|[（(]\d+[)）])\s*")
_NUMERIC_LITERAL_RE = re.compile(
    r"(?<![A-Za-z0-9.])([+-])?(\d+(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d+)"
    r"(?:\s*(亿元|億元|百万元|百萬元|百万|百萬|万元|萬元|千元|亿|億|万|萬|元))?"
)
_CN_PERCENT_RE = re.compile(r"百分之([零一二两三四五六七八九十百千点]+)")
_CN_PERMILLE_RE = re.compile(r"千分之([零一二两三四五六七八九十百千点]+)")
_CN_NUMERIC_RE = re.compile(
    r"(?<![0-9一二两三四五六七八九十百千壹贰叁肆伍陆柒捌玖拾佰仟零第])"
    r"([零一二两三四五六七八九十百千壹贰叁肆伍陆柒捌玖拾佰仟]+"
    r"(?:点[零一二三四五六七八九壹贰叁肆伍陆柒捌玖]+)?)"
    r"\s*(亿元|億元|百万元|百萬元|万元|萬元|千元|亿|億|万|萬|元"
    r"|年(?!度|内|初|底|末|中|报|份|来)|个月|天|日|晚|小时|倍|成|折)"
)
_NEG_DIR_RE = re.compile(
    r"(?:下降|减少|降低|下滑|下跌|缩减|萎缩|亏损|负增长|降幅|跌幅|净流出|负)(?:约|了|达|为|至)?\s*$"
)
_POS_DIR_RE = re.compile(
    r"(?:上升|增加|增长|提高|上涨|扩大|盈利|正增长|增幅|涨幅|净流入)(?:约|了|达|为|至)?\s*$"
)
_NEG_DIR_ANY_RE = re.compile(r"下降|减少|降低|下滑|下跌|缩减|萎缩|亏损|负增长|降幅|跌幅|净流出")
_POS_DIR_ANY_RE = re.compile(r"上升|增加|增长|提高|上涨|扩大|盈利|正增长|增幅|涨幅|净流入")
_NON_MONETARY_SUFFIX_RE = re.compile(
    r"^(?:条|款|项|章|节|页|号|年|月|日|天|晚|小时|分钟|秒|份|个|家|人|名|次|倍|位|级|类)"
)
_CURR_WITH_OPT_PAREN = (
    r"(?:人民[币幣]|港元|港[币幣]|美元|CNY|RMB|HKD|USD)"
    r"(?:\s*[（(][^）)\d]{1,12}[)）])?"
)
_OPT_PAREN_NOTE = r"(?:\s*[,，；;、][^）)]{0,16})?"
_TABLE_QIAN_CONTEXT_RE = re.compile(
    rf"(?:(?:货币|貨幣|金额|金額|计量|計量)?[单單]位\s*[:：]\s*(?:{_CURR_WITH_OPT_PAREN})?\s*千元"
    rf"|[（(]\s*(?:(?:货币|貨幣|金额|金額)?[单單]位\s*[:：]\s*)?(?:{_CURR_WITH_OPT_PAREN})?\s*千元{_OPT_PAREN_NOTE}\s*[)）]"
    rf"|(?<![\d.]){_CURR_WITH_OPT_PAREN}\s*千元)"
)
_TABLE_WAN_CONTEXT_RE = re.compile(
    rf"(?:(?:货币|貨幣|金额|金額|计量|計量)?[单單]位\s*[:：]\s*(?:{_CURR_WITH_OPT_PAREN})?\s*(?:万元|萬元)"
    rf"|[（(]\s*(?:(?:货币|貨幣|金额|金額)?[单單]位\s*[:：]\s*)?(?:{_CURR_WITH_OPT_PAREN})?\s*(?:万元|萬元){_OPT_PAREN_NOTE}\s*[)）]"
    rf"|(?<![\d.]){_CURR_WITH_OPT_PAREN}\s*(?:万元|萬元))"
)
_TABLE_BAIWAN_CONTEXT_RE = re.compile(
    rf"(?:(?:货币|貨幣|金额|金額|计量|計量)?[单單]位\s*[:：]\s*(?:{_CURR_WITH_OPT_PAREN})?\s*(?:百万元|百萬元)"
    rf"|[（(]\s*(?:(?:货币|貨幣|金额|金額)?[单單]位\s*[:：]\s*)?(?:{_CURR_WITH_OPT_PAREN})?\s*(?:百万元|百萬元){_OPT_PAREN_NOTE}\s*[)）]"
    rf"|(?<![\d.]){_CURR_WITH_OPT_PAREN}\s*(?:百万元|百萬元))"
)
_TABLE_YI_CONTEXT_RE = re.compile(
    rf"(?:(?:货币|貨幣|金额|金額|计量|計量)?[单單]位\s*[:：]\s*(?:{_CURR_WITH_OPT_PAREN})?\s*(?:亿元|億元)"
    rf"|[（(]\s*(?:(?:货币|貨幣|金额|金額)?[单單]位\s*[:：]\s*)?(?:{_CURR_WITH_OPT_PAREN})?\s*(?:亿元|億元){_OPT_PAREN_NOTE}\s*[)）]"
    rf"|(?<![\d.]){_CURR_WITH_OPT_PAREN}\s*(?:亿元|億元))"
)
_DOUBLE_PUNCT_AFTER_STRIP_RE = re.compile(r"[，,、；;]\s*。")
_MD_ITALIC_WRAP_RE = re.compile(r"(?<!\d)\*([^*\n]+?)\*(?!\d)")


def _strip_markdown_emphasis(text: str) -> str:
    """剥离 Markdown 加粗/斜体标记（** / __ / *...*），避免破坏涨跌方向词与数值邻接识别。"""
    if not text:
        return text
    cleaned = text.replace("**", "").replace("__", "")
    return _MD_ITALIC_WRAP_RE.sub(r"\1", cleaned)
_ATTRIBUTION_LEADIN_RE = re.compile(
    r"^(?:根据|依据|按照|参照|结合)(?:《[^》]{1,60}》|[^，,。；;：:]{1,40})"
    r"(?:的规定|的约定|的要求|显示|披露|所述|中)?[，,：:]\s*"
)
_PURE_NUMERIC_STR_RE = re.compile(r"^[+-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\d+\.\d+)$")
_PURE_PERCENT_STR_RE = re.compile(r"^([+-]?)(\d+(?:\.\d+)?)%$")
_UUID_STR_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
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


def strip_unanswerable_prefix(answer_text: str) -> str:
    """剥离 Layer 2 拒答内部标记 [UNANSWERABLE]，避免向终端用户透出协议前缀。"""
    stripped = _UNANSWERABLE_STRIP_RE.sub("", answer_text or "", count=1)
    stripped = _UNANSWERABLE_INLINE_RE.sub("", stripped)
    stripped = _DOUBLE_PUNCT_AFTER_STRIP_RE.sub("。", stripped).strip()
    return stripped or _LAYER2_EMPTY_REFUSAL_FALLBACK


def strip_unanswerable_markers(answer_text: str) -> str:
    """剥离残留内部 [UNANSWERABLE] 标记并清理双标点，严禁向终端用户泄漏协议标签。"""
    if not answer_text or "[unanswerable]" not in answer_text.lower():
        return answer_text
    cleaned = _UNANSWERABLE_INLINE_RE.sub("", answer_text)
    cleaned = _DOUBLE_PUNCT_AFTER_STRIP_RE.sub("。", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned


def _normalize_text(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", _strip_markdown_emphasis(text))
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
    "億元": Decimal("100000000"),
    "亿": Decimal("100000000"),
    "億": Decimal("100000000"),
    "百万元": Decimal("1000000"),
    "百萬元": Decimal("1000000"),
    "百万": Decimal("1000000"),
    "百萬": Decimal("1000000"),
    "万元": Decimal("10000"),
    "萬元": Decimal("10000"),
    "万": Decimal("10000"),
    "萬": Decimal("10000"),
    "千元": Decimal("1000"),
    "元": Decimal("1"),
    "%": Decimal("0.01"),
}
_SOURCE_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.])([+-])?(\d+(?:\.\d+)?)\s*"
    r"(亿元|億元|百万元|百萬元|百万|百萬|万元|萬元|千元|亿|億|万|萬|元|%)?"
)

_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "一": 1,
    "壹": 1,
    "二": 2,
    "两": 2,
    "贰": 2,
    "三": 3,
    "叁": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}
_CN_UNITS: dict[str, int] = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}


_CN_FORMAL_TO_SIMPLE = str.maketrans("壹贰叁肆伍陆柒捌玖拾佰仟", "一二三四五六七八九十百千")


def _parse_cn_number(text: str) -> Decimal | None:
    """将常见中文数字（零~九千九百九十九，含“点”小数）确定性转为 Decimal。"""
    if not text:
        return None
    if "点" in text:
        int_part, frac_part = text.split("点", 1)
        if not frac_part or any(ch not in _CN_DIGITS for ch in frac_part):
            return None
        int_val = _parse_cn_number(int_part) if int_part else Decimal(0)
        if int_val is None:
            return None
        frac_str = "".join(str(_CN_DIGITS[ch]) for ch in frac_part)
        return _safe_decimal(f"{int(int_val)}.{frac_str}")

    total = 0
    section = 0
    for ch in text:
        if ch in _CN_DIGITS:
            section = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if section == 0 and unit == 10 and total == 0:
                section = 1
            total += section * unit
            section = 0
        else:
            return None
    total += section
    return Decimal(total)


def _infer_sign_from_context(
    text: str, start_idx: int, explicit_sign: str | None
) -> tuple[int, bool]:
    """返回 (sign, is_explicit_or_directional_negative_from_word)。
    - 显式 '-' -> (-1, False)
    - 显式 '+' -> (1, False)
    - 前文紧邻负向涨跌词（如“下降/减少/亏损”）-> (-1, True)
    - 其余 -> (1, False)
    """
    if explicit_sign == "-":
        return -1, False
    if explicit_sign == "+":
        return 1, False
    prefix = text[max(0, start_idx - 10) : start_idx]
    if _NEG_DIR_RE.search(prefix):
        return -1, True
    return 1, False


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
    将当次 Trace 中 safe_calc / sql_results 的真实返回值标准化为带符号 Decimal 与编号集合：
    - 严禁对任意字符串/UUID/ID 跑正则抽数；
    - 严禁对普通数值无条件派生 v/100；
    - 保留真实正负号，不再无条件抹除符号。
    """
    numbers: list[Decimal] = []
    codes: set[str] = set()
    for item in raw_values or ():
        if item is None or isinstance(item, bool):
            continue
        if isinstance(item, (int, float, Decimal)):
            dec = _safe_decimal(str(item))
            if dec is not None:
                numbers.append(dec)
            continue
        if isinstance(item, str):
            norm = unicodedata.normalize("NFKC", item).strip()
            if not norm or _UUID_STR_RE.fullmatch(norm):
                continue
            pct_m = _PURE_PERCENT_STR_RE.fullmatch(norm)
            if pct_m:
                dec = _safe_decimal(f"{pct_m.group(1)}{pct_m.group(2)}")
                if dec is not None:
                    numbers.append(dec / Decimal(100))
                continue
            if _PURE_NUMERIC_STR_RE.fullmatch(norm):
                dec = _safe_decimal(norm)
                if dec is not None:
                    numbers.append(dec)
                continue
            if _CODE_TOKEN_RE.fullmatch(norm):
                codes.add(norm.lower())
    return list(dict.fromkeys(numbers)), codes


def _claim_base_and_tolerance(
    raw_num: str,
    unit: str,
    *,
    sign: int = 1,
) -> tuple[Decimal, Decimal] | None:
    """金额/百分比 -> (带符号基准值, 严格容差)。
    - 零值（如 0亿元 / 0.00万元）或无小数位整数金额（如 1亿元 / 128万元）容差强制为 0；
    - 仅带小数位且非零数值允许半个末位四舍五入容差，并对金额单位叠加 5% 相对上限。
    """
    plain = raw_num.replace(",", "").lstrip("+-")
    dec = _safe_decimal(plain)
    if dec is None:
        return None
    factor = _UNIT_FACTOR.get(unit, Decimal(1))
    base = Decimal(sign) * dec * factor
    decimals = len(plain.split(".")[1]) if "." in plain else 0
    if dec == 0 or decimals == 0:
        tol = Decimal(0)
    else:
        half_ulp = Decimal("0.5") * (Decimal(10) ** -decimals) * factor
        tol = half_ulp if unit == "%" else min(half_ulp, abs(base) * Decimal("0.05"))
    return base, tol


def _within(base: Decimal, tol: Decimal, candidates: Iterable[Decimal]) -> bool:
    for cand in candidates:
        if base != 0 and cand != 0 and (base > 0) != (cand > 0):
            continue
        diff = abs(base - cand)
        if diff == 0 or (tol > 0 and diff < tol):
            return True
    return False


def _source_base_values(
    norm_source: str,
    *,
    same_page_unit_context: str = "",
) -> list[Decimal]:
    """
    原文带符号数值全集（严格区分金额/百分比与条款号/日期/编码）：
    - 剔除日期与字母数字编码中的碎片数字；
    - 忽略“第12条”等条款/序号/日期后缀，杜绝“万元”上下文污染块内条款号；
    - 仅当原文或同页已引用表头块存在表级单位声明（如“单位：千元/万元/亿元”）时，
      才对无单位纯数值补充倍率；
    - 保留显式正负号与紧邻涨跌方向词符号。
    """
    unit_haystack = (
        f"{norm_source}\n{same_page_unit_context}" if same_page_unit_context else norm_source
    )
    has_table_qian = bool(_TABLE_QIAN_CONTEXT_RE.search(unit_haystack))
    has_table_wan = bool(_TABLE_WAN_CONTEXT_RE.search(unit_haystack))
    has_table_baiwan = bool(_TABLE_BAIWAN_CONTEXT_RE.search(unit_haystack))
    has_table_yi = bool(_TABLE_YI_CONTEXT_RE.search(unit_haystack))
    # 用等长空格掩码日期与编号，保留字符偏移以便检查上下文方向词
    masked = _ISO_DATE_RE.sub(lambda m: " " * len(m.group(0)), norm_source)
    masked = _CN_DATE_RE.sub(lambda m: " " * len(m.group(0)), masked)
    masked = _CODE_TOKEN_RE.sub(lambda m: " " * len(m.group(0)), masked)

    values: list[Decimal] = []
    for m in _SOURCE_NUMBER_RE.finditer(masked):
        dec = _safe_decimal(m.group(2))
        if dec is None:
            continue
        sign, _ = _infer_sign_from_context(masked, m.start(), m.group(1))
        signed_dec = Decimal(sign) * dec
        unit = m.group(3) or ""
        if unit:
            values.append(signed_dec * _UNIT_FACTOR[unit])
            continue

        # 无单位数字：过滤条款/页码/序号/日期/计数词（例如 第12条、2026年、3份）
        prev_char = masked[m.start() - 1] if m.start() > 0 else ""
        tail = masked[m.end() :].lstrip()
        if prev_char == "第" or _NON_MONETARY_SUFFIX_RE.match(tail):
            continue

        values.append(signed_dec)
        # 仅表级单位声明才为无单位纯金额列补充千元/万元/亿元倍率，且不误放大 4 位年份
        is_plain_year = "." not in m.group(2) and re.fullmatch(r"(?:19|20)\d{2}", m.group(2))
        if not is_plain_year:
            if has_table_qian:
                values.append(signed_dec * Decimal(1000))
            if has_table_wan:
                values.append(signed_dec * Decimal(10000))
            if has_table_baiwan:
                values.append(signed_dec * Decimal(1000000))
            if has_table_yi:
                values.append(signed_dec * Decimal(100000000))
    return values


def _contains_percent_with_sign(
    compact_source: str,
    num_part: str,
    claim_sign: int,
) -> bool:
    """数字边界 + 符号/方向一致的百分比匹配（防止 6% 命中 16%，或涨跌反向通过）。"""
    stripped = num_part.rstrip("0").rstrip(".") if "." in num_part else num_part
    variants = dict.fromkeys([num_part, stripped])
    for v in variants:
        if not v:
            continue
        pattern = r"(?<![\d.])([+-])?" + re.escape(v) + r"%"
        for m in re.finditer(pattern, compact_source):
            src_sign, _ = _infer_sign_from_context(compact_source, m.start(), m.group(1))
            if src_sign == claim_sign:
                return True
    return False


def _contains_number(
    compact_source: str,
    cand: str,
    *,
    claim_sign: int | None = None,
    forbid_non_ratio_units: bool = False,
    forbid_non_currency_units: bool = False,
) -> bool:
    """数字边界匹配：禁止把 128 误当作 1285000 的子串，且可选校验符号与单位边界。"""
    pattern = r"(?<![\d.])([+-])?" + re.escape(cand) + r"(?!\d)(?!\.\d)"
    for m in re.finditer(pattern, compact_source):
        if claim_sign is not None:
            src_sign, _ = _infer_sign_from_context(compact_source, m.start(), m.group(1))
            if src_sign != claim_sign:
                continue
        prev_char = compact_source[m.start() - 1] if m.start() > 0 else ""
        tail = compact_source[m.end() :]
        if forbid_non_ratio_units:
            if prev_char == "第" or _NON_MONETARY_SUFFIX_RE.match(tail):
                continue
            if tail.startswith(
                (
                    "亿元",
                    "億元",
                    "百万元",
                    "百萬元",
                    "百万",
                    "百萬",
                    "万元",
                    "萬元",
                    "千元",
                    "亿",
                    "億",
                    "万",
                    "萬",
                    "元",
                    "%",
                )
            ):
                continue
        if forbid_non_currency_units:
            if prev_char == "第" or _NON_MONETARY_SUFFIX_RE.match(tail):
                continue
            if tail.startswith(
                (
                    "亿元",
                    "億元",
                    "百万元",
                    "百萬元",
                    "百万",
                    "百萬",
                    "万元",
                    "萬元",
                    "千元",
                    "亿",
                    "億",
                    "万",
                    "萬",
                    "%",
                )
            ):
                continue
        return True
    return False


def _number_matches_source(
    plain: str,
    unit: str,
    compact_source: str,
    *,
    claim_sign: int = 1,
) -> bool:
    """
    单位严格一致的原文词面匹配：
    - 严禁带单位金额（如 12亿元 / 2026万元）丢单位退化为裸数字去命中 第12条 / 2026年；
    - 保留正负号与涨跌方向一致。
    """
    trimmed = plain.rstrip("0").rstrip(".") if "." in plain else plain
    base_forms = [f for f in dict.fromkeys([plain, trimmed]) if f]

    if unit in {"亿元", "億元", "亿", "億"}:
        for form in base_forms:
            pattern = r"(?<![\d.])([+-])?" + re.escape(form) + r"[亿億]元?"
            for m in re.finditer(pattern, compact_source):
                src_sign, _ = _infer_sign_from_context(compact_source, m.start(), m.group(1))
                if src_sign == claim_sign:
                    return True
        return False

    if unit in {"百万元", "百萬元", "百万", "百萬"}:
        for form in base_forms:
            pattern = r"(?<![\d.])([+-])?" + re.escape(form) + r"百[万萬]元?"
            for m in re.finditer(pattern, compact_source):
                src_sign, _ = _infer_sign_from_context(compact_source, m.start(), m.group(1))
                if src_sign == claim_sign:
                    return True
        return False

    if unit in {"万元", "萬元", "万", "萬"}:
        for form in base_forms:
            pattern = r"(?<![\d.])([+-])?" + re.escape(form) + r"(?<!百)[万萬]元?"
            for m in re.finditer(pattern, compact_source):
                src_sign, _ = _infer_sign_from_context(compact_source, m.start(), m.group(1))
                if src_sign == claim_sign:
                    return True
        return False

    if unit == "千元":
        for form in base_forms:
            pattern = r"(?<![\d.])([+-])?" + re.escape(form) + r"千元"
            for m in re.finditer(pattern, compact_source):
                src_sign, _ = _infer_sign_from_context(compact_source, m.start(), m.group(1))
                if src_sign == claim_sign:
                    return True
        return False

    if unit == "元":
        for form in base_forms:
            if _contains_number(
                compact_source,
                form,
                claim_sign=claim_sign,
                forbid_non_currency_units=True,
            ):
                return True
        return False

    # 无单位纯数字（如条款号、人数、天数、年份、纯表格数值）
    return any(
        _contains_number(compact_source, form, claim_sign=claim_sign)
        for form in base_forms
    )


def _has_split_header_date(compact_source: str, y: int, mo: int, da: int) -> bool:
    """
    兼容港股/跨行表头将年份与月日折行排布（如 `于2025年 | 于2024年` 下接 `9月30日 | 12月31日`）：
    仅当原文在 40 字符窗口内同时出现精确的 `{y}年` 与 `{mo}月{da}日`（含补零写法）且边界合法时放行，
    任何年份/月份/日期篡改仍 100% 拦截。
    """
    year_pat = re.compile(rf"(?<!\d){y}年")
    md_pat = re.compile(rf"(?<!\d)(?:{mo:02d}|{mo})月(?:{da:02d}|{da})日")
    year_positions = [m.start() for m in year_pat.finditer(compact_source)]
    if not year_positions:
        return False
    for md_m in md_pat.finditer(compact_source):
        for yp in year_positions:
            if 0 < md_m.start() - yp <= 40:
                return True
    return False


def _check_numeric_anchoring(
    claim_sentence: str,
    combined_raw_content: str,
    *,
    metadata_year_text: str = "",
    same_page_unit_context: str = "",
    tool_numbers: list[Decimal] | None = None,
    tool_codes: set[str] | None = None,
    fact_counter: list[int] | None = None,
) -> tuple[bool, str | None]:
    """
    关键数字硬核验：
    金额、百分比、完整日期、编号、一位数与中文常见数值均仅针对原始 content（不含 context_prefix）；
    统一对 claim 与 source 执行金融繁简规范化；仅当 4 位年份紧跟“年”且在 section_title / file_name
    中真实存在时允许元数据回退，彻底取消“原文无年份时跳过 1900–2099”的漏洞逻辑。
    """
    norm_claim = to_simplified_finance(
        _LEADING_LIST_MARKER_RE.sub(
            "",
            unicodedata.normalize("NFKC", _strip_markdown_emphasis(claim_sentence)),
        )
    )
    norm_source = to_simplified_finance(
        _normalize_source_for_numeric_check(_strip_markdown_emphasis(combined_raw_content))
    )
    norm_unit_ctx = (
        to_simplified_finance(unicodedata.normalize("NFKC", same_page_unit_context))
        if same_page_unit_context
        else ""
    )
    compact_source = re.sub(r"\s+", "", norm_source)
    compact_meta = to_simplified_finance(
        re.sub(r"\s+", "", unicodedata.normalize("NFKC", metadata_year_text))
    )
    source_values = _source_base_values(
        norm_source, same_page_unit_context=norm_unit_ctx
    )
    tool_vals = tool_numbers or []
    tool_code_set = tool_codes or set()
    direct_facts = 0

    def _finish_ok() -> tuple[bool, str | None]:
        if fact_counter is not None:
            fact_counter.append(direct_facts)
        return True, None

    # 1. 字母数字编码（如 HT-2026-001）
    for code_m in _CODE_TOKEN_RE.finditer(norm_claim):
        code = code_m.group(0).lower()
        if code in compact_source.lower():
            direct_facts += 1
            continue
        if code in tool_code_set:
            continue
        return False, f"编号 {code_m.group(0)} 未在引用原文中出现"

    # 2. 完整日期核验（ISO 与中文日期，兼容跨行日期表头）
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
        if any(v in compact_source for v in variants) or _has_split_header_date(
            compact_source, y, mo, da
        ):
            direct_facts += 1
            continue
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
            if any(v in compact_source for v in variants) or _has_split_header_date(
                compact_source, y, mo, da
            ):
                direct_facts += 1
                continue
            return False, f"日期 {compact_d} 未在引用原文中出现"

    # 3. 百分比核验（保留符号/涨跌方向 + 数字边界匹配，阻断 800% 命中 800000）
    source_has_neg_dir = bool(_NEG_DIR_ANY_RE.search(norm_source))
    source_has_pos_dir = bool(_POS_DIR_ANY_RE.search(norm_source))
    for pct_m in _PERCENT_RE.finditer(norm_claim):
        pct = pct_m.group(0)
        num_part = pct_m.group(2).replace(",", "")
        pct_sign, from_neg_word = _infer_sign_from_context(
            norm_claim, pct_m.start(), pct_m.group(1)
        )
        if _contains_percent_with_sign(compact_source, num_part, pct_sign):
            direct_facts += 1
            continue

        # 兼容原文为小数比率（如 0.0600 对应 6%）及整数/小数倍数（如 27倍 对应 2,700%）
        ratio_matched = False
        try:
            dec_ratio = Decimal(num_part) / Decimal("100")
            ratio_variants = {
                format(dec_ratio.normalize(), "f"),
                format(dec_ratio, ".4f"),
                format(dec_ratio, ".2f"),
            }
            for v in ratio_variants:
                if abs(dec_ratio) > Decimal("1") and "." not in v:
                    # 大于 100% 整数倍（如 2,700% -> 27）仅匹配“27倍”，阻断 800% 命中 800000
                    mult_pat = r"(?<![\d.])([+-])?" + re.escape(v) + r"倍"
                    for mm in re.finditer(mult_pat, compact_source):
                        src_s, _ = _infer_sign_from_context(compact_source, mm.start(), mm.group(1))
                        if src_s == pct_sign:
                            ratio_matched = True
                            break
                    if ratio_matched:
                        break
                    continue
                if _contains_number(
                    compact_source,
                    v,
                    claim_sign=pct_sign,
                    forbid_non_ratio_units=True,
                ):
                    ratio_matched = True
                    break
        except InvalidOperation:
            pass
        if ratio_matched:
            direct_facts += 1
            continue

        bt = _claim_base_and_tolerance(num_part, "%", sign=pct_sign)
        if bt is not None:
            if _within(bt[0], bt[1], source_values):
                direct_facts += 1
                continue
            if _within(bt[0], bt[1], tool_vals):
                continue
            # 仅当负向词来自正文自然语言（非显式 '-'）且原文明确为负向（无正向冲突）时，
            # 允许工具返回的无符号比率幅值（如 ratio/abs 的 0.0792）匹配“下降 7.92%”
            if (
                from_neg_word
                and source_has_neg_dir
                and not source_has_pos_dir
                and _within(abs(bt[0]), bt[1], [t for t in tool_vals if t > 0])
            ):
                continue
        return False, f"百分比 {pct} 未在引用原文中出现或涨跌方向不一致"

    # 4. 中文常见数值核验（百分之/千分之/中文金额与期限）
    for cn_pct in _CN_PERCENT_RE.finditer(norm_claim):
        phrase = cn_pct.group(0)
        if phrase in compact_source:
            continue
        dec = _parse_cn_number(cn_pct.group(1))
        if dec is None:
            continue
        pct_sign, _ = _infer_sign_from_context(norm_claim, cn_pct.start(), None)
        bt = _claim_base_and_tolerance(format(dec, "f"), "%", sign=pct_sign)
        if bt is not None and (
            _contains_percent_with_sign(compact_source, format(dec, "f"), pct_sign)
            or _within(bt[0], bt[1], source_values)
            or _within(bt[0], bt[1], tool_vals)
        ):
            continue
        return False, f"中文百分比 {phrase} 未在引用原文中锚定"

    for cn_pm in _CN_PERMILLE_RE.finditer(norm_claim):
        phrase = cn_pm.group(0)
        if phrase in compact_source:
            continue
        dec = _parse_cn_number(cn_pm.group(1))
        if dec is None:
            continue
        ratio = dec / Decimal("1000")
        if _within(ratio, Decimal(0), source_values) or _within(ratio, Decimal(0), tool_vals):
            continue
        return False, f"中文千分比 {phrase} 未在引用原文中锚定"

    for cn_num in _CN_NUMERIC_RE.finditer(norm_claim):
        # 跳过独立计量单位词（如“单位为千元”或带空格的“77,559,066 千元”），
        # 阿拉伯数字金额本身已由步骤 5（_NUMERIC_LITERAL_RE）严格核验
        if cn_num.group(1) in {"千", "百"} and cn_num.group(2) == "元":
            continue
        if re.search(r"\d\s*$", norm_claim[: cn_num.start()]):
            continue
        phrase = re.sub(r"\s+", "", cn_num.group(0))
        if phrase in compact_source:
            continue
        dec = _parse_cn_number(cn_num.group(1))
        if dec is None:
            continue
        unit = cn_num.group(2)
        num_sign, _ = _infer_sign_from_context(norm_claim, cn_num.start(), None)
        plain_str = format(dec.normalize(), "f")
        if unit in _UNIT_FACTOR:
            bt = _claim_base_and_tolerance(plain_str, unit, sign=num_sign)
            if _number_matches_source(plain_str, unit, compact_source, claim_sign=num_sign):
                continue
            if bt is not None and (
                _within(bt[0], bt[1], source_values) or _within(bt[0], bt[1], tool_vals)
            ):
                continue
            return False, f"中文金额 {phrase} 未在引用原文中锚定"
        # 中文期限/倍数/成折（如 三年 / 五天 / 两倍 / 三个月 ↔ 叁个月）
        if _contains_number(compact_source, plain_str, claim_sign=num_sign):
            continue
        simple_phrase = phrase.translate(_CN_FORMAL_TO_SIMPLE)
        simple_source = compact_source.translate(_CN_FORMAL_TO_SIMPLE)
        if simple_phrase in simple_source:
            continue
        return False, f"中文数值 {phrase} 未在引用原文中锚定"

    # 5. 金额与核心数值核验（含一位数、正负号与单位严格匹配）
    masked_claim = _ISO_DATE_RE.sub(lambda m: " " * len(m.group(0)), norm_claim)
    masked_claim = _CN_DATE_RE.sub(lambda m: " " * len(m.group(0)), masked_claim)
    masked_claim = _PERCENT_RE.sub(lambda m: " " * len(m.group(0)), masked_claim)
    masked_claim = _CODE_TOKEN_RE.sub(lambda m: " " * len(m.group(0)), masked_claim)

    # 兼容半年度报告中“本报告期末/半年度/H1”表述等价“YYYY年6月末”或“6月末”
    # 仅在来源/元数据明确含半年度语义时豁免对应“6月末”中的月份数字 6
    has_h1_semantic = bool(
        re.search(r"半年度|半年报|上半年|20\d{2}-?H1", f"{compact_source}\n{compact_meta}", re.I)
    )
    if has_h1_semantic:
        masked_claim = re.sub(
            r"(?<=年)6(?=月末|月底)|(?<![\d.])6(?=月末|月底)",
            " ",
            masked_claim,
        )

    def _check_clause_ref(m: re.Match[str]) -> str:
        clause_no = m.group(1)
        if _contains_number(compact_source, clause_no) or (
            compact_meta and _contains_number(compact_meta, clause_no)
        ):
            return " " * len(m.group(0))
        return m.group(0)

    masked_claim = _CLAUSE_REF_RE.sub(_check_clause_ref, masked_claim)

    for num_m in _NUMERIC_LITERAL_RE.finditer(masked_claim):
        raw_num = num_m.group(2)
        unit = num_m.group(3) or ""
        plain = raw_num.replace(",", "")
        num_sign, _ = _infer_sign_from_context(masked_claim, num_m.start(), num_m.group(1))
        tail_after = masked_claim[num_m.end() :].lstrip()

        # 仅当 4 位年份明确紧跟“年”且在 section_title / file_name 中真实存在时允许元数据回退
        if (
            not unit
            and num_sign == 1
            and re.fullmatch(r"(?:19|20)\d{2}", plain)
            and tail_after.startswith("年")
            and compact_meta
            and _contains_number(compact_meta, plain)
        ):
            continue

        if _number_matches_source(plain, unit, compact_source, claim_sign=num_sign):
            if not (not unit and re.fullmatch(r"(?:19|20)\d{2}", plain)):
                direct_facts += 1
            continue
        # 兼容 PDF 序号粘连长编号（如 `1.11000025210200146705-XM001`）：
        # 仅针对 >= 10 位纯整数编号，允许其紧跟单数字序号点 `1.` 出现，防小数子串误放行。
        if (
            not unit
            and num_sign == 1
            and plain.isdigit()
            and len(plain) >= 10
            and re.search(
                r"(?:^|[^\d])[1-9]\." + re.escape(plain) + r"(?!\d)",
                compact_source,
            )
            is not None
        ):
            direct_facts += 1
            continue
        bt = _claim_base_and_tolerance(raw_num, unit, sign=num_sign)
        if bt is not None:
            if _within(bt[0], bt[1], source_values):
                if not (not unit and re.fullmatch(r"(?:19|20)\d{2}", plain)):
                    direct_facts += 1
                continue
            if _within(bt[0], bt[1], tool_vals):
                continue
        sign_prefix = "-" if num_sign < 0 and not raw_num.startswith("-") else ""
        return False, f"关键数值 {sign_prefix}{raw_num}{unit} 未在引用原文中锚定"

    return _finish_ok()


def _score_claim_against_source(norm_claim: str, norm_source: str) -> float:
    if not norm_claim or not norm_source:
        return 0.0
    partial = fuzz.partial_ratio(norm_claim, norm_source) / 100.0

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


_GROUNDING_Q_MAP: dict[str, str] = {
    "1": "Q1",
    "一": "Q1",
    "2": "Q2",
    "二": "Q2",
    "3": "Q3",
    "三": "Q3",
    "4": "Q4",
    "四": "Q4",
}
_GROUNDING_YTD9_RE = re.compile(
    r"(?:截至\s*(20\d{2})\s*年\s*9\s*月\s*30\s*日止九个月|"
    r"(20\d{2})\s*年?\s*(?:前三季度|首三季度|1\s*[-~—至到]\s*9\s*月))"
)
_GROUNDING_Q3_3M_RE = re.compile(r"截至\s*(20\d{2})\s*年\s*9\s*月\s*30\s*日止三个月")
_GROUNDING_QUARTER_RE = re.compile(
    r"(20\d{2})\s*年?\s*(?:第?([1-4一二三四])季度?|[-_/]?Q([1-4]))",
    re.IGNORECASE,
)
_GROUNDING_H1_RE = re.compile(
    r"(20\d{2})\s*年?\s*(?:半年度|上半年|中期|[-_/]?H1)",
    re.IGNORECASE,
)
_GROUNDING_H2_RE = re.compile(r"(20\d{2})\s*年?\s*(?:下半年|[-_/]?H2)", re.IGNORECASE)
_GROUNDING_FY_RE = re.compile(r"(20\d{2})\s*(?:年年度|年度|全年|[-_/]?FY)", re.IGNORECASE)
_GROUNDING_REL_YTD_RE = re.compile(r"本?年初至本?报告期期?末")
_GROUNDING_REL_CURR_RE = re.compile(r"本报告期(?:单季|末)?")
_GROUNDING_DUP_PAREN_PERIOD_RE = re.compile(r"(20\d{2}-[A-Z0-9]+)\s*[（(]\s*\1\s*[)）]")


def _canonicalize_periods_for_grounding(
    text: str,
    *,
    doc_fiscal_period: str | None = None,
) -> str:
    """
    在计算 fuzzy_score 前对财务期间表达做同义归一（如 2025年第三季度 <-> 2025-Q3 <-> 本报告期、
    2025年前三季度 <-> 2025-9M <-> 年初至报告期末），死守 0.55 底线而不降阈值，
    并严格保留年份区分（2024-Q3 绝不等于 2025-Q3）。
    """
    out = _GROUNDING_YTD9_RE.sub(lambda m: f"{m.group(1) or m.group(2)}-9M", text)
    out = _GROUNDING_Q3_3M_RE.sub(r"\1-Q3", out)
    out = _GROUNDING_QUARTER_RE.sub(
        lambda m: f"{m.group(1)}-{_GROUNDING_Q_MAP[m.group(2) or m.group(3)]}",
        out,
    )
    out = _GROUNDING_H1_RE.sub(r"\1-H1", out)
    out = _GROUNDING_H2_RE.sub(r"\1-H2", out)
    out = _GROUNDING_FY_RE.sub(r"\1-FY", out)

    if doc_fiscal_period:
        m_dp = re.match(r"^(\d{4})-(.+)$", doc_fiscal_period)
        if m_dp:
            dp_year, dp_suffix = m_dp.group(1), m_dp.group(2)
            ytd_target = f"{dp_year}-9M" if dp_suffix == "Q3" else doc_fiscal_period
            out = _GROUNDING_REL_YTD_RE.sub(ytd_target, out)
            out = _GROUNDING_REL_CURR_RE.sub(doc_fiscal_period, out)

    out = _GROUNDING_DUP_PAREN_PERIOD_RE.sub(r"\1", out)
    return out


def _compute_sentence_grounding_score(
    claim_sentence: str,
    raw_content: str,
    *,
    doc_fiscal_period: str | None = None,
) -> float:
    """
    仅针对原始 content（不含 context_prefix）计算句级词面锚定分（0.000 - 1.000）。
    结合 rapidfuzz partial_ratio 与实义分词覆盖率，兼顾正文原句与 Markdown 表格回答；
    在保持 0.55 底线不变的前提下，对期间同义表达做确定性归一，并在含长导语前缀时核验核心陈述分。
    """
    norm_claim = to_simplified_finance(_normalize_text(claim_sentence))
    norm_source = to_simplified_finance(_normalize_text(raw_content))
    if not norm_claim or not norm_source:
        return 0.0

    best = _score_claim_against_source(norm_claim, norm_source)
    canon_claim = _canonicalize_periods_for_grounding(
        norm_claim, doc_fiscal_period=doc_fiscal_period
    )
    canon_source = _canonicalize_periods_for_grounding(
        norm_source, doc_fiscal_period=doc_fiscal_period
    )
    if canon_claim != norm_claim or canon_source != norm_source:
        best = max(best, _score_claim_against_source(canon_claim, canon_source))

    stripped_core = _ATTRIBUTION_LEADIN_RE.sub("", norm_claim).strip()
    if (
        stripped_core
        and stripped_core != norm_claim
        and len(re.sub(r"\s+", "", stripped_core)) >= 8
    ):
        best = max(best, _score_claim_against_source(stripped_core, norm_source))
        canon_core = _canonicalize_periods_for_grounding(
            stripped_core, doc_fiscal_period=doc_fiscal_period
        )
        if canon_core != stripped_core or canon_source != norm_source:
            best = max(best, _score_claim_against_source(canon_core, canon_source))
    return best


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

        # 汇总同回答同文档同页（及同拆分表组）的已召回表头单位声明（如“单位：千元/万元/亿元”），
        # 仅用于同文档同页/同表组相邻表格块继承表级单位，严禁跨文档外溢。
        page_unit_context: dict[tuple[object, int], list[str]] = {}
        table_group_unit_context: dict[tuple[object, str], list[str]] = {}
        for ev in evidences:
            if (
                _TABLE_QIAN_CONTEXT_RE.search(ev.content)
                or _TABLE_WAN_CONTEXT_RE.search(ev.content)
                or _TABLE_BAIWAN_CONTEXT_RE.search(ev.content)
                or _TABLE_YI_CONTEXT_RE.search(ev.content)
            ):
                page_unit_context.setdefault((ev.doc_id, int(ev.page_num)), []).append(ev.content)
                if ev.table_group_id:
                    table_group_unit_context.setdefault(
                        (ev.doc_id, ev.table_group_id), []
                    ).append(ev.content)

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
            same_page_units_parts: list[str] = []
            for ev in valid_in_sentence:
                same_page_units_parts.extend(
                    page_unit_context.get((ev.doc_id, int(ev.page_num)), [])
                )
                if ev.table_group_id:
                    same_page_units_parts.extend(
                        table_group_unit_context.get((ev.doc_id, ev.table_group_id), [])
                    )
            same_page_unit_ctx = "\n".join(dict.fromkeys(same_page_units_parts))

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
                fact_counter: list[int] = []
                num_ok, num_err = _check_numeric_anchoring(
                    claim_text,
                    combined_raw_content,
                    metadata_year_text=combined_meta_year_text,
                    same_page_unit_context=same_page_unit_ctx,
                    tool_numbers=tool_numbers,
                    tool_codes=tool_codes,
                    fact_counter=fact_counter,
                )
                direct_fact_count = fact_counter[0] if fact_counter else 0
                # 2. 词面模糊锚定分（仅对原始 content；对期间同义表达先归一，死守 0.55 底线）
                ev_doc_period = infer_document_fiscal_period(ev.file_name)
                score_single = _compute_sentence_grounding_score(
                    claim_text, ev.content, doc_fiscal_period=ev_doc_period
                )
                score_combined = (
                    _compute_sentence_grounding_score(
                        claim_text, combined_raw_content, doc_fiscal_period=ev_doc_period
                    )
                    if len(valid_in_sentence) > 1
                    else score_single
                )
                fuzzy_score = max(score_single, score_combined)

                # 当句内含 >= 2 个非年份硬事实（金额/百分比/日期/编号）且全部通过原始 content
                # 确定性数值硬核验时，说明属于多指标表格改写总结句，适度放宽纯词面阈值至 0.42，
                # 避免表格转自然语言改写导致的假阳性误杀；纯文字/单数字句仍严守 min_fuzzy_score。
                effective_min_fuzzy = (
                    min(self._min_fuzzy_score, 0.42)
                    if (num_ok and direct_fact_count >= 2)
                    else self._min_fuzzy_score
                )

                verified = True
                drop_reason: str | None = None
                if not num_ok:
                    verified = False
                    drop_reason = f"NUMERIC_MISMATCH_IN_SOURCE: {num_err}"
                elif fuzzy_score < effective_min_fuzzy:
                    verified = False
                    drop_reason = (
                        f"LOW_SOURCE_GROUNDING({fuzzy_score:.3f}<{effective_min_fuzzy:.3f})"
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
