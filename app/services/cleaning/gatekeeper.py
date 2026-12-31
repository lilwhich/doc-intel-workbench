from __future__ import annotations

import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from app.schemas.extraction import AnchoredFieldExtraction, ChunkSourceRef
from app.services.cleaning.engine import (
    CleanedFieldResult,
    DeclarativeCleaningEngine,
    RecordCleaningResult,
)
from app.services.cleaning.registry import (
    normalize_fiscal_period,
    resolve_relative_fiscal_period,
    to_simplified_finance,
)

TriggerTier = Literal["TIER1_RULE", "TIER2_GROUNDING", "TIER3_OCR_OR_CONSISTENCY"]

_TIER_PRIORITY: dict[TriggerTier, int] = {
    "TIER1_RULE": 1,
    "TIER2_GROUNDING": 2,
    "TIER3_OCR_OR_CONSISTENCY": 3,
}

_THREE_DECIMALS = Decimal("0.001")
_PUNCT_AND_SPACE_RE = re.compile(
    r"[\s,，。．·、；;：:！!？?\"'‘’“”（）()【】\[\]{}<>《》¥￥$€\-—_|/\\]+"
)
_CJK_OR_PUNCT_CLASS = (
    r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef,，。．·、；;：:！!？?（）()【】\[\]《》¥￥%]"
)
_CJK_ADJACENT_SPACE_RE = re.compile(
    rf"(?<={_CJK_OR_PUNCT_CLASS})\s+|\s+(?={_CJK_OR_PUNCT_CLASS})"
)
_SOURCE_FISCAL_PERIOD_RE = re.compile(
    r"(?:"
    r"截至\d{4}\s*年\s*9\s*月\s*30\s*日止九个月"
    r"|\d{4}\s*(?:年前三季度|年首三季度|年1[-~至到]9月|[-_/]?9M|[-_/]?Q1[-~_]Q3)"
    r"|\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]?"
    r"|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{4}\s*(?:年半年度末|年半年度|年中报末|年中报|年上半年末|年上半年|年中期|"
    r"年下半年|上半年末|上半年|半年度末|半年度|下半年)"
    r"|\d{4}\s*年?\s*第?\s*[1-4一二三四壹贰叁肆]\s*季度?"
    r"|\d{4}\s*[-_/]?\s*(?:Q[1-4]|H[12]|FY)"
    r"|FY[-_/]?\d{4}"
    r"|\d{4}\s*年\s*\d{1,2}\s*月"
    r"|\d{4}\s*(?:年年度|年度|年报|年末|年底|年期末|年)"
    r")",
    re.IGNORECASE,
)
# 仅放行“本年明确单向映射”的无年份相对/季度表头（严禁纳入上年同期/上期末，防止跨期错抽绕过 TIER2）
_SOURCE_CURRENT_RELATIVE_PERIOD_RE = re.compile(
    r"(?:"
    r"本?年初至本?报告期期?末|年初至报告期期?末|前三季度|首三季度"
    r"|本报告期末?|报告期末?"
    r"|第?[1-4一二三四壹贰叁肆]季度?"
    r"|(?<![A-Za-z0-9])Q[1-4](?![A-Za-z0-9])"
    r")",
    re.IGNORECASE,
)
# 受控“上年度末”相对锚定（仅限明确指向前一完整会计年度末，严禁纳入“上期末”防季报/半年报跨期误放）
_SOURCE_PRIOR_FY_END_RE = re.compile(r"上年度末|上年年末|上年末")
# 港股三/六/九个月与年度表头（年与“截至M月D日止N个月”分列排布）
_HKEX_SPLIT_PERIOD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Q1", re.compile(r"截至\s*3\s*月\s*31\s*日止\s*三个月")),
    ("H1", re.compile(r"截至\s*6\s*月\s*30\s*日止\s*六个月")),
    ("Q3", re.compile(r"截至\s*9\s*月\s*30\s*日止\s*三个月")),
    ("9M", re.compile(r"截至\s*9\s*月\s*30\s*日止\s*九个月")),
    ("FY", re.compile(r"截至\s*12\s*月\s*31\s*日止\s*年度")),
)
_SPLIT_HEADER_YEAR_RE = re.compile(r"于?\s*(20\d{2})\s*年")
_SPLIT_HEADER_MD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_MULTI_COL_SPLIT_HEADER_RE = re.compile(
    r"(?:于?\s*20\d{2}\s*年(?:\s*[|｜\s]\s*于?\s*20\d{2}\s*年)+)"
    r"[^\n]{0,24}[\r\n|｜\s]+"
    r"(?:[^\n]{0,40}?(?<!\d)\d{1,2}\s*月\s*\d{1,2}\s*[日号]){2,}"
)
_PERIOD_SUFFIX_BY_MD: dict[tuple[int, int], str] = {
    (12, 31): "FY",
    (6, 30): "H1",
    (3, 31): "Q1",
    (9, 30): "Q3",
}
_DIGIT_GROUP_RE = re.compile(r"\d+(?:[.,]\d+)*")
_COMPOSITE_LABEL_FIELDS = frozenset({"entity_name", "metric_name"})
_LABEL_SEGMENT_SPLIT_RE = re.compile(r"[-/（）()、\s]+")
_CONTROLLED_LABEL_SUFFIXES: tuple[str, ...] = ("分部",)
_CN_YEAR_DIGIT_MAP: dict[str, str] = {
    "零": "0",
    "〇": "0",
    "○": "0",
    "一": "1",
    "二": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
}
_CN_YEAR_RE = re.compile(r"[一二][零〇○一二三四五六七八九]{3}(?=\s*年)")
_ENTITY_SCOPE_TAIL_RE = re.compile(r"[（(][^）)]{1,16}[)）]\s*$")
_ENTITY_LEGAL_SUFFIX_RE = re.compile(
    r"(?:(?:银行|集团|控股|酒)?股份有限公司|(?:集团)?有限责任公司|(?:集团)?有限公司)$"
)


