from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from app.services.cleaning.registry import (
    detect_monetary_unit_multiplier,
    get_cleaner,
    raw_amount_has_scale_unit,
)

LineageStatus = Literal["SUCCESS", "WARNING", "FAILED"]


class GatingPolicyConfig(BaseModel):
    min_fuzzy_score: Decimal = Field(default=Decimal("0.85"), ge=Decimal("0"), le=Decimal("1"))
    min_ocr_confidence: Decimal = Field(default=Decimal("0.80"), ge=Decimal("0"), le=Decimal("1"))
    dual_sample_fields: list[str] = Field(default_factory=list)


class FieldRuleConfig(BaseModel):
    aliases: list[str] = Field(default_factory=list)
    required: bool = False
    transient: bool = False
    default: str | None = None
    cleaners: list[str] = Field(default_factory=list)
    validators: list[dict[str, Any]] = Field(default_factory=list)


class CrossFieldRuleConfig(BaseModel):
    name: str
    type: str
    left_field: str | None = None
    right_field: str | None = None
    max_diff: str | None = None
    max_relative_diff: str | None = None
    target_field: str
    nullify_target_on_fail: bool = False
    message: str


class MappingRuleSet(BaseModel):
    doc_category: str
    target_table: str
    version: str = "1.0"
    gating_policy: GatingPolicyConfig = Field(default_factory=GatingPolicyConfig)
    fields: dict[str, FieldRuleConfig] = Field(default_factory=dict)
    cross_field_rules: list[CrossFieldRuleConfig] = Field(default_factory=list)

    def build_alias_lookup(self) -> dict[str, str]:
        lookup: dict[str, str] = {}
        for canonical, spec in self.fields.items():
            lookup[canonical.strip().lower()] = canonical
            for alias in spec.aliases:
                norm = alias.strip().lower()
                if norm:
                    lookup[norm] = canonical
        return lookup

    def field_aliases_map(self) -> dict[str, list[str]]:
        return {name: list(spec.aliases) for name, spec in self.fields.items()}


class RawFieldInput(BaseModel):
    raw_key: str
    raw_value: str | None = None


class CleanedFieldResult(BaseModel):
    field_name: str
    raw_key: str | None = None
    raw_value: str | None = None
    cleaned_value: str | None = None
    applied_rules: list[str] = Field(default_factory=list)
    status: LineageStatus = "SUCCESS"
    error_reason: str | None = None
    transient: bool = False
    nullify_for_ledger: bool = False


class RecordCleaningResult(BaseModel):
    target_table: str
    fields: dict[str, CleanedFieldResult] = Field(default_factory=dict)
    safe_ledger_values: dict[str, str | None] = Field(default_factory=dict)
    cross_field_errors: list[str] = Field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(f.status == "FAILED" for f in self.fields.values()) or bool(
            self.cross_field_errors
        )


def load_mapping_ruleset(yaml_path: Path) -> MappingRuleSet:
    if not yaml_path.exists():
        raise FileNotFoundError(f"YAML 映射规则文件不存在：{yaml_path}")
    raw_data = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    return MappingRuleSet.model_validate(raw_data)


def _run_validator(value: str, validator: dict[str, Any]) -> tuple[str, str | None]:
    v_type = str(validator.get("type", "")).strip()
    custom_msg = validator.get("message")

    if v_type == "regex":
        pattern = str(validator["pattern"])
        if not re.fullmatch(pattern, value):
            return "validate:regex", str(custom_msg or f"字段值不符合正则约束：{pattern}")
        return "validate:regex", None

    if v_type == "min_length":
        min_len = int(validator["min"])
        if len(value) < min_len:
            return f"validate:min_length({min_len})", str(
                custom_msg or f"字段长度不能少于 {min_len}"
            )
        return f"validate:min_length({min_len})", None

    if v_type == "max_length":
        max_len = int(validator["max"])
        if len(value) > max_len:
            return f"validate:max_length({max_len})", str(
                custom_msg or f"字段长度不能超过 {max_len}"
            )
        return f"validate:max_length({max_len})", None

    if v_type == "enum":
        allowed = [str(item) for item in validator.get("allowed", [])]
        if value not in allowed:
            return "validate:enum", str(custom_msg or f"字段值 {value} 不在允许枚举内")
        return "validate:enum", None

    if v_type == "decimal_range":
        try:
            dec = Decimal(value)
        except InvalidOperation:
            return "validate:decimal_range", str(custom_msg or f"字段值非合法 Decimal：{value}")
        min_v = validator.get("min")
        max_v = validator.get("max")
        if min_v is not None and dec < Decimal(str(min_v)):
            return "validate:decimal_range", str(custom_msg or f"数值 {value} 小于下限 {min_v}")
        if max_v is not None and dec > Decimal(str(max_v)):
            return "validate:decimal_range", str(custom_msg or f"数值 {value} 超过上限 {max_v}")
        return "validate:decimal_range", None

    if v_type == "iso_date":
        try:
            date.fromisoformat(value)
        except ValueError:
            return "validate:iso_date", str(custom_msg or f"非法 ISO 日期：{value}")
        return "validate:iso_date", None

    raise ValueError(f"未知的校验器类型：{v_type}")


