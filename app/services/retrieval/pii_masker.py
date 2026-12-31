"""问答输出层上下文感知 PII 脱敏中间件（纯函数 + 流式滚动防泄漏过滤器）。

设计铁律：
1. 严禁在入库切片层抹除原文，严禁在 CitationVerifier 之前脱敏；
2. 仅在候选号段前后 ±25 字符窗口内出现对应敏感锚词时才执行掩码，防误杀合同编号、
   统一社会信用代码、大额财务金额与日期；
3. 流式 SSE 推送端通过滚动尾缓冲确保任何中间 delta 帧都不泄漏明文 PII，
   同时对不含待定数字/敏感号段的普通文本保持零额外延迟透传。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.schemas.chat import CitationsSummary, SQLResultSnapshot

CONTEXT_WINDOW_CHARS = 25
STREAM_HOLD_WINDOW_CHARS = 40
_STREAM_HISTORY_MAX_CHARS = 80

# 1. 敏感锚词（覆盖简繁体与常见中英文标签）
_ID_CARD_ANCHOR_RE = re.compile(
    r"(?:身份证|身份證|证件号|證件號|公民身份号码|公民身份號碼)"
)
_PHONE_ANCHOR_RE = re.compile(
    r"(?:手机|手機|电话|電話|座机|座機|固话|固話|办公电话|辦公電話"
    r"|联系方式|聯繫方式|联系电话|聯繫電話|联系人|聯繫人"
    r"|传真|傳真"
    r"|(?<![A-Za-z])(?:Tel|Phone|Mobile|Fax)(?![A-Za-z]))",
    re.IGNORECASE,
)
_BANK_ANCHOR_RE = re.compile(
    r"(?:账号|賬號|开户行|開戶行|开户银行|開戶銀行|银行账|銀行賬"
    r"|卡号|卡號|收款账户|收款賬戶|付款账户|付款賬戶|户名|戶名)"
)

# 2. 显式排除标签（同一子句内若比敏感锚词更贴近数字，严禁误杀）
_EXCLUSION_LABEL_RE = re.compile(
    r"(?:统一社会信用代码|統一社會信用代碼|社会信用代码|信用代码|信用代碼"
    r"|纳税人识别号|納稅人識別號|税号|稅號"
    r"|合同编号|合同編號|项目编号|項目編號|采购编号|採購編號|招标编号|招標編號|预算编号|預算編號"
    r"|金额|金額|总价|總價|预算|預算|营业收入|營業收入|净利润|淨利潤|总资产|總資產"
    r"|人民币|人民幣|(?<![A-Za-z])(?:CNY|RMB)(?![A-Za-z]))",
    re.IGNORECASE,
)
_CLAUSE_SEP_RE = re.compile(r"[\n\r。；;，,|｜]")
_TRAILING_AMOUNT_UNIT_RE = re.compile(
    r"^\s*(?:元|万元|萬元|亿元|億元|百万元|百萬元|千元|CNY|RMB|%)",
    re.IGNORECASE,
)
_COMPOUND_CODE_PREFIX_RE = re.compile(r"[A-Za-z0-9][-_/.]$")
_COMPOUND_CODE_SUFFIX_RE = re.compile(r"^[-_/][A-Za-z0-9]")

# 3. 候选敏感号段正则（严格排除小数点/千分位与含字母编号）
_ID_CARD_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9.,])[1-9]\d{5}(?:19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"
    r"(?![A-Za-z0-9]|\.\d|,\d)"
)
_PHONE_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9.,])1[3-9]\d(?:[ -]?\d){8}(?![A-Za-z0-9]|\.\d|,\d)"
)
_LANDLINE_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9.,])"
    r"(?:[(（](?:010|02\d|0[3-9]\d{2})[)）][-－ ]?|(?:010|02\d|0[3-9]\d{2})[-－ ]?)"
    r"\d{7,8}"
    r"(?:[-－]\d{1,6}(?![-－]\d)| (?!0\d{2,3}[-－])\d{1,6}(?![-－]\d))?"
    r"(?![A-Za-z0-9]|\.\d|,\d)"
)
_LANDLINE_PARTS_RE = re.compile(
    r"^([(（]?(?:010|02\d|0[3-9]\d{2})[)）]?[-－ ]?)(\d{7,8})((?:[-－ ]\d{1,6})?)$"
)
_BANK_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9.,])\d(?:[ -]?\d){11,21}(?![A-Za-z0-9]|\.\d|,\d)"
)

# 流式尾部可能尚未收口的数字序列（含小数点/逗号防拆包误伤金额、含空格/连字符防拆包漏脱敏）
_TRAILING_DIGIT_RUN_RE = re.compile(r"\d[\d \-－.,]*$")


@dataclass(slots=True)
class PIIMaskResult:
    text: str
    redacted_count: int = 0
    counts_by_type: dict[str, int] = field(default_factory=dict)


def _has_anchor_in_window(
    full_text: str,
    start: int,
    end: int,
    anchor_re: re.Pattern[str],
    *,
    window: int = CONTEXT_WINDOW_CHARS,
) -> bool:
    left = full_text[max(0, start - window) : start]
    right = full_text[end : min(len(full_text), end + window)]
    return bool(anchor_re.search(left) or anchor_re.search(right))


def _is_excluded_non_pii_span(
    full_text: str,
    start: int,
    end: int,
    anchor_re: re.Pattern[str],
) -> bool:
    """防误杀守卫：排除复合字母编号、财务金额单位与同子句更贴近的信用代码/合同编号标签。"""
    prefix_slice = full_text[max(0, start - 4) : start]
    if _COMPOUND_CODE_PREFIX_RE.search(prefix_slice):
        return True
    suffix_slice = full_text[end : min(len(full_text), end + 16)]
    if _COMPOUND_CODE_SUFFIX_RE.match(suffix_slice):
        return True
    if _TRAILING_AMOUNT_UNIT_RE.match(suffix_slice):
        return True

    # 检查当前子句（最近一次句读/换行/表格分隔符之后）内是否存在比敏感锚词更贴近数字的排除标签
    clause_lookback = full_text[max(0, start - CONTEXT_WINDOW_CHARS) : start]
    sep_matches = list(_CLAUSE_SEP_RE.finditer(clause_lookback))
    same_clause_left = (
        clause_lookback[sep_matches[-1].end() :] if sep_matches else clause_lookback
    )
    excl_matches = list(_EXCLUSION_LABEL_RE.finditer(same_clause_left))
    if excl_matches:
        last_excl_end = excl_matches[-1].end()
        anchor_matches = list(anchor_re.finditer(same_clause_left))
        last_anchor_end = anchor_matches[-1].end() if anchor_matches else -1
        if last_excl_end > last_anchor_end:
            return True

    return False


def _mask_with_offset(
    full_text: str,
    *,
    mask_from_offset: int = 0,
    enabled: bool = True,
) -> PIIMaskResult:
    target_text = full_text[mask_from_offset:]
    if not enabled or not target_text:
        return PIIMaskResult(text=target_text, redacted_count=0, counts_by_type={})

    accepted: list[tuple[int, int, str, str]] = []

    def _overlaps_existing(s: int, e: int) -> bool:
        return any(not (e <= es or s >= ee) for es, ee, _, _ in accepted)

    # 1. 18 位身份证号（优先于银行账号匹配，避免 18 位纯数字身份证被误归为银行账号）
    for m in _ID_CARD_CANDIDATE_RE.finditer(full_text):
        s, e = m.start(), m.end()
        if s < mask_from_offset or _overlaps_existing(s, e):
            continue
        if not _has_anchor_in_window(full_text, s, e, _ID_CARD_ANCHOR_RE):
            continue
        if _is_excluded_non_pii_span(full_text, s, e, _ID_CARD_ANCHOR_RE):
            continue
        raw = m.group(0)
        accepted.append((s, e, "id_card", f"**************{raw[-4:]}"))

    # 2. 中国大陆 11 位手机号（支持空格或连字符分隔）
    for m in _PHONE_CANDIDATE_RE.finditer(full_text):
        s, e = m.start(), m.end()
        if s < mask_from_offset or _overlaps_existing(s, e):
            continue
        digits = re.sub(r"[ -]", "", m.group(0))
        if len(digits) != 11:
            continue
        if not _has_anchor_in_window(full_text, s, e, _PHONE_ANCHOR_RE):
            continue
        if _is_excluded_non_pii_span(full_text, s, e, _PHONE_ANCHOR_RE):
            continue
        accepted.append((s, e, "phone", f"*******{digits[-4:]}"))

    # 2b. 中国固定电话/座机号与传真号（区号 + 7~8 位号码 + 可选分机号，保留区号、后 4 位与分机号）
    for m in _LANDLINE_CANDIDATE_RE.finditer(full_text):
        s, e = m.start(), m.end()
        if s < mask_from_offset or _overlaps_existing(s, e):
            continue
        if not _has_anchor_in_window(full_text, s, e, _PHONE_ANCHOR_RE):
            continue
        if _is_excluded_non_pii_span(full_text, s, e, _PHONE_ANCHOR_RE):
            continue
        raw = m.group(0)
        m_parts = _LANDLINE_PARTS_RE.match(raw)
        if not m_parts:
            continue
        prefix_area, local_num, ext_part = (
            m_parts.group(1),
            m_parts.group(2),
            m_parts.group(3),
        )
        accepted.append((s, e, "phone", f"{prefix_area}****{local_num[-4:]}{ext_part}"))

    # 3. 12-22 位银行账号（支持单个空格或连字符分隔）
    for m in _BANK_CANDIDATE_RE.finditer(full_text):
        s, e = m.start(), m.end()
        if s < mask_from_offset or _overlaps_existing(s, e):
            continue
        digits = re.sub(r"[ -]", "", m.group(0))
        if not (12 <= len(digits) <= 22):
            continue
        if not _has_anchor_in_window(full_text, s, e, _BANK_ANCHOR_RE):
            continue
        if _is_excluded_non_pii_span(full_text, s, e, _BANK_ANCHOR_RE):
            continue
        accepted.append((s, e, "bank_account", f"****{digits[-4:]}"))

    if not accepted:
        return PIIMaskResult(text=target_text, redacted_count=0, counts_by_type={})

    accepted.sort(key=lambda item: item[0])
    out_parts: list[str] = []
    counts: dict[str, int] = {}
    cursor = mask_from_offset
    for s, e, pii_type, replacement in accepted:
        if s > cursor:
            out_parts.append(full_text[cursor:s])
        out_parts.append(replacement)
        counts[pii_type] = counts.get(pii_type, 0) + 1
        cursor = e
    if cursor < len(full_text):
        out_parts.append(full_text[cursor:])

    return PIIMaskResult(
        text="".join(out_parts),
        redacted_count=len(accepted),
        counts_by_type=counts,
    )


def mask_pii(text: str, *, enabled: bool = True) -> PIIMaskResult:
    """对问答输出文本执行上下文感知 PII 脱敏（保留后 4 位），返回脱敏文本与脱敏计数。"""
    return _mask_with_offset(text, mask_from_offset=0, enabled=enabled)


def mask_citations_summary(
    summary: CitationsSummary,
    *,
    enabled: bool = True,
) -> CitationsSummary:
    """在 CitationVerifier 完成后对引用摘要 quote 脱敏，避免 citations/trace 泄漏明文 PII。"""
    if not enabled or not summary.citations:
        return summary
    masked_items = []
    changed = False
    for item in summary.citations:
        if item.quote:
            res = mask_pii(item.quote, enabled=True)
            if res.redacted_count > 0:
                changed = True
                masked_items.append(item.model_copy(update={"quote": res.text}))
                continue
        masked_items.append(item)
    if not changed:
        return summary
    return summary.model_copy(update={"citations": masked_items})


def mask_sql_results(
    sql_results: list[SQLResultSnapshot],
    *,
    enabled: bool = True,
) -> list[SQLResultSnapshot]:
    """对 Agent 返回的 SQL 表格字符串单元格执行上下文感知脱敏，防止台账备注/条款列透出明文 PII。"""
    if not enabled or not sql_results:
        return sql_results
    masked_snapshots: list[SQLResultSnapshot] = []
    for snap in sql_results:
        new_rows: list[dict[str, object]] = []
        snap_changed = False
        for row in snap.rows:
            new_row = dict(row)
            for col, val in row.items():
                if isinstance(val, str) and val:
                    prefix = f"{col}："
                    res = _mask_with_offset(
                        f"{prefix}{val}",
                        mask_from_offset=len(prefix),
                        enabled=True,
                    )
                    if res.redacted_count > 0:
                        new_row[col] = res.text
                        snap_changed = True
            new_rows.append(new_row)
        if snap_changed:
            masked_snapshots.append(snap.model_copy(update={"rows": new_rows}))
        else:
            masked_snapshots.append(snap)
    return masked_snapshots


class StreamingPIIMasker:
    """
    流式 SSE 防泄漏脱敏过滤器：
    - 维护已输出前缀窗口（_history）用于识别跨分片的前置锚词；
    - 仅在尾部存在尚未收口的数字序列，或存在距离末尾 < 40 字符的未脱敏候选号段（等待后置锚词）时
      扣留不安全尾部；普通非敏感正文立即可 flush，确保流式延迟与事件序列不受影响。
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        hold_window_chars: int = STREAM_HOLD_WINDOW_CHARS,
    ) -> None:
        self._enabled = enabled
        self._hold_window = max(CONTEXT_WINDOW_CHARS + 10, hold_window_chars)
        self._history = ""
        self._pending = ""
        self.redacted_count = 0
        self.counts_by_type: dict[str, int] = {}

    def _accumulate(self, res: PIIMaskResult) -> None:
        if res.redacted_count > 0:
            self.redacted_count += res.redacted_count
            for k, v in res.counts_by_type.items():
                self.counts_by_type[k] = self.counts_by_type.get(k, 0) + v

    def _find_safe_flush_end(self, pending: str) -> int:
        safe_end = len(pending)

        # 1. 若末尾存在可能继续拼接的数字串（或带空格/连字符的数字串），从其起点起扣留
        trailing_m = _TRAILING_DIGIT_RUN_RE.search(pending)
        if trailing_m is not None:
            safe_end = min(safe_end, trailing_m.start())

        # 2. 已收口但未命中前置锚词的候选敏感号段：距尾部 < hold_window 时扣留以等后置锚词
        combined = self._history + pending
        offset = len(self._history)
        for pattern in (
            _ID_CARD_CANDIDATE_RE,
            _PHONE_CANDIDATE_RE,
            _LANDLINE_CANDIDATE_RE,
            _BANK_CANDIDATE_RE,
        ):
            for m in pattern.finditer(combined):
                if m.start() < offset:
                    continue
                local_start = m.start() - offset
                local_end = m.end() - offset
                if len(pending) - local_end < self._hold_window:
                    safe_end = min(safe_end, local_start)

        return max(0, safe_end)

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        if not self._enabled:
            return delta

        self._pending += delta

        # 仅对“已收口前缀”（排除末尾尚未收口的数字串）先行脱敏，
        # 避免对半截银行账号提前掩码后又拼接剩余数字。
        trailing_m = _TRAILING_DIGIT_RUN_RE.search(self._pending)
        settled_end = trailing_m.start() if trailing_m is not None else len(self._pending)
        if settled_end > 0:
            settled_part = self._pending[:settled_end]
            tail_part = self._pending[settled_end:]
            res = _mask_with_offset(
                self._history + settled_part,
                mask_from_offset=len(self._history),
                enabled=True,
            )
            self._accumulate(res)
            self._pending = res.text + tail_part

        flush_end = self._find_safe_flush_end(self._pending)
        if flush_end <= 0:
            return ""

        out = self._pending[:flush_end]
        self._pending = self._pending[flush_end:]
        self._history = (self._history + out)[-_STREAM_HISTORY_MAX_CHARS:]
        return out

    def finish(self) -> str:
        if not self._enabled or not self._pending:
            out = self._pending
            self._pending = ""
            return out

        res = _mask_with_offset(
            self._history + self._pending,
            mask_from_offset=len(self._history),
            enabled=True,
        )
        self._accumulate(res)
        self._history = (self._history + res.text)[-_STREAM_HISTORY_MAX_CHARS:]
        self._pending = ""
        return res.text