def _fold_cn_year_for_period(text: str) -> str:
    """轻量中文数字年份折叠（如 二零二五年第三季 -> 2025年第三季、二〇二四年 -> 2024年）。"""
    return _CN_YEAR_RE.sub(
        lambda m: "".join(_CN_YEAR_DIGIT_MAP.get(ch, ch) for ch in m.group(0)),
        text,
    )


def _is_entity_document_anchored(
    raw_value: str,
    *,
    all_chunks: list[ChunkSourceRef],
    doc_file_name: str | None = None,
) -> bool:
    """
    针对 entity_name 字段的文档级锚定校验（放宽重复页眉被剥离的财务表格切片）：
    只要 entity_name_raw（经简繁折叠）在同文档前 3 页切片（正文或章节标题）或文档标题/文件名中命中，
    即视为已锚定通过，不再强求每个数据表切片重复出现公司全称。
    """
    compact_raw = _compact_for_anchor(raw_value)
    if len(compact_raw) < 2:
        return False

    base_entity = _ENTITY_SCOPE_TAIL_RE.sub("", raw_value.strip()).strip()
    compact_base = _compact_for_anchor(base_entity) or compact_raw

    front_parts: list[str] = []
    for chunk in all_chunks:
        if chunk.page_num <= 3:
            if chunk.content:
                front_parts.append(chunk.content)
            if chunk.section_title:
                front_parts.append(chunk.section_title)
    if doc_file_name:
        front_parts.append(doc_file_name)

    compact_front = _compact_for_anchor("\n".join(front_parts))
    if not compact_front:
        return False

    if compact_base in compact_front:
        return True

    # 兼容封面大标题仅保留简称/文件名场景（如“贵州茅台酒股份有限公司”匹配“贵州茅台”）：
    # 剥离法定组织形式后缀，仅放行 >=2 字核心商号在同文档前 3 页或文件名中的精确命中
    stem = _ENTITY_LEGAL_SUFFIX_RE.sub("", base_entity)
    compact_stem = _compact_for_anchor(stem)
    if len(compact_stem) >= 2 and compact_stem in compact_front:
        return True

    short_stem = re.sub(r"(?:控股|集团|股份|酒)$", "", compact_stem)
    return len(short_stem) >= 3 and short_stem in compact_front


class ReviewCandidate(BaseModel):
    """三层门控合并去重后的单字段人工复核候选记录。"""

    target_table: str
    field_name: str
    extracted_value: str | None = None
    raw_value: str | None = None
    evidence_quote: str | None = None
    evidence_bbox: list[dict[str, Any]] = Field(default_factory=list)
    trigger_tier: TriggerTier
    trigger_reason: str
    fuzzy_score: Decimal | None = None
    ocr_score: Decimal | None = None
    triggered_tiers: list[TriggerTier] = Field(default_factory=list)


class FieldGateEvaluation(BaseModel):
    field_name: str
    needs_review: bool
    fuzzy_score: Decimal | None = None
    ocr_score: Decimal | None = None
    evidence_bbox: list[dict[str, Any]] = Field(default_factory=list)
    review_candidate: ReviewCandidate | None = None