class DeclarativeCleaningEngine:
    """
    完全脱离数据库的声明式清洗执行引擎。
    严格固定顺序：别名归一 -> 必填检查 -> 清洗器管道 -> 单字段校验 -> 跨字段勾稽。
    """

    def __init__(self, ruleset: MappingRuleSet) -> None:
        self.ruleset = ruleset
        self._alias_lookup = ruleset.build_alias_lookup()

    @classmethod
    def from_yaml(cls, yaml_path: Path) -> DeclarativeCleaningEngine:
        return cls(load_mapping_ruleset(yaml_path))

    def resolve_field_name(self, raw_key: str) -> str | None:
        return self._alias_lookup.get(raw_key.strip().lower())

    def clean_single_field(
        self,
        field_name: str,
        raw_value: str | None,
        *,
        raw_key: str | None = None,
    ) -> CleanedFieldResult:
        """单独对某个标准字段执行清洗器管道与单字段校验（也用于双采样比较与人工复核再校验）。"""
        spec = self.ruleset.fields.get(field_name)
        if spec is None:
            raise KeyError(f"规则集 {self.ruleset.doc_category} 中不存在字段：{field_name}")

        applied_rules: list[str] = []
        if raw_key and raw_key.strip().lower() != field_name.lower():
            applied_rules.append(f"alias:{raw_key.strip()}->{field_name}")

        is_empty = raw_value is None or not str(raw_value).strip()
        if is_empty:
            if spec.default is not None:
                applied_rules.append(f"default:{spec.default}")
                return CleanedFieldResult(
                    field_name=field_name,
                    raw_key=raw_key,
                    raw_value=raw_value,
                    cleaned_value=spec.default,
                    applied_rules=applied_rules,
                    status="SUCCESS",
                    transient=spec.transient,
                )
            if spec.required:
                applied_rules.append("check:required")
                return CleanedFieldResult(
                    field_name=field_name,
                    raw_key=raw_key,
                    raw_value=raw_value,
                    cleaned_value=None,
                    applied_rules=applied_rules,
                    status="FAILED",
                    error_reason=f"必填字段 {field_name} 缺失",
                    transient=spec.transient,
                    nullify_for_ledger=True,
                )
            return CleanedFieldResult(
                field_name=field_name,
                raw_key=raw_key,
                raw_value=raw_value,
                cleaned_value=None,
                applied_rules=applied_rules,
                status="SUCCESS",
                transient=spec.transient,
            )

        current = str(raw_value)
        for cleaner_name in spec.cleaners:
            cleaner = get_cleaner(cleaner_name)
            applied_rules.append(f"cleaner:{cleaner_name}")
            try:
                current = cleaner(current)
            except ValueError as exc:
                return CleanedFieldResult(
                    field_name=field_name,
                    raw_key=raw_key,
                    raw_value=raw_value,
                    cleaned_value=None,
                    applied_rules=applied_rules,
                    status="FAILED",
                    error_reason=str(exc),
                    transient=spec.transient,
                    nullify_for_ledger=True,
                )

        for validator in spec.validators:
            rule_tag, err = _run_validator(current, validator)
            applied_rules.append(rule_tag)
            if err is not None:
                return CleanedFieldResult(
                    field_name=field_name,
                    raw_key=raw_key,
                    raw_value=raw_value,
                    cleaned_value=current,
                    applied_rules=applied_rules,
                    status="FAILED",
                    error_reason=err,
                    transient=spec.transient,
                    nullify_for_ledger=True,
                )

        return CleanedFieldResult(
            field_name=field_name,
            raw_key=raw_key,
            raw_value=raw_value,
            cleaned_value=current,
            applied_rules=applied_rules,
            status="SUCCESS",
            transient=spec.transient,
        )

    def clean_record(
        self,
        raw_inputs: list[RawFieldInput] | dict[str, str | None],
    ) -> RecordCleaningResult:
        """
        执行单条记录的全流程清洗：
        1. 别名归一
        2. 必填检查 + 清洗器管道 + 单字段校验
        3. 报表金额型单位自动换算为基准 CNY
        4. 单记录跨字段勾稽（日期先后、大小写金额一致性等）
        """
        if isinstance(raw_inputs, dict):
            normalized_inputs = [
                RawFieldInput(raw_key=k, raw_value=v) for k, v in raw_inputs.items()
            ]
        else:
            normalized_inputs = list(raw_inputs)

        # Step 1: 别名归一（若同一标准字段重复出现，优先保留首个非空值）
        mapped: dict[str, RawFieldInput] = {}
        for item in normalized_inputs:
            canonical = self.resolve_field_name(item.raw_key)
            if canonical is None:
                continue
            if canonical not in mapped or (
                not (mapped[canonical].raw_value or "").strip()
                and (item.raw_value or "").strip()
            ):
                mapped[canonical] = item

        # Step 2: 逐字段执行 必填检查 -> 清洗器 -> 单字段校验
        cleaned_fields: dict[str, CleanedFieldResult] = {}
        for field_name, spec in self.ruleset.fields.items():
            raw_item = mapped.get(field_name)
            if raw_item is None and not spec.required and spec.default is None and spec.transient:
                continue
            cleaned_fields[field_name] = self.clean_single_field(
                field_name,
                raw_item.raw_value if raw_item is not None else None,
                raw_key=raw_item.raw_key if raw_item is not None else None,
            )

        # Step 3: 报表金额型单位联动换算（metric_unit 为 万元/亿元 且 metric_value 原文未自带万/亿）
        self._apply_report_unit_scaling(cleaned_fields)

        # Step 4: 记录级跨字段勾稽
        cross_errors = self._evaluate_record_cross_rules(cleaned_fields)

        # Step 5: 构造安全落库字典（剔除 transient 字段，失败/违约字段安全置 None）
        safe_ledger: dict[str, str | None] = {}
        for field_name, res in cleaned_fields.items():
            if res.transient:
                continue
            safe_ledger[field_name] = None if res.nullify_for_ledger else res.cleaned_value

        return RecordCleaningResult(
            target_table=self.ruleset.target_table,
            fields=cleaned_fields,
            safe_ledger_values=safe_ledger,
            cross_field_errors=cross_errors,
        )

    def clean_batch(
        self,
        records_inputs: list[list[RawFieldInput] | dict[str, str | None]],
    ) -> list[RecordCleaningResult]:
        """批量清洗多条记录，并执行跨记录的报表合计与分项容差勾稽。"""
        results = [self.clean_record(raw) for raw in records_inputs]
        self.evaluate_batch_cross_rules(results)
        return results

    def evaluate_batch_cross_rules(self, results: list[RecordCleaningResult]) -> None:
        """对已完成单记录清洗（及多源优先级裁决）的批次执行跨记录勾稽。"""
        self._evaluate_batch_cross_rules(results)

    def _apply_report_unit_scaling(self, cleaned_fields: dict[str, CleanedFieldResult]) -> None:
        if self.ruleset.doc_category != "financial_report":
            return
        val_field = cleaned_fields.get("metric_value")
        unit_field = cleaned_fields.get("metric_unit")
        if val_field is None or unit_field is None:
            return
        if val_field.status != "SUCCESS" or val_field.cleaned_value is None:
            return
        if raw_amount_has_scale_unit(val_field.raw_value):
            return

        detected = detect_monetary_unit_multiplier(unit_field.raw_value)
        if detected is None:
            return
        multiplier, _norm_unit = detected
        if multiplier == Decimal("1"):
            return

        scaled = (Decimal(val_field.cleaned_value) * multiplier).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        val_field.cleaned_value = format(scaled, "f")
        val_field.applied_rules.append(f"scale_unit:x{multiplier}->CNY")

        # 再次校验缩放后的数值区间
        val_spec = self.ruleset.fields["metric_value"]
        for validator in val_spec.validators:
            rule_tag, err = _run_validator(val_field.cleaned_value, validator)
            val_field.applied_rules.append(rule_tag)
            if err is not None:
                val_field.status = "FAILED"
                val_field.error_reason = err
                val_field.nullify_for_ledger = True
                break

    def _evaluate_record_cross_rules(
        self, cleaned_fields: dict[str, CleanedFieldResult]
    ) -> list[str]:
        errors: list[str] = []
        for rule in self.ruleset.cross_field_rules:
            if rule.type == "date_gte":
                left = cleaned_fields.get(rule.left_field or "")
                right = cleaned_fields.get(rule.right_field or "")
                if (
                    left is None
                    or right is None
                    or left.status != "SUCCESS"
                    or right.status != "SUCCESS"
                    or left.cleaned_value is None
                    or right.cleaned_value is None
                ):
                    continue
                target = cleaned_fields.get(rule.target_field)
                if target is not None:
                    target.applied_rules.append(f"cross:{rule.name}")
                if date.fromisoformat(left.cleaned_value) < date.fromisoformat(right.cleaned_value):
                    errors.append(rule.message)
                    if target is not None:
                        target.status = "FAILED"
                        target.error_reason = _append_reason(target.error_reason, rule.message)
                        if rule.nullify_target_on_fail:
                            target.nullify_for_ledger = True

            elif rule.type == "decimal_diff_lte":
                left = cleaned_fields.get(rule.left_field or "")
                right = cleaned_fields.get(rule.right_field or "")
                if (
                    left is None
                    or right is None
                    or left.status != "SUCCESS"
                    or right.status != "SUCCESS"
                    or left.cleaned_value is None
                    or right.cleaned_value is None
                ):
                    continue
                target = cleaned_fields.get(rule.target_field)
                if target is not None:
                    target.applied_rules.append(f"cross:{rule.name}")
                diff = abs(Decimal(left.cleaned_value) - Decimal(right.cleaned_value))
                max_diff = Decimal(str(rule.max_diff or "0.01"))
                if diff > max_diff:
                    detail = (
                        f"{rule.message}（小写={left.cleaned_value}, "
                        f"大写={right.cleaned_value}, 差额={diff}）"
                    )
                    errors.append(detail)
                    if target is not None:
                        target.status = "FAILED"
                        target.error_reason = _append_reason(target.error_reason, detail)
                        if rule.nullify_target_on_fail:
                            target.nullify_for_ledger = True

        return errors

    def _evaluate_batch_cross_rules(self, results: list[RecordCleaningResult]) -> None:
        for rule in self.ruleset.cross_field_rules:
            if rule.type != "component_sum_tolerance":
                continue

            max_rel = Decimal(str(rule.max_relative_diff or "0.01"))

            # 按 (entity_name, fiscal_period) 分组
            groups: dict[tuple[str, str], list[RecordCleaningResult]] = {}
            for rec in results:
                ent = rec.fields.get("entity_name")
                per = rec.fields.get("fiscal_period")
                if (
                    ent is None
                    or per is None
                    or ent.status != "SUCCESS"
                    or per.status != "SUCCESS"
                    or not ent.cleaned_value
                    or not per.cleaned_value
                ):
                    continue
                groups.setdefault((ent.cleaned_value, per.cleaned_value), []).append(rec)

            for (_entity, _period), recs in groups.items():
                # 找出所有合法命名的总项候选
                by_metric_name: dict[str, RecordCleaningResult] = {}
                for rec in recs:
                    m_name = rec.fields.get("metric_name")
                    if m_name and m_name.status == "SUCCESS" and m_name.cleaned_value:
                        by_metric_name[m_name.cleaned_value] = rec

                # 收集每个总项对应的显式分项（通过 parent_metric 字段或 "<总项>-<分项>" 命名）
                components_by_parent: dict[str, list[RecordCleaningResult]] = {}
                for rec in recs:
                    m_name_f = rec.fields.get("metric_name")
                    m_val_f = rec.fields.get("metric_value")
                    if (
                        m_name_f is None
                        or m_val_f is None
                        or m_val_f.status != "SUCCESS"
                        or m_val_f.cleaned_value is None
                    ):
                        continue
                    parent_f = rec.fields.get("parent_metric")
                    parent_name: str | None = None
                    if parent_f and parent_f.status == "SUCCESS" and parent_f.cleaned_value:
                        parent_name = parent_f.cleaned_value
                    elif m_name_f.cleaned_value:
                        for candidate_total in by_metric_name:
                            if m_name_f.cleaned_value != candidate_total and (
                                m_name_f.cleaned_value.startswith(f"{candidate_total}-")
                                or m_name_f.cleaned_value.startswith(f"{candidate_total}：")
                                or m_name_f.cleaned_value.startswith(f"{candidate_total}:")
                            ):
                                parent_name = candidate_total
                                break
                    if parent_name and parent_name in by_metric_name:
                        components_by_parent.setdefault(parent_name, []).append(rec)

                for total_name, comp_recs in components_by_parent.items():
                    total_rec = by_metric_name[total_name]
                    total_val_f = total_rec.fields.get(rule.target_field)
                    if (
                        total_val_f is None
                        or total_val_f.status != "SUCCESS"
                        or total_val_f.cleaned_value is None
                    ):
                        continue

                    total_val_f.applied_rules.append(f"cross:{rule.name}")
                    total_dec = Decimal(total_val_f.cleaned_value)
                    comp_sum = sum(
                        (
                            Decimal(c.fields["metric_value"].cleaned_value)  # type: ignore[arg-type]
                            for c in comp_recs
                        ),
                        Decimal("0"),
                    )
                    diff = abs(total_dec - comp_sum)
                    if total_dec == Decimal("0"):
                        exceeded = diff > Decimal("0.01")
                        rel_pct = Decimal("100") if exceeded else Decimal("0")
                    else:
                        rel_ratio = diff / abs(total_dec)
                        exceeded = rel_ratio > max_rel
                        rel_pct = (rel_ratio * Decimal("100")).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )

                    if exceeded:
                        detail = (
                            f"{rule.message}（总项 {total_name}={total_dec}, "
                            f"分项之和={comp_sum}, 偏差={rel_pct}%）"
                        )
                        total_rec.cross_field_errors.append(detail)
                        total_val_f.status = "FAILED"
                        total_val_f.error_reason = _append_reason(total_val_f.error_reason, detail)

        # 同文档跨表量级冲突防错账（如同一指标同时抽到元与万元且漏乘 1,000x / 10,000x）
        if self.ruleset.doc_category == "financial_report":
            self._check_batch_scale_conflicts(results)

    @staticmethod
    def _strip_metric_unit_suffix(name: str) -> str:
        return re.sub(
            r"[（(]\s*(?:人民[币幣]\s*)?(?:亿元|億元|百万元|百萬元|万元|萬元|千元|元)\s*[)）]\s*$",
            "",
            name,
        ).strip()

    def _check_batch_scale_conflicts(self, results: list[RecordCleaningResult]) -> None:
        """检测同文档同基准指标间 1,000× / 10,000× / 1e8× 量级跳变，阻断漏乘单位静默通过。"""
        by_base_metric: dict[str, list[tuple[RecordCleaningResult, Decimal]]] = {}
        for rec in results:
            m_name_f = rec.fields.get("metric_name")
            m_val_f = rec.fields.get("metric_value")
            m_unit_f = rec.fields.get("metric_unit")
            if (
                m_name_f is None
                or m_val_f is None
                or m_name_f.status != "SUCCESS"
                or m_val_f.status != "SUCCESS"
                or not m_name_f.cleaned_value
                or not m_val_f.cleaned_value
            ):
                continue
            if m_unit_f is not None and m_unit_f.cleaned_value not in (None, "", "CNY"):
                continue
            val_abs = abs(Decimal(m_val_f.cleaned_value))
            if val_abs <= Decimal("0"):
                continue
            base_name = self._strip_metric_unit_suffix(m_name_f.cleaned_value)
            if not base_name:
                continue
            by_base_metric.setdefault(base_name, []).append((rec, val_abs))

        scale_bands = (
            (Decimal("900"), Decimal("1100"), "1000"),
            (Decimal("9000"), Decimal("11000"), "10000"),
            (Decimal("900000"), Decimal("1100000"), "1000000"),
            (Decimal("90000000"), Decimal("110000000"), "100000000"),
        )
        for base_name, items in by_base_metric.items():
            if len(items) < 2:
                continue
            max_val = max(v for _, v in items)
            for rec, val in items:
                if val >= max_val:
                    continue
                ratio = max_val / val
                for lo, hi, scale_label in scale_bands:
                    if lo <= ratio <= hi:
                        detail = (
                            f"疑似跨表金额量级冲突：指标 {base_name} 同文档存在约 "
                            f"{scale_label} 倍数值差异（{val} vs {max_val}），"
                            "请核对表头单位（元/千元/万元/亿元）"
                        )
                        val_f = rec.fields["metric_value"]
                        val_f.applied_rules.append(f"cross:scale_conflict_{scale_label}x")
                        rec.cross_field_errors.append(detail)
                        val_f.status = "FAILED"
                        val_f.error_reason = _append_reason(val_f.error_reason, detail)
                        break


def _append_reason(existing: str | None, addition: str) -> str:
    if not existing:
        return addition
    return f"{existing}；{addition}"
