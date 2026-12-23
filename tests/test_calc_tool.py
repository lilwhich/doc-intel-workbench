from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.agent.calc_tool import SafeASTCalculator, evaluate_safe_expression

# ---------------- 正向用例 ----------------


def test_calc_exact_decimal_arithmetic_no_float_drift() -> None:
    res = evaluate_safe_expression("0.1 + 0.2")
    assert res.ok is True
    assert res.result == "0.3"
    assert Decimal(res.result) == Decimal("0.3")


def test_calc_mixed_operations_and_whitelisted_functions() -> None:
    r_tax = evaluate_safe_expression("round((1205000 - 205000) * 0.06, 2)")
    assert r_tax.ok is True
    assert r_tax.result == "60000"

    r_sum = evaluate_safe_expression("sum([1793140500.79, 699379566.36])")
    assert r_sum.ok is True
    assert r_sum.result == "2492520067.15"

    r_minmax = evaluate_safe_expression("max([10, 25.5, 3]) - min(10, 25.5, 3)")
    assert r_minmax.ok is True
    assert r_minmax.result == "22.5"

    r_abs = evaluate_safe_expression("abs(-128.75)")
    assert r_abs.ok is True
    assert r_abs.result == "128.75"

    # 同比变化 pct_change
    r_yoy = evaluate_safe_expression("pct_change(2464511024.69, 2676505918.69)")
    assert r_yoy.ok is True
    assert r_yoy.formatted_percent == "-7.92%"

    # 分部占比 ratio
    r_ratio = evaluate_safe_expression("ratio(1793140500.79, 2464511024.69)")
    assert r_ratio.ok is True
    assert r_ratio.formatted_percent == "72.76%"


# ---------------- 负面与对抗注入用例（占比 >= 50%，要求 100% 拦截） ----------------


@pytest.mark.parametrize(
    "evil_expr",
    [
        "",
        "   ",
        "__import__('os').system('echo 1')",
        "open('pyproject.toml').read()",
        "().__class__.__mro__",
        "(1).__class__.__base__.__subclasses__()",
        "(lambda x: x + 1)(5)",
        "[x for x in [1, 2, 3]]",
        "eval('1 + 1')",
        "exec('import os')",
        "globals()",
        "locals()",
        "unknown_var + 10",
        "round(1.23, ndigits=1)",
        "[1, 2, 3][0]",
        "(10).real",
        "'abc' + 'def'",
        "True + 1",
        # 除零
        "10 / 0",
        "pct_change(100, 0)",
        "ratio(50, 0)",
        "0 ** -2",
        # 幂运算 DoS
        "10 ** 1000000",
        "2 ** 101",
        "10000000000000 ** 10",
        # 超长表达式
        "1 + " * 100 + "1",
        # 过深嵌套（真实 AST 深度 > 20）
        "(1 + " * 22 + "1" + ")" * 22,
        # 空聚合与参数错误
        "sum([])",
        "round(1.234, 15)",
        "abs(1, 2)",
    ],
)
def test_calc_blocks_100_percent_of_adversarial_and_invalid_expressions(evil_expr: str) -> None:
    calc = SafeASTCalculator(max_expr_length=256, max_ast_depth=20, max_exponent=100)
    res = calc.evaluate(evil_expr)
    assert res.ok is False, f"AST 计算器未拦截危险/非法表达式: {evil_expr}"
    assert res.result is None
    assert res.error