class RecordGateResult(BaseModel):
    target_table: str
    field_evaluations: dict[str, FieldGateEvaluation] = Field(default_factory=dict)
    review_candidates: list[ReviewCandidate] = Field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return len(self.review_candidates) > 0


def _normalize_for_grounding(text: str) -> str:
    """
    轻度归一化空白（含 \r\n/\n 跨行拆分及中文字与标点邻接空格）、Markdown 表格竖线与分隔线、
    全半角及金融繁简折叠，仅用于原文锚定比对，解决跨行季度表头与表格竖线导致的 TIER2 假告警。
    """
    nfkc = to_simplified_finance(unicodedata.normalize("NFKC", text))
    # 剥离 Markdown 表格竖线与水平分隔符（---），避免表内摘录因不含 `|` 被拉低模糊分
    no_md_pipes = re.sub(r"[|｜]+", " ", nfkc)
    no_md_pipes = re.sub(r"(?m)^\s*:?-{2,}:?\s*(?::?-{2,}:?\s*)*$", " ", no_md_pipes)
    single_line = re.sub(r"[\r\n]+", " ", no_md_pipes)
    collapsed = re.sub(r"\s+", " ", single_line).strip()
    return _CJK_ADJACENT_SPACE_RE.sub("", collapsed)


def _has_hkex_split_period_anchor(target_period: str, norm_source: str) -> bool:
    """
    兼容港股公告常见跨行表头锚定：
    1. 损益表分列：“截至9月30日止三个月 / 九个月”下接“2025年 | 2024年”（60 字窗口内有目标年）；
    2. 资产负债表/摘要跨行日期：按列对齐配对连续的“于2025年 于2024年”与“9月30日 12月31日”
       （严格按列序一对一配对，防止把第 2 列的 2024 年错配给第 1 列的 9月30日）。
    """
    m_target = re.fullmatch(r"(\d{4})-(Q[1-4]|H[12]|9M|FY)", target_period)
    if not m_target:
        return False
    t_year, t_suffix = m_target.group(1), m_target.group(2)

    # 1. 港股“截至M月D日止N个月” + 邻近窗口内的目标年份
    year_pat = re.compile(rf"(?<!\d){t_year}\s*年")
    for suffix, phrase_re in _HKEX_SPLIT_PERIOD_PATTERNS:
        if suffix != t_suffix:
            continue
        for pm in phrase_re.finditer(norm_source):
            win_start = max(0, pm.start() - 20)
            win_end = min(len(norm_source), pm.end() + 60)
            if year_pat.search(norm_source[win_start:win_end]) is not None:
                return True

    # 2. 跨行日期列头按列序配对（如 “于2025年 于2024年 9月30日 12月31日” -> 2025-Q3 & 2024-FY）
    year_matches = list(_SPLIT_HEADER_YEAR_RE.finditer(norm_source))
    md_matches = list(_SPLIT_HEADER_MD_RE.finditer(norm_source))
    if not year_matches or not md_matches:
        return False

    # 将间距 <= 16 字符的连续年份聚合为一组表头列，再向后匹配同组列数的月日
    year_groups: list[list[re.Match[str]]] = []
    for ym in year_matches:
        if year_groups and (ym.start() - year_groups[-1][-1].end()) <= 16:
            year_groups[-1].append(ym)
        else:
            year_groups.append([ym])

    for grp in year_groups:
        grp_end = grp[-1].end()
        following_mds = [
            mm
            for mm in md_matches
            if grp_end <= mm.start() <= grp_end + 40
        ]
        if not following_mds:
            continue
        if len(following_mds) >= len(grp):
            for ym, mm in zip(grp, following_mds[: len(grp)], strict=True):
                mo, da = int(mm.group(1)), int(mm.group(2))
                mapped_suffix = _PERIOD_SUFFIX_BY_MD.get((mo, da))
                if mapped_suffix and f"{ym.group(1)}-{mapped_suffix}" == target_period:
                    return True
        elif len(grp) == 1:
            mm = following_mds[0]
            mo, da = int(mm.group(1)), int(mm.group(2))
            mapped_suffix = _PERIOD_SUFFIX_BY_MD.get((mo, da))
            if mapped_suffix and f"{grp[0].group(1)}-{mapped_suffix}" == target_period:
                return True

    return False


