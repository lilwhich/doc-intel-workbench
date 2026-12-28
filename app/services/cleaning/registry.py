from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import cn2an

CleanerFunc = Callable[[str], str]

_WHITESPACE_RE = re.compile(r"\s+")
_CURRENCY_PREFIX_RE = re.compile(
    r"^(?:人民币|RMB|CNY|USD|EUR|HKD|JPY|US\$|HK\$|[¥￥$€])+\s*",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(r"(?:人民币|RMB|CNY|元整|圆整|元正|圆正|元|圆)$", re.IGNORECASE)
_NUMERIC_AMOUNT_RE = re.compile(
    r"^(?P<sign>[+-]?)\s*(?P<num>\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<scale>亿元|亿|万元|万|千元|千)?\s*(?:元|圆|人民币|RMB|CNY)?$",
    re.IGNORECASE,
)
_CHINESE_NUM_CHARS = set("零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億两")
_CHINESE_AMOUNT_RE = re.compile(
    r"^(?P<int_part>[零〇一二三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億两]+)?"
    r"(?:(?:元|圆)(?:整|正)?)?"
    r"(?:零)?(?:(?P<jiao>[零〇一二三四五六七八九壹贰叁肆伍陆柒捌玖])角)?"
    r"(?:零)?(?:(?P<fen>[零〇一二三四五六七八九壹贰叁肆伍陆柒捌玖])分)?"
    r"(?:整|正)?$"
)
_CHINESE_DIGIT_MAP: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "壹": 1,
    "贰": 2,
    "叁": 3,
    "肆": 4,
    "伍": 5,
    "陆": 6,
    "柒": 7,
    "捌": 8,
    "玖": 9,
}

_DATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?$"),
    re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$"),
    re.compile(r"^(\d{4})(\d{2})(\d{2})$"),
)

_PERIOD_DATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})[日号]?$"),
    re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$"),
)

_PERIOD_END_DATE_MAP: dict[tuple[int, int], str] = {
    (12, 31): "FY",
    (6, 30): "H1",
    (3, 31): "Q1",
    (9, 30): "Q3",
}

_CN_PERCENT_RE = re.compile(
    r"^百分之([零〇一二三四五六七八九十百千壹贰叁肆伍陆柒捌玖拾佰仟点\.0-9]+)$"
)
_PCT_NUMERIC_RE = re.compile(r"^(?P<sign>[+-]?)(?P<num>\d+(?:\.\d+)?)\s*%$")
_PLAIN_DECIMAL_RE = re.compile(r"^(?P<sign>[+-]?)(?P<num>\d+(?:\.\d+)?)$")

_QUARTER_MAP: dict[str, str] = {
    "1": "Q1",
    "一": "Q1",
    "壹": "Q1",
    "2": "Q2",
    "二": "Q2",
    "贰": "Q2",
    "3": "Q3",
    "三": "Q3",
    "叁": "Q3",
    "4": "Q4",
    "四": "Q4",
    "肆": "Q4",
}

_TWO_DECIMALS = Decimal("0.01")
_FOUR_DECIMALS = Decimal("0.0001")


def strip_whitespace(value: str) -> str:
    """去除首尾空白并将内部连续空白折叠为单个空格。"""
    return _WHITESPACE_RE.sub(" ", value).strip()


def normalize_cn_brackets(value: str) -> str:
    """将半角圆括号统一为中文全角括号，保持企业名称与条款表述一致。"""
    return value.replace("(", "（").replace(")", "）")


_BLANK_PLACEHOLDER_RE = re.compile(r"^[_＿\-—=~·/\\|\s（）()\[\]【】]+$")
_GENERIC_PARTY_ROLE_LABELS = frozenset(
    {
        "甲方",
        "乙方",
        "丙方",
        "丁方",
        "出卖人",
        "买受人",
        "采购方",
        "采购人",
        "供应方",
        "供应商",
        "委托方",
        "受托方",
        "发包方",
        "发包人",
        "承包方",
        "承包人",
        "消费者",
        "服务方",
        "空白",
        "待填",
        "待填写",
        "未填写",
        "无",
    }
)
_TEMPLATE_PARTY_ROLE_RE = re.compile(
    r"^(?:[^\s:：]{1,16}[（(](?:以下)?简称[甲乙丙丁]方[)）]|"
    r"[甲乙丙丁]方[（(][^）)]{1,16}[)）])$"
)


