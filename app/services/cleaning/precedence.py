"""
财务指标多源冲突确定性优先级裁决（v1.2）：
当同一文档、同一主体、同一会计期间、同一财务指标同时从「正文文字摘要（如万元取整）」
与「正式财务报表表格（如合并利润表/合并资产负债表/分部财务信息精确元级数字）」抽取时，
严格按确定性优先级保留正式报表表格中的精确元级数值，同时守住反幻觉底线
（已锚定来源严格优先于未锚定/越界来源，杜绝未锚定精确值篡改覆盖真实摘要值）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.schemas.extraction import (
    AnchoredFieldExtraction,
    ChunkSourceRef,
    ExtractedRecordBundle,
)
from app.services.cleaning.engine import DeclarativeCleaningEngine, RecordCleaningResult
from app.services.cleaning.gatekeeper import _is_raw_value_anchored
from app.services.cleaning.registry import (
    detect_monetary_unit_multiplier,
    raw_amount_has_scale_unit,
)

# 正式财务主表与报告分部表标题特征（区分于正文摘要与普通附注小表）
_FORMAL_STATEMENT_RE = re.compile(
    r"合并资产负债表|合并利润表|合并现金流量表|合并所有者权益变动表"
    r"|母公司资产负债表|母公司利润表|母公司现金流量表"
    r"|报告分部|分部财务信息|分部信息"
)
_SCALE_YI_RE = re.compile(r"[亿億]元?")
_SCALE_BAIWAN_RE = re.compile(r"百[万萬]元?")
_SCALE_WAN_RE = re.compile(r"[万萬]元?")
_SCALE_QIAN_RE = re.compile(r"千元?")


@dataclass(frozen=True, slots=True)
class FinancialSourceRank:
    """可全序比较的财务指标来源优先级评分元组（值越大优先级越高）。"""

    value_valid: int
    grounding_valid: int
    source_tier: int
    unit_precision_tier: int
    fractional_precision_tier: int
    neg_chunk_index: int

    def as_tuple(self) -> tuple[int, int, int, int, int, int]:
        return (
            self.value_valid,
            self.grounding_valid,
            self.source_tier,
            self.unit_precision_tier,
            self.fractional_precision_tier,
            self.neg_chunk_index,
        )

    @property
    def label(self) -> str:
        tier_map = {
            3: "formal_statement_table",
            2: "generic_table",
            1: "narrative_text",
            0: "unanchored",
        }
        unit_map = {
            4: "yuan_base",
            3: "thousand_yuan",
            2: "ten_thousand_yuan",
            1: "million_yuan",
            0: "hundred_million",
        }
        src_label = tier_map.get(self.source_tier, "unknown")
        unit_label = unit_map.get(self.unit_precision_tier, "unknown")
        return f"{src_label}:{unit_label}"


@dataclass(slots=True)
class FinancialMetricCandidate:
    bundle: ExtractedRecordBundle
    cleaning_result: RecordCleaningResult
    rank: FinancialSourceRank
    unique_key: tuple[str, str, str] | None


def _detect_unit_precision_tier(raw_value: str | None, raw_unit: str | None) -> int:
    """
    依据原始抽取词面与单位确定数值精度层级：
    - 4: 元/基准无缩放单位（元 / CNY / RMB / % 等）
    - 3: 千元（1e3）
    - 2: 万元（1e4）
    - 1: 百万元（1e6）
    - 0: 亿元（1e8）
    """
    if raw_value and raw_amount_has_scale_unit(raw_value):
        if _SCALE_YI_RE.search(raw_value):
            return 0
        if _SCALE_BAIWAN_RE.search(raw_value):
            return 1
        if _SCALE_WAN_RE.search(raw_value):
            return 2
        if _SCALE_QIAN_RE.search(raw_value):
            return 3

    detected = detect_monetary_unit_multiplier(raw_unit)
    if detected is None:
        return 4
    multiplier, _ = detected
    if multiplier == Decimal("1"):
        return 4
    if multiplier == Decimal("1000"):
        return 3
    if multiplier == Decimal("10000"):
        return 2
    if multiplier == Decimal("1000000"):
        return 1
    if multiplier == Decimal("100000000"):
        return 0
    return 4


def _detect_fractional_precision_tier(cleaned_value: str | None) -> int:
    """
    清洗后 CNY 数值精细度微调项（同来源同单位时区分精确元分值与万元取整值）：
    - 2: 含非零角/分小数位（如 2464511024.69）
    - 1: 含非零元/十/百/千位（不能被 10000 整除）
    - 0: 恰好为 10000 的整数倍（常见于万元取整换算结果）
    """
    if not cleaned_value:
        return 0
    try:
        dec = abs(Decimal(cleaned_value))
    except InvalidOperation:
        return 0
    if dec % Decimal("1") != Decimal("0"):
        return 2
    if dec % Decimal("10000") != Decimal("0"):
        return 1
    return 0


def _resolve_metric_value_anchor(
    bundle: ExtractedRecordBundle,
    engine: DeclarativeCleaningEngine,
) -> AnchoredFieldExtraction | None:
    for field in bundle.fields:
        if engine.resolve_field_name(field.raw_key) == "metric_value":
            return field
    return None


def compute_financial_source_rank(
    *,
    bundle: ExtractedRecordBundle,
    cleaning_result: RecordCleaningResult,
    engine: DeclarativeCleaningEngine,
    chunk_map: dict[int, ChunkSourceRef] | None = None,
) -> FinancialSourceRank:
    """为单条财务指标候选计算确定性来源优先级。"""
    val_cleaned = cleaning_result.fields.get("metric_value")
    unit_cleaned = cleaning_result.fields.get("metric_unit")
    val_anchor = _resolve_metric_value_anchor(bundle, engine)

    value_valid = (
        1
        if (
            val_cleaned is not None
            and val_cleaned.status == "SUCCESS"
            and val_cleaned.cleaned_value is not None
            and not val_cleaned.nullify_for_ledger
        )
        else 0
    )

    chunk_ref = (
        chunk_map.get(val_anchor.source_chunk_index)
        if (chunk_map is not None and val_anchor is not None)
        else None
    )

    chunk_valid = False
    chunk_type: str | None = None
    section_title = ""
    source_content = ""
    chunk_index = 10**9

    if val_anchor is not None:
        chunk_index = val_anchor.source_chunk_index
        if chunk_ref is not None:
            chunk_valid = True
            chunk_type = chunk_ref.chunk_type
            section_title = chunk_ref.section_title or ""
            source_content = chunk_ref.content or ""
        elif val_anchor.source_chunk_valid:
            chunk_valid = True
            chunk_type = val_anchor.source_chunk_type
            section_title = val_anchor.source_section_title or ""
            source_content = val_anchor.source_chunk_content or ""

    # 反幻觉底线：必须校验 metric_value 原值确实锚定在来源块原文中
    grounding_valid = 0
    if (
        chunk_valid
        and val_anchor is not None
        and val_anchor.raw_value.strip()
        and _is_raw_value_anchored(
            val_anchor.raw_value,
            val_anchor.evidence_quote,
            source_content,
            field_name="metric_value",
        )
    ):
        grounding_valid = 1

    if not chunk_valid:
        source_tier = 0
    elif chunk_type == "table":
        if _FORMAL_STATEMENT_RE.search(section_title) or _FORMAL_STATEMENT_RE.search(
            source_content[:300]
        ):
            source_tier = 3
        else:
            source_tier = 2
    else:
        source_tier = 1

    unit_precision_tier = _detect_unit_precision_tier(
        val_cleaned.raw_value if val_cleaned is not None else None,
        unit_cleaned.raw_value if unit_cleaned is not None else None,
    )
    fractional_precision_tier = _detect_fractional_precision_tier(
        val_cleaned.cleaned_value if (val_cleaned is not None and value_valid) else None
    )

    return FinancialSourceRank(
        value_valid=value_valid,
        grounding_valid=grounding_valid,
        source_tier=source_tier,
        unit_precision_tier=unit_precision_tier,
        fractional_precision_tier=fractional_precision_tier,
        neg_chunk_index=-chunk_index,
    )


def resolve_financial_metric_precedence(
    *,
    bundles: list[ExtractedRecordBundle],
    cleaning_results: list[RecordCleaningResult],
    engine: DeclarativeCleaningEngine,
    chunks: list[ChunkSourceRef],
    default_entity: str = "",
) -> tuple[
    list[tuple[ExtractedRecordBundle, RecordCleaningResult]],
    list[FinancialMetricCandidate],
]:
    """
    按 (entity_name, fiscal_period, metric_name) 执行确定性来源优先级裁决：
    - 同键多候选时优先保留正式报表精确元级数值（同时保证已锚定候选优先于未锚定/篡改候选）；
    - 无有效数值的脏记录保留以便后续写入血缘与复核告警；
    - 在胜出记录的 metric_value.applied_rules 中写入可审计的裁决轨迹。

    返回 (selected_pairs, superseded_candidates)。
    """
    chunk_map = {c.chunk_index: c for c in chunks}
    candidates: list[FinancialMetricCandidate] = []
    for bundle, cleaning_res in zip(bundles, cleaning_results, strict=True):
        rank = compute_financial_source_rank(
            bundle=bundle,
            cleaning_result=cleaning_res,
            engine=engine,
            chunk_map=chunk_map,
        )
        safe = cleaning_res.safe_ledger_values
        val_str = safe.get("metric_value")
        uniq_key: tuple[str, str, str] | None = None
        if val_str is not None and str(val_str).strip():
            entity = (safe.get("entity_name") or default_entity).strip()
            period = (safe.get("fiscal_period") or "UNKNOWN-PERIOD").strip()
            metric_name = (safe.get("metric_name") or "").strip()
            if metric_name:
                uniq_key = (entity, period, metric_name)
        candidates.append(
            FinancialMetricCandidate(
                bundle=bundle,
                cleaning_result=cleaning_res,
                rank=rank,
                unique_key=uniq_key,
            )
        )

    best_idx_by_key: dict[tuple[str, str, str], int] = {}
    superseded_by_key: dict[tuple[str, str, str], list[FinancialMetricCandidate]] = {}

    for idx, cand in enumerate(candidates):
        if cand.unique_key is None:
            continue
        prev_idx = best_idx_by_key.get(cand.unique_key)
        if prev_idx is None:
            best_idx_by_key[cand.unique_key] = idx
            continue
        prev_cand = candidates[prev_idx]
        if cand.rank.as_tuple() > prev_cand.rank.as_tuple():
            superseded_by_key.setdefault(cand.unique_key, []).append(prev_cand)
            best_idx_by_key[cand.unique_key] = idx
        else:
            superseded_by_key.setdefault(cand.unique_key, []).append(cand)

    winning_indices = set(best_idx_by_key.values())
    selected_pairs: list[tuple[ExtractedRecordBundle, RecordCleaningResult]] = []
    superseded: list[FinancialMetricCandidate] = []

    for idx, cand in enumerate(candidates):
        if cand.unique_key is None:
            selected_pairs.append((cand.bundle, cand.cleaning_result))
            continue
        if idx in winning_indices:
            losers = superseded_by_key.get(cand.unique_key, [])
            if losers:
                val_field = cand.cleaning_result.fields.get("metric_value")
                if val_field is not None:
                    loser_labels = ",".join(sorted({loser.rank.label for loser in losers}))
                    val_field.applied_rules.append(
                        f"precedence:{cand.rank.label}>[{loser_labels}]"
                    )
            selected_pairs.append((cand.bundle, cand.cleaning_result))
        else:
            superseded.append(cand)

    return selected_pairs, superseded