def _is_fiscal_period_anchored(
    raw_value: str,
    combined_source: str,
    *,
    doc_fiscal_period: str | None = None,
) -> bool:
    """
    针对 fiscal_period 字段的确定性同义期间锚定校验：
    1. 允许原文带年份表头“2024年/2024年末/2024-FY”与抽取“2024年12月31日/2024年度”等在标准化期间
       完全一致时放行（含 12月31日↔FY、6月30日↔H1、3月31日↔Q1、9月30日↔Q3 双向等价）；
    2. 兼容港股跨行表头（“截至9月30日止三个月/九个月”+目标年份，以及
       “于2025年 于2024年 / 9月30日 12月31日”按列序配对）；
    3. 当提供文档基准报告期 doc_fiscal_period（如 2024-FY / 2025-Q3）时：
       - 允许无年份本年表头（第一季度..第四季度、本报告期、年初至报告期末）
         经确定性相对期间解析后与目标标准化期间完全一致时放行；
       - 仅当原文明确出现“上年度末/上年年末/上年末”且目标期间恰好为 doc_year-1 的 FY 时放行
         （严禁纳入“上期末”及“上年同期”，确保无年表头被错抽为早一年或跨季时 100% 触发 TIER2 拦截）。
    """
    norm_raw = _fold_cn_year_for_period(_normalize_for_grounding(raw_value))
    try:
        target_period = normalize_fiscal_period(norm_raw)
    except ValueError:
        if doc_fiscal_period:
            resolved_raw = resolve_relative_fiscal_period(norm_raw, doc_fiscal_period)
            if resolved_raw is None:
                return False
            target_period = resolved_raw
        else:
            return False

    # 对跨行多列日期表头（如 “于2025年 | 于2024年 \n 9月30日 | 12月31日”），
    # 先从扁平化正则扫描中掩码，避免行尾 2024年 与下行首列 9月30日 粘连成伪造的 2024年9月30日，
    # 统一交由 _has_hkex_split_period_anchor 按列序精确一对一配对。
    folded_raw_source = _fold_cn_year_for_period(
        to_simplified_finance(unicodedata.normalize("NFKC", combined_source))
    )
    masked_for_flat = _MULTI_COL_SPLIT_HEADER_RE.sub(" ", folded_raw_source)
    norm_source_flat = _normalize_for_grounding(masked_for_flat)
    for match in _SOURCE_FISCAL_PERIOD_RE.finditer(norm_source_flat):
        candidate = match.group(0)
        try:
            if normalize_fiscal_period(candidate) == target_period:
                return True
        except ValueError:
            continue

    norm_source = _fold_cn_year_for_period(_normalize_for_grounding(combined_source))
    if _has_hkex_split_period_anchor(target_period, norm_source):
        return True

    if doc_fiscal_period:
        for match in _SOURCE_CURRENT_RELATIVE_PERIOD_RE.finditer(norm_source):
            resolved_cand = resolve_relative_fiscal_period(match.group(0), doc_fiscal_period)
            if resolved_cand is not None and resolved_cand == target_period:
                return True

        m_doc_year = re.match(r"^(\d{4})-", doc_fiscal_period)
        if (
            m_doc_year
            and target_period == f"{int(m_doc_year.group(1)) - 1}-FY"
            and _SOURCE_PRIOR_FY_END_RE.search(norm_source) is not None
        ):
            return True

    return False


def _compact_for_anchor(text: str) -> str:
    nfkc = to_simplified_finance(unicodedata.normalize("NFKC", text))
    return _PUNCT_AND_SPACE_RE.sub("", nfkc).lower()


def _extract_numeric_tokens(text: str) -> list[str]:
    """提取归一化数字串（剥离千分位逗号），防止篡改单一位数字绕过模糊匹配。"""
    nfkc = unicodedata.normalize("NFKC", text)
    # 先合并千分位数字（例如 1,205,000.00 -> 1205000.00）
    no_commas = re.sub(r"(?<=\d),(?=\d)", "", nfkc)
    return re.findall(r"\d+(?:\.\d+)?", no_commas)


def _compute_partial_fuzzy_score(quote: str, source_text: str) -> Decimal:
    norm_quote = _normalize_for_grounding(quote)
    norm_source = _normalize_for_grounding(source_text)
    if not norm_quote or not norm_source:
        return Decimal("0.000")
    raw_score = fuzz.partial_ratio(norm_quote, norm_source)
    # 转精确 Decimal（0.000 - 1.000）
    dec_score = (Decimal(str(round(raw_score, 3))) / Decimal("100")).quantize(
        _THREE_DECIMALS, rounding=ROUND_HALF_UP
    )
    return min(Decimal("1.000"), max(Decimal("0.000"), dec_score))