def reject_blank_template_label(value: str) -> str:
    """
    拦截空白示范合同模板中仅提取到角色栏位标签/下划线占位符的伪主体名称
    （如“消费者（以下简称甲方）：”、“甲方（买受人）”、“______”），触发 TIER1 人工复核。
    """
    text = strip_whitespace(value)
    if not text:
        raise ValueError("合同主体名称为空")
    if text.endswith((":", "：")):
        raise ValueError(f"检测到以冒号结尾的空白模板栏位标签，缺少实际主体名称：{text}")
    if _BLANK_PLACEHOLDER_RE.fullmatch(text):
        raise ValueError(f"检测到空白占位符，缺少实际主体名称：{text}")
    compact = re.sub(r"\s+", "", text)
    if compact in _GENERIC_PARTY_ROLE_LABELS or _TEMPLATE_PARTY_ROLE_RE.fullmatch(compact):
        raise ValueError(f"检测到空白示范合同角色标签，缺少实际主体名称：{text}")
    return text


def to_upper_ascii(value: str) -> str:
    """去除内部空格并将 ASCII 字母转为大写（用于合同编号等）。"""
    return re.sub(r"\s+", "", value).upper()


def _parse_chinese_integer_to_decimal(text: str) -> Decimal:
    """借助 cn2an 将中文大写/小写整数安全转为精确 Decimal（严禁使用 float）。"""
    normalized = text.replace("〇", "零").replace("萬", "万").replace("億", "亿")
    if not normalized or not all(ch in _CHINESE_NUM_CHARS for ch in normalized):
        raise ValueError(f"无法解析中文金额整数部分：{text}")
    try:
        converted = cn2an.cn2an(normalized, "smart")
    except Exception as exc:
        raise ValueError(f"中文数字解析失败：{text}") from exc
    if isinstance(converted, int):
        return Decimal(converted)
    # 若返回小数，先通过精确字符串转换
    try:
        return Decimal(str(converted))
    except InvalidOperation as exc:
        raise ValueError(f"中文数字转换 Decimal 失败：{text}") from exc


def _parse_amount_to_decimal(
    raw: str,
    *,
    allow_negative: bool,
    quantize_exp: Decimal,
) -> Decimal:
    text = strip_whitespace(raw)
    if not text:
        raise ValueError("金额文本为空")

    # 会计括号表示负数，例如 (1,234.56) 或 （1,234.56）
    is_accounting_neg = False
    if (text.startswith("(") and text.endswith(")")) or (
        text.startswith("（") and text.endswith("）")
    ):
        is_accounting_neg = True
        text = text[1:-1].strip()

    # 剥离币种前缀与常见装饰词
    text = re.sub(r"^(?:大写|小写|计|合计|总计)[:：]?\s*", "", text)
    text = _CURRENCY_PREFIX_RE.sub("", text).strip()
    if not text:
        raise ValueError(f"无法解析金额：{raw}")

    # 严禁多个符号或非法负号（如 --100, +-50, 100-50）
    if re.search(r"[+-]{2,}", text):
        raise ValueError(f"金额包含非法符号：{raw}")

    if is_accounting_neg:
        if text.startswith(("+", "-")):
            raise ValueError(f"金额符号重复冲突：{raw}")
        text = f"-{text}"

    # 1. 尝试阿拉伯数字（支持千分位 + 万元/亿元换算）
    num_match = _NUMERIC_AMOUNT_RE.match(text)
    if num_match:
        sign = num_match.group("sign")
        if sign == "-" and not allow_negative:
            raise ValueError(f"金额不允许为负数：{raw}")
        num_str = num_match.group("num").replace(",", "")
        try:
            amount = Decimal(num_str)
        except InvalidOperation as exc:
            raise ValueError(f"无法解析数字金额：{raw}") from exc

        scale = (num_match.group("scale") or "").strip()
        if scale in {"亿", "亿元"}:
            amount *= Decimal("100000000")
        elif scale in {"万", "万元"}:
            amount *= Decimal("10000")
        elif scale in {"千", "千元"}:
            amount *= Decimal("1000")

        if sign == "-":
            amount = -amount
        return amount.quantize(quantize_exp, rounding=ROUND_HALF_UP)

    # 2. 尝试中文大写/小写金额（如 人民币壹佰贰拾捌万伍仟元整、壹佰元伍角叁分）
    cn_sign = Decimal("1")
    cn_text = re.sub(r"\s+", "", text)
    if cn_text.startswith(("负", "-")):
        if not allow_negative:
            raise ValueError(f"金额不允许为负数：{raw}")
        cn_sign = Decimal("-1")
        cn_text = cn_text[1:]

    # 去掉“万元整”里的特殊组合：例如 “壹佰贰拾捌万伍仟元整” -> 正常进正则；
    # 若为 “伍佰万元整” -> int_part="伍佰万"，也能正常进正则
    cn_match = _CHINESE_AMOUNT_RE.match(cn_text)
    if cn_match and (
        cn_match.group("int_part") or cn_match.group("jiao") or cn_match.group("fen")
    ):
        total = Decimal("0")
        int_part = cn_match.group("int_part")
        if int_part:
            total += _parse_chinese_integer_to_decimal(int_part)
        jiao = cn_match.group("jiao")
        if jiao:
            total += Decimal(_CHINESE_DIGIT_MAP[jiao]) * Decimal("0.1")
        fen = cn_match.group("fen")
        if fen:
            total += Decimal(_CHINESE_DIGIT_MAP[fen]) * Decimal("0.01")
        total *= cn_sign
        return total.quantize(quantize_exp, rounding=ROUND_HALF_UP)

    raise ValueError(f"无法解析金额文本：{raw}")


