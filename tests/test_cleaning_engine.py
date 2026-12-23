from __future__ import annotations

from decimal import Decimal

import pytest

from app.config import get_settings
from app.services.cleaning.engine import DeclarativeCleaningEngine, RawFieldInput
from app.services.cleaning.registry import (
    normalize_fiscal_period,
    normalize_metric_unit,
    parse_cn_date,
    parse_cn_or_numeric_amount,
    parse_metric_number,
    parse_percentage_to_decimal,
)


@pytest.fixture()
def contract_engine() -> DeclarativeCleaningEngine:
    cfg = get_settings()
    return DeclarativeCleaningEngine.from_yaml(cfg.mappings_dir / cfg.contract_rules_file)


@pytest.fixture()
def report_engine() -> DeclarativeCleaningEngine:
    cfg = get_settings()
    return DeclarativeCleaningEngine.from_yaml(cfg.mappings_dir / cfg.report_rules_file)


# ---------------- 正向用例 ----------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("¥1,205,000.00", "1205000.00"),
        ("￥1,205,000.00元", "1205000.00"),
        ("RMB 1,205,000.00", "1205000.00"),
        ("128.5万元", "1285000.00"),
        ("1.2亿元", "120000000.00"),
        ("人民币壹佰贰拾捌万伍仟元整", "1285000.00"),
        ("壹仟贰佰叁拾肆元伍角陆分", "1234.56"),
        ("1000.05", "1000.05"),
    ],
)
def test_parse_amount_positive_and_decimal_precision(raw: str, expected: str) -> None:
    cleaned = parse_cn_or_numeric_amount(raw)
    assert cleaned == expected
    assert Decimal(cleaned) == Decimal(expected)


def test_decimal_arithmetic_has_no_float_error() -> None:
    # 0.1 + 0.2 在 float 下存在误差，Decimal 必须精确等于 0.30
    a = Decimal(parse_cn_or_numeric_amount("0.10"))
    b = Decimal(parse_cn_or_numeric_amount("0.20"))
    assert a + b == Decimal("0.30")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026年1月5日", "2026-01-05"),
        ("2026.01.05", "2026-01-05"),
        ("2026/1/5", "2026-01-05"),
        ("2026-01-05", "2026-01-05"),
        ("20260105", "2026-01-05"),
    ],
)
def test_parse_cn_date_positive(raw: str, expected: str) -> None:
    assert parse_cn_date(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("6%", "0.0600"),
        ("13.0%", "0.1300"),
        ("百分之六", "0.0600"),
        ("百分之十三", "0.1300"),
        ("0.06", "0.0600"),
        ("0%", "0.0000"),
    ],
)
def test_parse_percentage_positive(raw: str, expected: str) -> None:
    assert parse_percentage_to_decimal(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2025年度", "2025-FY"),
        ("2025年报", "2025-FY"),
        ("2026年第一季度", "2026-Q1"),
        ("2026Q1", "2026-Q1"),
        ("2025年半年度", "2025-H1"),
        ("2026年3月", "2026-03"),
        ("2024年12月31日", "2024-FY"),
        ("2024-12-31", "2024-FY"),
        ("2024/12/31", "2024-FY"),
        ("2024.12.31", "2024-FY"),
        ("2024年6月30日", "2024-H1"),
        ("2024-06-30", "2024-H1"),
        ("2024年3月31日", "2024-Q1"),
        ("2024.03.31", "2024-Q1"),
        ("2024年9月30日", "2024-Q3"),
        ("2024/09/30", "2024-Q3"),
    ],
)
def test_normalize_fiscal_period_positive(raw: str, expected: str) -> None:
    assert normalize_fiscal_period(raw) == expected