def _is_composite_label_anchored(
    raw_value: str,
    source_text: str,
    full_doc_text: str,
) -> bool:
    """
    仅针对非数值标签字段（entity_name / metric_name）的组合词锚定校验：
    按 - / （ ） 、 拆分核心词片段，要求全部核心词均真实出现在来源块或文档全文中；
    允许剥离白名单受控后缀（如“分部”），但严禁放行纯白名单词或任何臆造词。
    """
    nfkc = unicodedata.normalize("NFKC", raw_value)
    segments = [seg.strip() for seg in _LABEL_SEGMENT_SPLIT_RE.split(nfkc) if seg.strip()]
    if not segments:
        return False

    compact_corpus = _compact_for_anchor(f"{source_text}\n{full_doc_text}")
    if not compact_corpus:
        return False

    matched_core = 0
    for seg in segments:
        compact_seg = _compact_for_anchor(seg)
        if not compact_seg:
            continue
        if compact_seg in compact_corpus:
            matched_core += 1
            continue

        matched_via_suffix = False
        for suffix in _CONTROLLED_LABEL_SUFFIXES:
            if compact_seg.endswith(suffix):
                stem = compact_seg[: -len(suffix)]
                if len(stem) >= 2 and stem in compact_corpus:
                    matched_via_suffix = True
                    matched_core += 1
                    break
        if not matched_via_suffix:
            return False

    return matched_core >= 1


def _contains_numeric_token(source_no_commas: str, token: str) -> bool:
    """数字边界匹配：阻止 464511 作为 2464511024.69 的子串蒙混过关，
    同时兼容 1000 与 1000.00 的末尾零等价写法，以及序号/句末点号（如 1.预付款、2.尾款）。
    """
    left_bound = r"(?<!\d)(?<!\d\.)"
    right_bound = r"(?!\d)(?!\.\d)"
    if "." in token:
        if (
            re.search(left_bound + re.escape(token) + r"0*" + right_bound, source_no_commas)
            is not None
        ):
            return True
        stripped = token.rstrip("0").rstrip(".")
        if stripped and stripped != token:
            if "." in stripped:
                return (
                    re.search(
                        left_bound + re.escape(stripped) + r"0*" + right_bound,
                        source_no_commas,
                    )
                    is not None
                )
            return (
                re.search(
                    left_bound + re.escape(stripped) + r"(?:\.0+)?" + right_bound,
                    source_no_commas,
                )
                is not None
            )
        return False

    return (
        re.search(
            left_bound + re.escape(token) + r"(?:\.0+)?" + right_bound,
            source_no_commas,
        )
        is not None
    )


def _is_raw_value_anchored(
    raw_value: str,
    evidence_quote: str,
    source_text: str,
    *,
    field_name: str = "",
    full_doc_text: str = "",
    doc_fiscal_period: str | None = None,
) -> bool:
    """
    双重防造假校验：
    确认提取出的 raw_value（去空白/标点后）确实能在 evidence_quote 或来源块原文中锚定，
    且其中所有数字串必须以严格数字边界逐字出现在原文中，防止模型引用真实句子却篡改关键数字
    或截取长数字子串（如 464511 命中 2464511024.69）。
    对非数值标签字段 entity_name / metric_name 额外支持按分隔符拆分的组合核心词核验。
    """
    compact_raw = _compact_for_anchor(raw_value)
    if not compact_raw:
        return True

    combined_source = f"{evidence_quote}\n{source_text}"

    # 0. 针对会计期间字段的确定性同义期间锚定优先核验（兼容 2024年12月31日 <-> 2024-FY / 2024年末、
    #    2024年6月30日 <-> 2024-H1、2024年3月31日 <-> 2024-Q1、2024年9月30日 <-> 2024-Q3），
    #    避免因“12/31”未在“2024年末/2024年”字面出现而被 Step 1 误杀；跨年/跨期仍严格拒绝。
    if field_name == "fiscal_period" and _is_fiscal_period_anchored(
        raw_value, combined_source, doc_fiscal_period=doc_fiscal_period
    ):
        return True

    # 1. 数字串严格边界锚定（严禁靠子串、编辑距离或组合拆分蒙混数字篡改）
    raw_nums = _extract_numeric_tokens(raw_value)
    if raw_nums:
        norm_combined = unicodedata.normalize("NFKC", combined_source)
        source_no_commas = re.sub(r"(?<=\d),(?=\d)", "", norm_combined)
        for token in raw_nums:
            if not _contains_numeric_token(source_no_commas, token):
                return False

    # 2. 紧凑文本子串锚定
    compact_quote = _compact_for_anchor(evidence_quote)
    compact_source = _compact_for_anchor(source_text)
    if compact_raw in compact_quote or compact_raw in compact_source:
        return True

    # 3. 针对会计期间字段的确定性同义期间锚定（如 2024年 <-> 2024年度 / 2024年末）
    if field_name == "fiscal_period" and _is_fiscal_period_anchored(
        raw_value, combined_source, doc_fiscal_period=doc_fiscal_period
    ):
        return True

    # 4. 仅针对非数值标签字段 entity_name / metric_name 的组合核心词校验
    if (
        not raw_nums
        and field_name in _COMPOSITE_LABEL_FIELDS
        and _is_composite_label_anchored(raw_value, combined_source, full_doc_text)
    ):
        return True

    # 5. 对于较长的条款文本（或不含数字的描述文本），在 Step 1 已通过全部数字严格核验的前提下，
    # 允许极高相似度容忍轻微标点/空格/条款序号差异（如付款条款 payment_terms）
    if len(compact_raw) >= 12 and (not raw_nums or field_name == "payment_terms"):
        score_q = fuzz.partial_ratio(compact_raw, compact_quote) if compact_quote else 0.0
        score_s = fuzz.partial_ratio(compact_raw, compact_source) if compact_source else 0.0
        if max(score_q, score_s) >= 90.0:
            return True

    return False