def parse_cn_or_numeric_amount(value: str) -> str:
    """
    合同金额纯函数清洗器：
    兼容千分位、币种符号、万/亿单位换算与中文大写金额，输出精确到 0.01 元的 Decimal 字符串。
    严禁负数、非法负号或乱码。
    """
    dec = _parse_amount_to_decimal(value, allow_negative=False, quantize_exp=_TWO_DECIMALS)
    return format(dec, "f")


_METRIC_PERCENT_RE = re.compile(
    r"^(?P<sign>[+-]?)\s*(?P<num>\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*[%％]$"
)


def parse_metric_number(value: str) -> str:
    """
    财务报表指标数值清洗器：
    兼容千分位、负数、会计括号负数、万/亿/千换算以及百分比比率指标（如 11.16%、-3.46%），
    输出精确到 0.0001 的 Decimal 字符串。
    """
    text = strip_whitespace(value)
    if text:
        is_acct_neg = (text.startswith("(") and text.endswith(")")) or (
            text.startswith("（") and text.endswith("）")
        )
        inner = text[1:-1].strip() if is_acct_neg else text
        pct_m = _METRIC_PERCENT_RE.match(inner)
        if pct_m:
            if is_acct_neg and pct_m.group("sign"):
                raise ValueError(f"比率符号重复冲突：{value}")
            try:
                dec = Decimal(pct_m.group("num").replace(",", ""))
            except InvalidOperation as exc:
                raise ValueError(f"无法解析百分比指标：{value}") from exc
            if is_acct_neg or pct_m.group("sign") == "-":
                dec = -dec
            return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")
    dec = _parse_amount_to_decimal(value, allow_negative=True, quantize_exp=_FOUR_DECIMALS)
    return format(dec, "f")


def raw_amount_has_scale_unit(raw_value: str | None) -> bool:
    """判断原始数值字符串自身是否已内嵌 万/亿/千 量级后缀，避免二次乘数放大。"""
    if not raw_value:
        return False
    return bool(re.search(r"[万亿千]", raw_value))


def detect_monetary_unit_multiplier(raw_unit: str | None) -> tuple[Decimal, str] | None:
    """
    识别财务报表计量单位对应的基准换算倍数（以 CNY 为基准）。
    返回 (multiplier, normalized_unit)；若非金额型单位返回 None。
    """
    if not raw_unit:
        return None
    compact = re.sub(r"\s+", "", raw_unit).upper()
    if compact in {"亿元", "亿元人民币", "亿RMB", "亿CNY", "人民币亿元"}:
        return Decimal("100000000"), "CNY"
    if compact in {"万元", "万元人民币", "万RMB", "万CNY", "人民币万元"}:
        return Decimal("10000"), "CNY"
    if compact in {"千元", "千元人民币", "人民币千元"}:
        return Decimal("1000"), "CNY"
    if compact in {"元", "圆", "人民币", "人民币元", "RMB", "CNY", "¥", "￥"}:
        return Decimal("1"), "CNY"
    return None


