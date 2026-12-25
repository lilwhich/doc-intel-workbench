from __future__ import annotations

import ast
from decimal import ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation
from typing import Any

from pydantic import BaseModel

_ALLOWED_FUNCTIONS: frozenset[str] = frozenset(
    {"round", "abs", "min", "max", "sum", "pct_change", "ratio"}
)
_AGGREGATE_FUNCTIONS: frozenset[str] = frozenset({"sum", "min", "max"})
_MAX_COLLECTION_ITEMS = 500
_MAX_POWER_BASE_FOR_LARGE_EXP = Decimal("1e12")
_MAX_RESULT_ABS_EXPONENT = 60
_MAX_RESULT_CHARS = 128


class CalcValidationError(ValueError):
    """AST 安全计算器拒绝或运算错误。"""


class CalcToolResult(BaseModel):
    ok: bool
    expression: str
    result: str | None = None
    formatted_percent: str | None = None
    error: str | None = None


def _ensure_safe_decimal(
    value: Decimal,
    *,
    max_abs_exponent: int = _MAX_RESULT_ABS_EXPONENT,
) -> Decimal:
    """拒绝 Infinity / NaN 与极端数量级指数，防内存/字符串膨胀 DoS。"""
    if not value.is_finite():
        raise CalcValidationError("安全拦截：计算结果超出有限数值范围（禁止 Infinity / NaN）")
    if value != 0 and abs(value.adjusted()) > max_abs_exponent:
        raise CalcValidationError(
            f"安全拦截：计算结果数量级（10^{value.adjusted()}）超过安全上限（±{max_abs_exponent}）"
        )
    return value


def _format_decimal_plain(
    value: Decimal,
    *,
    max_chars: int = _MAX_RESULT_CHARS,
) -> str:
    """将有限 Decimal 转为精确非科学计数法字符串，兼容 10**28 等大整数且严格限制长度。"""
    _ensure_safe_decimal(value)
    if value == 0:
        return "0"
    # 直接定点格式化，避免 quantize(Decimal(1)) 在 29+ 位大整数（如 10**28）下报错
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in {"-0", ""}:
        return "0"
    if len(text) > max_chars:
        raise CalcValidationError(
            f"安全拦截：计算结果字符长度（{len(text)}）超过安全上限（{max_chars}）"
        )
    return text


def _ast_depth(node: ast.AST) -> int:
    children = list(ast.iter_child_nodes(node))
    if not children:
        return 1
    return 1 + max(_ast_depth(child) for child in children)