def test_contract_engine_aliases_and_cross_rules_pass(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    result = contract_engine.clean_record(
        [
            RawFieldInput(raw_key="Contract Number", raw_value=" ht-2026-001 "),
            RawFieldInput(raw_key="合同名称", raw_value="云服务采购协议(年度)"),
            RawFieldInput(raw_key="Party A", raw_value="星河科技(北京)有限公司"),
            RawFieldInput(raw_key="供应方", raw_value="蓝海数据有限公司"),
            RawFieldInput(raw_key="合同总价", raw_value="128.5万元"),
            RawFieldInput(raw_key="大写金额", raw_value="人民币壹佰贰拾捌万伍仟元整"),
            RawFieldInput(raw_key="币种", raw_value="人民币"),
            RawFieldInput(raw_key="增值税税率", raw_value="百分之六"),
            RawFieldInput(raw_key="Effective Date", raw_value="2026年1月5日"),
            RawFieldInput(raw_key="到期日期", raw_value="2026.12.31"),
        ]
    )
    assert not result.has_errors
    assert result.safe_ledger_values["contract_no"] == "HT-2026-001"
    assert result.safe_ledger_values["contract_name"] == "云服务采购协议（年度）"
    assert result.safe_ledger_values["party_a"] == "星河科技（北京）有限公司"
    assert result.safe_ledger_values["contract_amount"] == "1285000.00"
    assert result.safe_ledger_values["currency"] == "CNY"
    assert result.safe_ledger_values["tax_rate"] == "0.0600"
    assert result.safe_ledger_values["start_date"] == "2026-01-05"
    assert result.safe_ledger_values["end_date"] == "2026-12-31"
    # transient 字段不进入台账落库字典，但完整保留血缘
    assert "contract_amount_upper_raw" not in result.safe_ledger_values
    assert result.fields["contract_amount_upper_raw"].status == "SUCCESS"
    assert (
        "cross:contract_amount_upper_consistency"
        in result.fields["contract_amount"].applied_rules
    )


def test_report_unit_scaling_to_cny_without_double_scaling(
    report_engine: DeclarativeCleaningEngine,
) -> None:
    # 场景 1: 表格头标注 万元，单元格为纯数字 -> 乘以 10000 归一到 CNY
    r1 = report_engine.clean_record(
        {
            "公司名称": "南方黑芝麻集团股份有限公司",
            "会计期间": "2024年度",
            "指标名称": "营业收入",
            "数值": "246,451.10",
            "单位": "万元",
        }
    )
    assert not r1.has_errors
    assert r1.safe_ledger_values["fiscal_period"] == "2024-FY"
    assert r1.safe_ledger_values["metric_value"] == "2464511000.0000"
    assert r1.safe_ledger_values["metric_unit"] == "CNY"
    assert "scale_unit:x10000->CNY" in r1.fields["metric_value"].applied_rules

    # 场景 2: 单元格本身已含“万元”且单位列也是“万元” -> 严禁二次放大
    r2 = report_engine.clean_record(
        {
            "公司名称": "南方黑芝麻集团股份有限公司",
            "会计期间": "2024年度",
            "指标名称": "营业收入",
            "数值": "246,451.10万元",
            "单位": "万元",
        }
    )
    assert not r2.has_errors
    assert r2.safe_ledger_values["metric_value"] == "2464511000.0000"
    assert normalize_metric_unit("亿元") == "CNY"
    assert parse_metric_number("(12,345.67)") == "-12345.6700"


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.parametrize("bad_date", ["2026-02-30", "2026-13-01", "2025年2月29日", "不是日期"])
def test_parse_cn_date_rejects_invalid_dates(bad_date: str) -> None:
    with pytest.raises(ValueError):
        parse_cn_date(bad_date)


@pytest.mark.parametrize(
    "bad_amount",
    ["面议待定", "", "-5000.00", "--1000", "100-50", "¥abc", "人民币未知元整"],
)
def test_parse_amount_rejects_negative_malformed_and_gibberish(bad_amount: str) -> None:
    with pytest.raises(ValueError):
        parse_cn_or_numeric_amount(bad_amount)


def test_contract_engine_rejects_oversized_amount_and_illegal_vat_rate(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    res = contract_engine.clean_record(
        {
            "contract_no": "HT-2026-BAD1",
            "contract_name": "超额与非法税率测试合同",
            "party_a": "甲方科技有限公司",
            "party_b": "乙方服务有限公司",
            "contract_amount": "999999999999.00",  # 超出 1000 亿上限
            "tax_rate": "7%",  # 非法定增值税档位
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        }
    )
    assert res.has_errors
    assert res.fields["contract_amount"].status == "FAILED"
    assert res.safe_ledger_values["contract_amount"] is None
    assert res.fields["tax_rate"].status == "FAILED"
    assert "法定增值税" in (res.fields["tax_rate"].error_reason or "")
    assert res.safe_ledger_values["tax_rate"] is None


def test_contract_engine_catches_amount_upper_mismatch_100_yuan(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    res = contract_engine.clean_record(
        {
            "contract_no": "HT-2026-DIFF",
            "contract_name": "大小写金额矛盾合同",
            "party_a": "甲方有限公司",
            "party_b": "乙方有限公司",
            "contract_amount": "1,000,000.00",
            "contract_amount_upper_raw": "人民币壹佰万零壹佰元整",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        }
    )
    assert res.has_errors
    assert res.fields["contract_amount"].status == "FAILED"
    assert "差额=100.00" in (res.fields["contract_amount"].error_reason or "")
    assert len(res.cross_field_errors) == 1


def test_contract_engine_catches_inverted_dates_and_nullifies_end_date(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    res = contract_engine.clean_record(
        {
            "contract_no": "HT-2026-DATE",
            "contract_name": "日期倒置测试合同",
            "party_a": "甲方有限公司",
            "party_b": "乙方有限公司",
            "contract_amount": "50000.00",
            "start_date": "2026-10-01",
            "end_date": "2026-01-01",
        }
    )
    assert res.has_errors
    assert res.fields["end_date"].status == "FAILED"
    assert "不能早于" in (res.fields["end_date"].error_reason or "")
    # 为保护 PostgreSQL ck_contract_ledger_date_order 约束，安全落库值必须置 None
    assert res.safe_ledger_values["end_date"] is None


def test_contract_engine_reports_missing_required_fields_in_lineage(
    contract_engine: DeclarativeCleaningEngine,
) -> None:
    res = contract_engine.clean_record({"contract_name": "缺字段合同"})
    assert res.fields["contract_no"].status == "FAILED"
    assert res.fields["party_a"].status == "FAILED"
    assert res.fields["contract_amount"].status == "FAILED"
    assert "check:required" in res.fields["contract_no"].applied_rules


def test_report_batch_catches_component_sum_error_over_1_percent(
    report_engine: DeclarativeCleaningEngine,
) -> None:
    # 总项 1,000,000，分项之和 500,000 + 450,000 = 950,000（偏差 5% > 1%）
    results = report_engine.clean_batch(
        [
            {
                "entity_name": "测试集团股份有限公司",
                "fiscal_period": "2025年度",
                "metric_name": "营业收入",
                "metric_value": "1,000,000.00",
                "metric_unit": "元",
            },
            {
                "entity_name": "测试集团股份有限公司",
                "fiscal_period": "2025年度",
                "metric_name": "食品分部收入",
                "metric_value": "500,000.00",
                "metric_unit": "元",
                "parent_metric": "营业收入",
            },
            {
                "entity_name": "测试集团股份有限公司",
                "fiscal_period": "2025年度",
                "metric_name": "电商分部收入",
                "metric_value": "450,000.00",
                "metric_unit": "元",
                "parent_metric": "营业收入",
            },
        ]
    )
    total_rec = results[0]
    assert total_rec.has_errors
    assert total_rec.fields["metric_value"].status == "FAILED"
    assert "5.00%" in (total_rec.fields["metric_value"].error_reason or "")
    assert "cross:report_component_sum_tolerance" in total_rec.fields["metric_value"].applied_rules
    assert not results[1].has_errors
    assert not results[2].has_errors


@pytest.mark.parametrize(
    "bad_period",
    [
        "去年冬天",
        "2024年2月30日",
        "2025-02-29",
        "2024-13-31",
        "2024年5月15日",
        "2024-12-30",
        "2024/06/29",
        "2024.03.30",
    ],
)
def test_report_engine_rejects_invalid_and_non_period_end_dates(bad_period: str) -> None:
    with pytest.raises(ValueError):
        normalize_fiscal_period(bad_period)


def test_report_engine_rejects_negative_and_oversized_tax_rate() -> None:
    with pytest.raises(ValueError):
        parse_percentage_to_decimal("-6%")
    with pytest.raises(ValueError):
        parse_percentage_to_decimal("150%")