_TABLE_UNIT_HEADER_RE = re.compile(
    r"(?:(?:计量|金额)?单位\s*[:：]\s*(?:人民币\s*)?|"
    r"[（(]\s*(?:单位\s*[:：]\s*)?(?:人民币\s*)?)"
    r"(亿元|万元|千元|元)(?!\s*/)"
)
_METRIC_NAME_UNIT_SUFFIX_RE = re.compile(r"[（(]\s*(?:人民币\s*)?(亿元|万元|千元)\s*[)）]")


def detect_table_context_monetary_unit(text: str | None) -> tuple[Decimal, str] | None:
    """
    从表格表头、紧邻短表头块或指标名称中确定性识别唯一显式金额量级单位。
    返回 (multiplier, raw_unit_label)，如 (Decimal('10000'), '万元')；
    若文本同时出现互相冲突的显式单位（如同时含“单位：元”和“单位：万元”）则返回 None。
    """
    if not text:
        return None
    found_labels: set[str] = set()
    for m in _TABLE_UNIT_HEADER_RE.finditer(text):
        found_labels.add(m.group(1))
    for m in _METRIC_NAME_UNIT_SUFFIX_RE.finditer(text):
        found_labels.add(m.group(1))
    if len(found_labels) != 1:
        return None
    label = next(iter(found_labels))
    mult_info = detect_monetary_unit_multiplier(label)
    if mult_info is None:
        return None
    return mult_info[0], label


_DOC_HALF_YEAR_RE = re.compile(r"(20\d{2})\s*年?\s*(?:半年度报告|半年报|半年度|中报|中期报告|H1)")
_DOC_QUARTER_RE = re.compile(
    r"(20\d{2})\s*年?\s*(?:第?([1-4一二三四])季度|[-_]?Q([1-4]))",
    re.IGNORECASE,
)
_DOC_ANNUAL_RE = re.compile(r"(20\d{2})\s*年?\s*(?:年度报告|年报|年度|FY)", re.IGNORECASE)

_RELATIVE_CURRENT_PERIODS = frozenset(
    {"本报告期", "本报告期末", "报告期", "报告期末", "本期", "本期末"}
)
_RELATIVE_PRIOR_FY_PERIODS = frozenset({"上年度末", "上年期末", "上年末", "上年度"})


def infer_document_fiscal_period(file_name: str) -> str | None:
    """从财报文件名确定性推断唯一基准报告期（半年度/季度优先于年度，避免“2024年半年度”误判）。"""
    compact = re.sub(r"\s+", "", file_name or "")
    if not compact:
        return None
    m_h1 = _DOC_HALF_YEAR_RE.search(compact)
    if m_h1:
        return f"{m_h1.group(1)}-H1"
    m_q = _DOC_QUARTER_RE.search(compact)
    if m_q:
        q_raw = m_q.group(2) or m_q.group(3)
        if q_raw and q_raw in _QUARTER_MAP:
            return f"{m_q.group(1)}-{_QUARTER_MAP[q_raw]}"
    m_fy = _DOC_ANNUAL_RE.search(compact)
    if m_fy:
        return f"{m_fy.group(1)}-FY"
    return None


_YEARLESS_QUARTER_RE = re.compile(
    r"^(?:第?([1-4一二三四壹贰叁肆])季度?|Q([1-4]))$",
    re.IGNORECASE,
)


def resolve_relative_fiscal_period(raw_period: str | None, doc_period: str | None) -> str | None:
    """
    将“本报告期/本报告期末/上年度末”及无年份季度标签（“第一季度”..“第四季度”、“Q1”..“Q4”）
    基于文档基准报告期做确定性归一化。
    """
    if not raw_period or not doc_period:
        return None
    compact = re.sub(r"\s+", "", raw_period)
    if compact in _RELATIVE_CURRENT_PERIODS:
        return doc_period
    m_year = re.match(r"^(\d{4})-", doc_period)
    if compact in _RELATIVE_PRIOR_FY_PERIODS and m_year:
        return f"{int(m_year.group(1)) - 1}-FY"
    m_q = _YEARLESS_QUARTER_RE.fullmatch(compact)
    if m_q and m_year:
        q_raw = m_q.group(1) or m_q.group(2)
        if q_raw and q_raw in _QUARTER_MAP:
            return f"{m_year.group(1)}-{_QUARTER_MAP[q_raw]}"
    return None