class SafeASTCalculator:
    """
    基于 Python 标准库 ast.parse(..., mode='eval') 的安全计算器：
    - 严禁调用 eval() / exec()；
    - 全程使用 Decimal 精确算术，消除浮点误差；
    - 严格节点白名单、表达式长度、AST 深度与指数防 DoS 护栏。
    """

    def __init__(
        self,
        *,
        max_expr_length: int = 256,
        max_ast_depth: int = 20,
        max_exponent: int = 100,
    ) -> None:
        self._max_expr_length = max_expr_length
        self._max_ast_depth = max_ast_depth
        self._max_exponent = max_exponent

    def evaluate(self, expression: str) -> CalcToolResult:
        if not isinstance(expression, str) or not expression.strip():
            return CalcToolResult(
                ok=False,
                expression=str(expression or ""),
                error="计算表达式不能为空",
            )

        expr = expression.strip()
        if len(expr) > self._max_expr_length:
            return CalcToolResult(
                ok=False,
                expression=expr[: self._max_expr_length],
                error=f"表达式长度超过安全上限（最大 {self._max_expr_length} 字符）",
            )
        if "__" in expr:
            return CalcToolResult(
                ok=False,
                expression=expr,
                error="安全拦截：禁止包含双下划线标识符或属性",
            )

        try:
            tree = ast.parse(expr, mode="eval")
        except SyntaxError as exc:
            return CalcToolResult(
                ok=False,
                expression=expr,
                error=f"表达式语法不合法：{exc.msg}",
            )

        depth = _ast_depth(tree)
        if depth > self._max_ast_depth:
            return CalcToolResult(
                ok=False,
                expression=expr,
                error=f"表达式嵌套深度（{depth}）超过安全上限（{self._max_ast_depth}）",
            )

        try:
            value, percent_hint = self._eval_node(tree.body, allow_sequence=False)
            if not isinstance(value, Decimal):
                raise CalcValidationError("顶层表达式必须求值为单个数值")
            plain = _format_decimal_plain(value)
            formatted_pct: str | None = None
            if percent_hint == "pct_change":
                rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                formatted_pct = f"{format(rounded, 'f')}%"
            elif percent_hint == "ratio":
                rounded = (value * Decimal("100")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                formatted_pct = f"{format(rounded, 'f')}%"
            return CalcToolResult(
                ok=True,
                expression=expr,
                result=plain,
                formatted_percent=formatted_pct,
            )
        except (CalcValidationError, InvalidOperation, DivisionByZero, OverflowError) as exc:
            return CalcToolResult(
                ok=False,
                expression=expr,
                error=str(exc),
            )

    def _eval_node(
        self,
        node: ast.AST,
        *,
        allow_sequence: bool,
    ) -> tuple[Decimal | list[Decimal], str | None]:
        # 1. 数字字面量（禁止 bool / str / bytes / None / complex / Infinity / NaN）
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise CalcValidationError(
                    f"安全拦截：仅允许数值字面量，拒绝 {type(node.value).__name__}"
                )
            try:
                dec = Decimal(str(node.value))
            except InvalidOperation as exc:
                raise CalcValidationError(f"非法数值常量：{node.value}") from exc
            return _ensure_safe_decimal(dec), None

        # 2. 一元运算 + / -
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub)):
                raise CalcValidationError(
                    f"安全拦截：禁止一元运算符 {type(node.op).__name__}"
                )
            operand, _ = self._eval_node(node.operand, allow_sequence=False)
            assert isinstance(operand, Decimal)
            res = operand if isinstance(node.op, ast.UAdd) else -operand
            return _ensure_safe_decimal(res), None

        # 3. 二元运算 + / - / * / / / **
        if isinstance(node, ast.BinOp):
            left, _ = self._eval_node(node.left, allow_sequence=False)
            right, _ = self._eval_node(node.right, allow_sequence=False)
            assert isinstance(left, Decimal) and isinstance(right, Decimal)

            if isinstance(node.op, ast.Add):
                return _ensure_safe_decimal(left + right), None
            if isinstance(node.op, ast.Sub):
                return _ensure_safe_decimal(left - right), None
            if isinstance(node.op, ast.Mult):
                return _ensure_safe_decimal(left * right), None
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise CalcValidationError("除数不能为零")
                return _ensure_safe_decimal(left / right), None
            if isinstance(node.op, ast.Pow):
                return _ensure_safe_decimal(self._safe_pow(left, right)), None
            raise CalcValidationError(f"安全拦截：禁止二元运算符 {type(node.op).__name__}")

        # 4. 列表 / 元组（仅允许作为聚合函数参数）
        if isinstance(node, (ast.List, ast.Tuple)):
            if not allow_sequence:
                raise CalcValidationError("安全拦截：列表或元组仅允许作为聚合函数参数")
            if len(node.elts) > _MAX_COLLECTION_ITEMS:
                raise CalcValidationError(
                    f"聚合参数元素数量超过安全上限（最大 {_MAX_COLLECTION_ITEMS}）"
                )
            items: list[Decimal] = []
            for elt in node.elts:
                val, _ = self._eval_node(elt, allow_sequence=False)
                assert isinstance(val, Decimal)
                items.append(val)
            return items, None

        # 5. 白名单函数调用（严格禁止属性调用、lambda、关键字参数注入）
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise CalcValidationError("安全拦截：仅允许调用白名单顶层函数，禁止属性或链式调用")
            func_name = node.func.id
            if func_name not in _ALLOWED_FUNCTIONS:
                raise CalcValidationError(
                    f"安全拦截：函数 {func_name} 不在允许白名单内"
                )
            if node.keywords:
                raise CalcValidationError("安全拦截：计算器函数不支持关键字参数")
            return self._eval_call(func_name, node.args)

        # 其余所有 AST 节点（Attribute / Subscript / Lambda / Comprehension / Name 等）一律拒绝
        raise CalcValidationError(f"安全拦截：禁止表达式节点 {type(node).__name__}")

    def _safe_pow(self, base: Decimal, exponent: Decimal) -> Decimal:
        _ensure_safe_decimal(base)
        _ensure_safe_decimal(exponent)
        if abs(exponent) > Decimal(self._max_exponent):
            raise CalcValidationError(
                f"安全拦截：幂指数绝对值超过上限（最大 {self._max_exponent}）"
            )
        if abs(base) > _MAX_POWER_BASE_FOR_LARGE_EXP and abs(exponent) > Decimal(6):
            raise CalcValidationError("安全拦截：底数与指数过大，拒绝高开销幂运算")
        if base == 0 and exponent < 0:
            raise CalcValidationError("除数不能为零：0 的负次幂无意义")
        if base < 0 and exponent != exponent.to_integral_value():
            raise CalcValidationError("不支持负数的非整数次幂")
        # 预估结果数量级，阻断 ((((10**-100)**100)**99)) 等链式幂指数膨胀 DoS
        if base != 0 and abs(base) != Decimal(1):
            est_exp = abs(Decimal(base.adjusted()) * exponent)
            if est_exp > Decimal(_MAX_RESULT_ABS_EXPONENT):
                raise CalcValidationError(
                    "安全拦截：幂运算结果数量级超过安全上限，拒绝高开销展开"
                )
        try:
            result = base**exponent
        except (InvalidOperation, OverflowError) as exc:
            raise CalcValidationError(f"幂运算溢出或非法：{exc}") from exc
        return _ensure_safe_decimal(result)

    def _eval_call(
        self,
        func_name: str,
        arg_nodes: list[ast.expr],
    ) -> tuple[Decimal, str | None]:
        if not arg_nodes:
            raise CalcValidationError(f"函数 {func_name} 缺少参数")

        if func_name == "abs":
            if len(arg_nodes) != 1:
                raise CalcValidationError("abs() 仅接受 1 个参数")
            val, _ = self._eval_node(arg_nodes[0], allow_sequence=False)
            assert isinstance(val, Decimal)
            return abs(val), None

        if func_name == "round":
            if len(arg_nodes) not in {1, 2}:
                raise CalcValidationError("round() 接受 1 或 2 个参数")
            val, _ = self._eval_node(arg_nodes[0], allow_sequence=False)
            assert isinstance(val, Decimal)
            ndigits = 0
            if len(arg_nodes) == 2:
                d_val, _ = self._eval_node(arg_nodes[1], allow_sequence=False)
                assert isinstance(d_val, Decimal)
                if d_val != d_val.to_integral_value():
                    raise CalcValidationError("round() 的小数位数必须为整数")
                ndigits = int(d_val)
                if ndigits < 0 or ndigits > 10:
                    raise CalcValidationError("round() 小数位数需在 0 到 10 之间")
            quant = Decimal("1") if ndigits == 0 else Decimal(f"1e-{ndigits}")
            return val.quantize(quant, rounding=ROUND_HALF_UP), None

        if func_name == "pct_change":
            if len(arg_nodes) != 2:
                raise CalcValidationError("pct_change(current, previous) 需要 2 个参数")
            cur, _ = self._eval_node(arg_nodes[0], allow_sequence=False)
            prev, _ = self._eval_node(arg_nodes[1], allow_sequence=False)
            assert isinstance(cur, Decimal) and isinstance(prev, Decimal)
            if prev == 0:
                raise CalcValidationError("除数不能为零：pct_change 的基期值 previous 为 0")
            pct = ((cur - prev) / prev) * Decimal("100")
            return pct, "pct_change"

        if func_name == "ratio":
            if len(arg_nodes) != 2:
                raise CalcValidationError("ratio(part, total) 需要 2 个参数")
            part, _ = self._eval_node(arg_nodes[0], allow_sequence=False)
            total, _ = self._eval_node(arg_nodes[1], allow_sequence=False)
            assert isinstance(part, Decimal) and isinstance(total, Decimal)
            if total == 0:
                raise CalcValidationError("除数不能为零：ratio 的分母 total 为 0")
            return part / total, "ratio"

        if func_name in _AGGREGATE_FUNCTIONS:
            values = self._collect_aggregate_values(func_name, arg_nodes)
            if not values:
                raise CalcValidationError(f"{func_name}() 不能为空列表")
            if func_name == "sum":
                return sum(values, Decimal("0")), None
            if func_name == "min":
                return min(values), None
            if func_name == "max":
                return max(values), None

        raise CalcValidationError(f"不支持的函数：{func_name}")

    def _collect_aggregate_values(
        self, func_name: str, arg_nodes: list[ast.expr]
    ) -> list[Decimal]:
        if len(arg_nodes) == 1 and isinstance(arg_nodes[0], (ast.List, ast.Tuple)):
            seq, _ = self._eval_node(arg_nodes[0], allow_sequence=True)
            assert isinstance(seq, list)
            return seq
        values: list[Decimal] = []
        for arg in arg_nodes:
            val, _ = self._eval_node(arg, allow_sequence=False)
            assert isinstance(val, Decimal)
            values.append(val)
        return values


def evaluate_safe_expression(
    expression: str,
    *,
    max_expr_length: int = 256,
    max_ast_depth: int = 20,
    max_exponent: int = 100,
) -> CalcToolResult:
    calc = SafeASTCalculator(
        max_expr_length=max_expr_length,
        max_ast_depth=max_ast_depth,
        max_exponent=max_exponent,
    )
    return calc.evaluate(expression)


def to_tool_payload(result: CalcToolResult) -> dict[str, Any]:
    return result.model_dump(exclude_none=True)