class ThreeTierGatekeeper:
    """
    三层确定性置信度门控（严禁信任 LLM 自报置信度）：
    - Tier 1 (TIER1_RULE): 必填缺失、清洗报错、单字段校验失败、跨字段勾稽失败
    - Tier 2 (TIER2_GROUNDING): 原文 content 锚定（rapidfuzz）+ raw_value 防篡改 + 越界告警
    - Tier 3 (TIER3_OCR_OR_CONSISTENCY): 来源块 ocr_confidence 低于阈值 + 双采样标准化后不一致
    同记录同字段触发多层时合并为 1 条复核项，按 TIER1 > TIER2 > TIER3 取最高级别并拼接全部原因。
    """

    def __init__(
        self,
        cleaning_engine: DeclarativeCleaningEngine,
        *,
        min_fuzzy_score: Decimal | None = None,
        min_ocr_confidence: Decimal | None = None,
    ) -> None:
        self._engine = cleaning_engine
        policy = cleaning_engine.ruleset.gating_policy
        self._min_fuzzy_score = (
            min_fuzzy_score if min_fuzzy_score is not None else policy.min_fuzzy_score
        )
        self._min_ocr_confidence = (
            min_ocr_confidence if min_ocr_confidence is not None else policy.min_ocr_confidence
        )

    @property
    def min_fuzzy_score(self) -> Decimal:
        return self._min_fuzzy_score

    @property
    def min_ocr_confidence(self) -> Decimal:
        return self._min_ocr_confidence

    def evaluate_record(
        self,
        *,
        cleaning_result: RecordCleaningResult,
        anchored_fields: list[AnchoredFieldExtraction],
        all_chunks: list[ChunkSourceRef],
        doc_fiscal_period: str | None = None,
        doc_file_name: str | None = None,
    ) -> RecordGateResult:
        # 将 anchored_fields 按标准字段名索引（与 cleaning_engine 的别名归一一致）
        anchored_by_field: dict[str, AnchoredFieldExtraction] = {}
        for item in anchored_fields:
            canonical = self._engine.resolve_field_name(item.raw_key)
            if canonical is None:
                continue
            if canonical not in anchored_by_field:
                anchored_by_field[canonical] = item

        # 若 transient 字段（如 contract_amount_upper_raw）自身解析失败，将告警挂载到对应主金额字段
        transient_errors_by_target: dict[str, list[str]] = {}
        for rule in self._engine.ruleset.cross_field_rules:
            for side in (rule.left_field, rule.right_field):
                if not side or side == rule.target_field:
                    continue
                side_res = cleaning_result.fields.get(side)
                if side_res is not None and side_res.transient and side_res.status == "FAILED":
                    transient_errors_by_target.setdefault(rule.target_field, []).append(
                        f"关联临时字段 {side} 清洗失败：{side_res.error_reason}"
                    )

        evaluations: dict[str, FieldGateEvaluation] = {}
        review_candidates: list[ReviewCandidate] = []

        for field_name, cleaned_field in cleaning_result.fields.items():
            if cleaned_field.transient:
                continue

            anchored = anchored_by_field.get(field_name)
            extra_t1 = transient_errors_by_target.get(field_name, [])
            evaluation = self._evaluate_single_field(
                target_table=cleaning_result.target_table,
                field_name=field_name,
                cleaned_field=cleaned_field,
                anchored=anchored,
                all_chunks=all_chunks,
                extra_tier1_reasons=extra_t1,
                doc_fiscal_period=doc_fiscal_period,
                doc_file_name=doc_file_name,
            )
            evaluations[field_name] = evaluation
            if evaluation.review_candidate is not None:
                review_candidates.append(evaluation.review_candidate)

        return RecordGateResult(
            target_table=cleaning_result.target_table,
            field_evaluations=evaluations,
            review_candidates=review_candidates,
        )

    def _evaluate_single_field(
        self,
        *,
        target_table: str,
        field_name: str,
        cleaned_field: CleanedFieldResult,
        anchored: AnchoredFieldExtraction | None,
        all_chunks: list[ChunkSourceRef],
        extra_tier1_reasons: list[str],
        doc_fiscal_period: str | None = None,
        doc_file_name: str | None = None,
    ) -> FieldGateEvaluation:
        triggered_tiers: list[TriggerTier] = []
        reasons: list[str] = []

        # ---------- Tier 1: 硬规则与跨字段勾稽 ----------
        if cleaned_field.status == "FAILED":
            triggered_tiers.append("TIER1_RULE")
            reasons.append(cleaned_field.error_reason or f"字段 {field_name} 未通过硬规则校验")
        for extra_err in extra_tier1_reasons:
            if "TIER1_RULE" not in triggered_tiers:
                triggered_tiers.append("TIER1_RULE")
            reasons.append(extra_err)

        # ---------- Tier 2: 原文锚定核验（仅针对原始正文 content，不拼前缀） ----------
        fuzzy_score: Decimal | None = None
        ocr_score: Decimal | None = None
        evidence_bbox: list[dict[str, Any]] = []
        evidence_quote: str | None = None

        if anchored is not None:
            evidence_quote = anchored.evidence_quote
            evidence_bbox = list(anchored.evidence_bbox)
            ocr_score = anchored.ocr_confidence

            source_text_for_anchor = ""
            if anchored.source_chunk_valid and anchored.source_chunk_content is not None:
                source_text_for_anchor = anchored.source_chunk_content
                fuzzy_score = _compute_partial_fuzzy_score(
                    anchored.evidence_quote, source_text_for_anchor
                )
            else:
                # 越界 source_chunk_index：降级全文档查找，并明确触发核验告警
                triggered_tiers.append("TIER2_GROUNDING")
                reasons.append(
                    f"source_chunk_index={anchored.source_chunk_index} 越界，已降级全文档锚定查找"
                )
                best_score = Decimal("0.000")
                best_chunk: ChunkSourceRef | None = None
                for chunk in all_chunks:
                    sc = _compute_partial_fuzzy_score(anchored.evidence_quote, chunk.content)
                    if sc > best_score:
                        best_score = sc
                        best_chunk = chunk
                fuzzy_score = best_score
                if best_chunk is not None:
                    source_text_for_anchor = best_chunk.content
                    if not evidence_bbox:
                        evidence_bbox = list(best_chunk.bbox)
                    if ocr_score is None:
                        ocr_score = best_chunk.ocr_confidence

            # 若来源块匹配分不达标，尝试全文档兜底取高分以区分“跨块引用”与“彻底幻觉”
            if (
                anchored.source_chunk_valid
                and fuzzy_score is not None
                and fuzzy_score < self._min_fuzzy_score
                and anchored.evidence_quote.strip()
            ):
                best_global = fuzzy_score
                best_global_text = source_text_for_anchor
                for chunk in all_chunks:
                    sc = _compute_partial_fuzzy_score(anchored.evidence_quote, chunk.content)
                    if sc > best_global:
                        best_global = sc
                        best_global_text = chunk.content
                # 全文档也不达标才以最高分计，防止假阳性；若在其它块命中则仍提示 chunk 偏离
                if best_global > fuzzy_score:
                    fuzzy_score = best_global
                    source_text_for_anchor = best_global_text

            # 针对 entity_name 字段允许文档级锚定（同文档前 3 页切片或文档标题/文件名命中），
            # 消除无页眉财务数据表切片引发的假告警；严禁放宽数值与期间字段的防篡改底线。
            entity_doc_anchored = (
                field_name == "entity_name"
                and anchored.source_chunk_valid
                and bool(anchored.raw_value.strip())
                and _is_entity_document_anchored(
                    anchored.raw_value,
                    all_chunks=all_chunks,
                    doc_file_name=doc_file_name,
                )
            )

            if not entity_doc_anchored:
                if not anchored.evidence_quote.strip():
                    if "TIER2_GROUNDING" not in triggered_tiers:
                        triggered_tiers.append("TIER2_GROUNDING")
                    reasons.append("缺少原文摘录 evidence_quote，无法完成原文锚定")
                elif fuzzy_score is not None and fuzzy_score < self._min_fuzzy_score:
                    if "TIER2_GROUNDING" not in triggered_tiers:
                        triggered_tiers.append("TIER2_GROUNDING")
                    reasons.append(
                        f"原文摘录模糊匹配分 {fuzzy_score} 低于阈值 {self._min_fuzzy_score}"
                    )

            # 双重防造假：即使 evidence_quote 存在，raw_value 也必须在摘录或来源块原文中锚定
            full_doc_text = "\n".join(c.content for c in all_chunks)
            anchor_source = source_text_for_anchor
            if (
                field_name == "payment_terms"
                and anchored.source_chunk_valid
                and anchored.source_chunk_index is not None
                and anchored.raw_value.strip()
                and not _is_raw_value_anchored(
                    anchored.raw_value,
                    anchored.evidence_quote,
                    anchor_source,
                    field_name=field_name,
                    full_doc_text=full_doc_text,
                )
            ):
                # 长付款条款常跨相邻切片截断：保守拼接紧邻前后切片（±1）复核，
                # 仍保持全数字严格边界校验
                adj_parts = [
                    c.content
                    for c in all_chunks
                    if abs(c.chunk_index - anchored.source_chunk_index) <= 1
                ]
                if adj_parts:
                    anchor_source = "\n".join(adj_parts)

            if (
                not entity_doc_anchored
                and anchored.raw_value.strip()
                and not _is_raw_value_anchored(
                    anchored.raw_value,
                    anchored.evidence_quote,
                    anchor_source,
                    field_name=field_name,
                    full_doc_text=full_doc_text,
                    doc_fiscal_period=doc_fiscal_period,
                )
            ):
                if "TIER2_GROUNDING" not in triggered_tiers:
                    triggered_tiers.append("TIER2_GROUNDING")
                reasons.append("抽取原值 raw_value 无法在原文摘录或来源块中锚定，疑似幻觉篡改")

            # ---------- Tier 3: OCR 置信度与双采样一致性 ----------
            if ocr_score is not None and ocr_score < self._min_ocr_confidence:
                if "TIER3_OCR_OR_CONSISTENCY" not in triggered_tiers:
                    triggered_tiers.append("TIER3_OCR_OR_CONSISTENCY")
                reasons.append(
                    f"来源块 OCR 置信度 {ocr_score} 低于阈值 {self._min_ocr_confidence}"
                )

            if anchored.dual_sampled:
                first_single = self._engine.clean_single_field(field_name, anchored.raw_value)
                second_single = self._engine.clean_single_field(
                    field_name, anchored.second_sample_value
                )
                if (
                    first_single.status != "SUCCESS"
                    or second_single.status != "SUCCESS"
                    or first_single.cleaned_value != second_single.cleaned_value
                ):
                    if "TIER3_OCR_OR_CONSISTENCY" not in triggered_tiers:
                        triggered_tiers.append("TIER3_OCR_OR_CONSISTENCY")
                    reasons.append(
                        "高危字段双采样一致性核验不一致"
                        f"（首次标准化={first_single.cleaned_value}, "
                        f"二次标准化={second_single.cleaned_value}）"
                    )

        if not triggered_tiers:
            return FieldGateEvaluation(
                field_name=field_name,
                needs_review=False,
                fuzzy_score=fuzzy_score,
                ocr_score=ocr_score,
                evidence_bbox=evidence_bbox,
                review_candidate=None,
            )

        # 按 TIER1_RULE > TIER2_GROUNDING > TIER3_OCR_OR_CONSISTENCY 合并为 1 条复核记录
        highest_tier = min(triggered_tiers, key=lambda t: _TIER_PRIORITY[t])
        dedup_tiers = sorted(set(triggered_tiers), key=lambda t: _TIER_PRIORITY[t])
        candidate = ReviewCandidate(
            target_table=target_table,
            field_name=field_name,
            extracted_value=cleaned_field.cleaned_value,
            raw_value=cleaned_field.raw_value,
            evidence_quote=evidence_quote,
            evidence_bbox=evidence_bbox,
            trigger_tier=highest_tier,
            trigger_reason="；".join(reasons),
            fuzzy_score=fuzzy_score,
            ocr_score=ocr_score,
            triggered_tiers=dedup_tiers,
        )
        return FieldGateEvaluation(
            field_name=field_name,
            needs_review=True,
            fuzzy_score=fuzzy_score,
            ocr_score=ocr_score,
            evidence_bbox=evidence_bbox,
            review_candidate=candidate,
        )