def parse_cn_date(value: str) -> str:
    """解析常见中文与分隔符日期为标准 ISO YYYY-MM-DD，拒绝不存在的日历日期。"""
    text = strip_whitespace(value)
    if not text:
        raise ValueError("日期文本为空")

    for pattern in _DATE_PATTERNS:
        m = pattern.match(text)
        if m:
            year = int(m.group(1))
            month = int(m.group(2))
            day = int(m.group(3))
            try:
                parsed = date(year, month, day)
            except ValueError as exc:
                raise ValueError(f"非法日历日期：{value}") from exc
            return parsed.isoformat()

    raise ValueError(f"无法解析日期格式：{value}")


def parse_percentage_to_decimal(value: str) -> str:
    """
    税率/比率纯函数清洗器：
    兼容 6%、13.0%、百分之六、百分之十三、0.06 等写法，统一标准化为 4 位小数 Decimal。
    """
    text = re.sub(r"\s+", "", value)
    if not text:
        raise ValueError("税率/比率文本为空")

    pct_match = _PCT_NUMERIC_RE.match(text)
    if pct_match:
        if pct_match.group("sign") == "-":
            raise ValueError(f"税率不能为负数：{value}")
        raw_num = Decimal(pct_match.group("num"))
        dec = raw_num / Decimal("100")
        if dec < Decimal("0") or dec > Decimal("1"):
            raise ValueError(f"税率超出 [0, 1] 合法范围：{value}")
        return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")

    cn_match = _CN_PERCENT_RE.match(text)
    if cn_match:
        body = cn_match.group(1).replace("〇", "零")
        if "点" in body:
            int_s, frac_s = body.split("点", 1)
            int_val = _parse_chinese_integer_to_decimal(int_s) if int_s else Decimal("0")
            frac_digits = "".join(
                str(_CHINESE_DIGIT_MAP[c]) for c in frac_s if c in _CHINESE_DIGIT_MAP
            )
            if len(frac_digits) != len(frac_s):
                raise ValueError(f"无法解析中文百分比小数部分：{value}")
            raw_num = Decimal(f"{int_val}.{frac_digits}")
        elif re.fullmatch(r"\d+(?:\.\d+)?", body):
            raw_num = Decimal(body)
        else:
            raw_num = _parse_chinese_integer_to_decimal(body)
        dec = raw_num / Decimal("100")
        if dec < Decimal("0") or dec > Decimal("1"):
            raise ValueError(f"税率超出 [0, 1] 合法范围：{value}")
        return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")

    plain_match = _PLAIN_DECIMAL_RE.match(text)
    if plain_match:
        if plain_match.group("sign") == "-":
            raise ValueError(f"税率不能为负数：{value}")
        dec = Decimal(plain_match.group("num"))
        if dec < Decimal("0") or dec > Decimal("1"):
            raise ValueError(f"小数字面税率超出 [0, 1] 合法范围：{value}")
        return format(dec.quantize(_FOUR_DECIMALS, rounding=ROUND_HALF_UP), "f")

    raise ValueError(f"无法解析税率/比率：{value}")


def normalize_currency(value: str) -> str:
    text = re.sub(r"\s+", "", value).upper()
    if text in {"人民币", "RMB", "CNY", "元", "圆", "¥", "￥"}:
        return "CNY"
    if text in {"美元", "美金", "USD", "$", "US$"}:
        return "USD"
    if text in {"欧元", "EUR", "€"}:
        return "EUR"
    if text in {"港币", "港元", "HKD", "HK$"}:
        return "HKD"
    if text in {"日元", "JPY"}:
        return "JPY"
    return text


def normalize_fiscal_period(value: str) -> str:
    """
    报表周期标准化：
    - 2025年度 / 2025年报 / 2025年 / 2025-FY / FY2025 -> 2025-FY
    - 2026年第一季度 / 2026Q1 / 2026-Q1 -> 2026-Q1
    - 2025年半年度 / 2025年中报 / 2025H1 -> 2025-H1
    - 资产负债表期末时点日期（仅允许标准季末/半年度末/年末合法日历日期）：
      YYYY年12月31日 -> YYYY-FY, YYYY年6月30日 -> YYYY-H1,
      YYYY年3月31日 -> YYYY-Q1, YYYY年9月30日 -> YYYY-Q3（兼容 - / .）
    - 2026年03月 / 2026-03 -> 2026-03
    """
    text = re.sub(r"\s+", "", value).upper()
    if not text:
        raise ValueError("会计期间为空")

    # 资产负债表期末时点日期（先校验合法日历日期，且仅放行标准季末/半年度末/年末）
    for period_date_pat in _PERIOD_DATE_PATTERNS:
        dm = period_date_pat.fullmatch(text)
        if dm:
            year = int(dm.group(1))
            month = int(dm.group(2))
            day = int(dm.group(3))
            try:
                date(year, month, day)
            except ValueError as exc:
                raise ValueError(f"非法会计期间日期：{value}") from exc
            period_suffix = _PERIOD_END_DATE_MAP.get((month, day))
            if period_suffix is None:
                raise ValueError(f"非季末/半年度末/年末普通日期不能作为会计期间：{value}")
            return f"{year}-{period_suffix}"

    # 季度：2026年第一季度 / 2026年1季度 / 2026Q1 / 2026-Q1
    q_cn = re.fullmatch(r"(\d{4})年?第?([1-4一二三四壹贰叁肆])季度?", text)
    if q_cn:
        return f"{q_cn.group(1)}-{_QUARTER_MAP[q_cn.group(2)]}"
    q_en = re.fullmatch(r"(\d{4})[-_/]?Q([1-4])", text)
    if q_en:
        return f"{q_en.group(1)}-Q{q_en.group(2)}"

    # 半年度（含半年度末/上半年末/年中报末）
    h1 = re.fullmatch(
        r"(\d{4})(?:年半年度末|年半年度|年中报末|年中报|年上半年末|年上半年|年中期|上半年末|上半年|半年度末|半年度|[-_/]?H1)",
        text,
    )
    if h1:
        return f"{h1.group(1)}-H1"
    h2 = re.fullmatch(r"(\d{4})(?:年下半年|下半年|[-_/]?H2)", text)
    if h2:
        return f"{h2.group(1)}-H2"

    # 月度
    m_match = re.fullmatch(r"(\d{4})(?:年|[-/.])(\d{1,2})月?", text)
    if m_match:
        month = int(m_match.group(2))
        if 1 <= month <= 12:
            return f"{m_match.group(1)}-{month:02d}"
        raise ValueError(f"非法月份期间：{value}")

    # 年度（含资产负债表常见“YYYY年末/年底/年期末”）
    fy = re.fullmatch(
        r"(?:(\d{4})(?:年年度|年度|年报|年末|年底|年期末|年|[-_/]?FY)|FY[-_/]?(\d{4}))",
        text,
    )
    if fy:
        year = fy.group(1) or fy.group(2)
        return f"{year}-FY"

    raise ValueError(f"无法解析会计期间：{value}")


def normalize_metric_unit(value: str) -> str:
    """报表计量单位归一化：人民币金额型单位统一映射为基准单位 CNY。"""
    text = strip_whitespace(value)
    if not text:
        return "CNY"
    monetary = detect_monetary_unit_multiplier(text)
    if monetary is not None:
        return monetary[1]

    compact = re.sub(r"\s+", "", text)
    if compact in {"%", "％", "百分比", "百分点"}:
        return "%"
    if compact in {"元/股", "人民币元/股"}:
        return "CNY/SHARE"
    if compact in {"股", "万股"}:
        return "SHARES"
    if compact in {"人", "名"}:
        return "HEADCOUNT"
    return compact.upper()


CLEANER_REGISTRY: dict[str, CleanerFunc] = {
    "strip_whitespace": strip_whitespace,
    "normalize_cn_brackets": normalize_cn_brackets,
    "reject_blank_template_label": reject_blank_template_label,
    "to_upper_ascii": to_upper_ascii,
    "parse_cn_or_numeric_amount": parse_cn_or_numeric_amount,
    "parse_metric_number": parse_metric_number,
    "parse_cn_date": parse_cn_date,
    "parse_percentage_to_decimal": parse_percentage_to_decimal,
    "normalize_currency": normalize_currency,
    "normalize_fiscal_period": normalize_fiscal_period,
    "normalize_metric_unit": normalize_metric_unit,
}


def get_cleaner(name: str) -> CleanerFunc:
    func = CLEANER_REGISTRY.get(name)
    if func is None:
        raise KeyError(f"未注册的清洗器：{name}")
    return func
