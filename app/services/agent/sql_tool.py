from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

import sqlglot
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlglot import exp
from sqlglot.errors import ParseError

logger = logging.getLogger(__name__)

# 严格白名单：仅允许访问 3 张业务表与 2 张已核准只读视图（严禁系统表与内部审计/复核表）
ALLOWED_SQL_TABLES: frozenset[str] = frozenset(
    {
        "v_approved_contracts",
        "v_approved_financial_metrics",
        "contract_ledger",
        "financial_metrics_ledger",
        "documents",
    }
)

_RAW_LEDGER_TABLES: frozenset[str] = frozenset(
    {"contract_ledger", "financial_metrics_ledger"}
)
_FINANCIAL_METRIC_TABLES: frozenset[str] = frozenset(
    {"financial_metrics_ledger", "v_approved_financial_metrics"}
)

ALLOWED_SCHEMAS: frozenset[str] = frozenset({"", "public"})

# 内部非白名单表与系统对象，严禁作为 CTE 别名遮蔽或冲突
_FORBIDDEN_CTE_NAMES: frozenset[str] = frozenset(
    {
        "audit_logs",
        "review_queue",
        "cleaning_lineage_logs",
        "query_traces",
        "document_chunks",
        "pg_catalog",
        "information_schema",
        "pg_toast",
        "pg_temp",
    }
)
_FORBIDDEN_CTE_PREFIXES: tuple[str, ...] = ("pg_", "sql_")

# 严格只读分析函数白名单（sqlglot 规范化 exp.Func.sql_name()，小写）
# 彻底取代危险函数黑名单，默认拒绝 table_to_xml* / database_to_xml / pg_ls_* /
# pg_sleep* / pg_try_advisory_lock / repeat / regexp_* / version / current_user 等一切未授权函数
ALLOWED_SQL_FUNCTIONS: frozenset[str] = frozenset(
    {
        # 聚合函数
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "group_concat",
        "array_agg",
        "logical_and",
        "logical_or",
        # 空值与条件比较
        "coalesce",
        "nullif",
        "greatest",
        "least",
        "if",
        # 数值运算
        "abs",
        "round",
        "ceil",
        "floor",
        "trunc",
        "mod",
        "pow",
        "sqrt",
        "sign",
        "div",
        # 安全字符串函数（严禁 repeat / lpad / rpad / regexp_*）
        "lower",
        "upper",
        "trim",
        "length",
        "left",
        "right",
        "substring",
        "replace",
        "concat",
        "concat_ws",
        "split_part",
        "str_position",
        "initcap",
        # 安全日期时间函数
        "extract",
        "timestamp_trunc",
        "date_trunc",
        "time_to_str",
        "str_to_date",
        "date_from_parts",
        "current_date",
        "current_timestamp",
        "date_diff",
        "age",
        # 类型转换与窗口分析函数
        "cast",
        "try_cast",
        "row_number",
        "rank",
        "dense_rank",
        "ntile",
        "lag",
        "lead",
        "first_value",
        "last_value",
    }
)

# sqlglot 解析为 exp.Anonymous 的少量安全只读 PostgreSQL 分析函数白名单
ALLOWED_ANONYMOUS_SQL_FUNCTIONS: frozenset[str] = frozenset(
    {
        "btrim",
        "ltrim",
        "rtrim",
        "age",
        "date_part",
        "to_date",
        "to_number",
        "initcap",
        "div",
        "mod",
        "make_date",
        "char_length",
        "character_length",
        "bool_and",
        "bool_or",
        "string_agg",
    }
)

_SAFE_ROLE_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

# 允许的根节点类型：仅限 SELECT 及纯 SELECT 集合运算
_ALLOWED_ROOT_TYPES: tuple[type[exp.Expression], ...] = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
)

# 任意位置均严禁出现的写操作 / DDL / DCL / TCL / 未知命令节点
_FORBIDDEN_NODE_NAMES: tuple[str, ...] = (
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Alter",
    "Create",
    "TruncateTable",
    "Grant",
    "Revoke",
    "Copy",
    "Merge",
    "Set",
    "SetItem",
    "Command",
    "Transaction",
    "Commit",
    "Rollback",
    "Execute",
    "Prepare",
    "Call",
    "Into",
    "Lock",
    "LoadData",
    "Pragma",
    "Analyze",
    "Vacuum",
    "Attach",
    "Detach",
    "Export",
    "Refresh",
    "Install",
    "Use",
    "Returning",
)
_FORBIDDEN_NODE_TYPES: tuple[type[exp.Expression], ...] = tuple(
    cls
    for name in _FORBIDDEN_NODE_NAMES
    if isinstance((cls := getattr(exp, name, None)), type)
    and issubclass(cls, exp.Expression)
)

_FORBIDDEN_SCHEMA_PREFIXES: frozenset[str] = frozenset(
    {"pg_catalog", "information_schema", "pg_toast", "pg_temp"}
)


SemanticWarningCode = Literal[
    "UNAPPROVED_ROWS_MAY_BE_INCLUDED",
    "MIXED_SCOPE_AGGREGATION",
]


class SQLSemanticWarning(BaseModel):
    code: SemanticWarningCode
    severity: Literal["warning"] = "warning"
    message: str
    tables: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class SQLGuardResult(BaseModel):
    allowed: bool
    rewritten_sql: str | None = None
    reason: str | None = None
    error_code: str | None = None
    referenced_tables: list[str] = Field(default_factory=list)
    limit_applied: int | None = None


class SQLAttemptRecord(BaseModel):
    attempt: int = Field(ge=1)
    intent: str = ""
    raw_sql: str
    rewritten_sql: str | None = None
    status: str  # SUCCESS | BLOCKED | DB_ERROR
    blocked_by_guard: bool = False
    error: str | None = None
    row_count: int = 0
    latency_ms: int = 0
    semantic_warnings: list[SQLSemanticWarning] = Field(default_factory=list)


class SQLQuerySnapshot(BaseModel):
    intent: str = ""
    sql: str
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    semantic_warnings: list[SQLSemanticWarning] = Field(default_factory=list)


class SQLToolExecutionResult(BaseModel):
    ok: bool
    blocked_by_guard: bool = False
    raw_sql: str
    rewritten_sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    latency_ms: int = 0
    error: str | None = None
    error_code: str | None = None
    semantic_warnings: list[SQLSemanticWarning] = Field(default_factory=list)
    semantic_warning_notice: str | None = None


def _extract_positive_int_limit(limit_node: exp.Limit) -> int | None:
    expr = limit_node.expression
    if isinstance(expr, exp.Literal) and not expr.is_string:
        try:
            val = int(expr.this)
            return val
        except (TypeError, ValueError):
            return None
    return None


def _clamp_query_node_limit(
    node: exp.Expression,
    max_rows: int,
    *,
    require_limit: bool,
) -> int | None:
    """
    对单个 SELECT / UNION / INTERSECT / EXCEPT 节点执行 LIMIT 钳位：
    - 同步移除 FETCH 子句避免绕过 LIMIT（原节点有 FETCH 时必须落回受控 LIMIT）；
    - 已有 LIMIT 且 > max_rows 或为非正整数/ALL 时钳位改写为 LIMIT max_rows；
    - 当 require_limit=True 且无 LIMIT 时自动追加 LIMIT max_rows。
    """
    had_fetch = node.args.get("fetch") is not None
    if had_fetch:
        node.set("fetch", None)

    limit_node = node.args.get("limit")
    if isinstance(limit_node, exp.Limit):
        existing = _extract_positive_int_limit(limit_node)
        if existing is not None and 1 <= existing <= max_rows:
            return existing
        limit_node.set("expression", exp.Literal.number(max_rows))
        return max_rows

    if require_limit or had_fetch:
        node.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
        return max_rows
    return None


def _enforce_limits_recursive(stmt: exp.Expression, max_rows: int) -> int:
    """
    将 LIMIT 钳位扩展至最外层、所有 UNION/INTERSECT/EXCEPT 集合运算节点以及子查询内层：
    - 根节点与任意集合运算节点强制存在且 <= max_rows 的 LIMIT；
    - 任意内层 SELECT / 子查询 / CTE / UNION 分支中若存在超限 LIMIT、LIMIT ALL 或 FETCH，
      一律原地钳位改写至 <= max_rows；
    - 非聚合子查询内层同步追加受控 LIMIT，防止子查询大表全量物化。
    """
    root_limit = _clamp_query_node_limit(stmt, max_rows, require_limit=True) or max_rows

    for node in stmt.walk():
        if node is stmt:
            continue
        if isinstance(node, (exp.Union, exp.Intersect, exp.Except)):
            _clamp_query_node_limit(node, max_rows, require_limit=True)
        elif isinstance(node, exp.Select):
            parent = node.parent
            is_subquery_select = isinstance(parent, exp.Subquery)
            is_setop_branch = isinstance(parent, (exp.Union, exp.Intersect, exp.Except))
            has_agg = any(isinstance(sub, exp.AggFunc) for sub in node.find_all(exp.AggFunc))
            require = (is_subquery_select and not has_agg) or (
                is_setop_branch and node.args.get("limit") is not None
            )
            _clamp_query_node_limit(node, max_rows, require_limit=require)

    return root_limit


def _is_forbidden_cte_alias(alias: str) -> bool:
    return (
        not alias
        or alias in _FORBIDDEN_CTE_NAMES
        or alias.startswith(_FORBIDDEN_CTE_PREFIXES)
    )


def _validate_ast_scoped(
    node: exp.Expression,
    *,
    visible_ctes: frozenset[str],
    allowed_tables: frozenset[str],
    referenced_tables: list[str],
) -> SQLGuardResult | None:
    """
    按词法作用域递归校验 AST：
    - 禁止 WITH RECURSIVE；
    - 严禁非递归 CTE 同名遮蔽自身或与系统表/非白名单表冲突（CTE 定义体仅可见外层与前序 CTE）；
    - 禁止 CROSS JOIN 与无连接条件的隐式笛卡尔积；
    - 仅放行白名单只读分析函数；
    - 全树严格禁止写操作 / DDL / DCL / TCL / 行锁 / SELECT INTO / 跨库跨 Schema 访问。
    """
    if isinstance(node, _FORBIDDEN_NODE_TYPES):
        return SQLGuardResult(
            allowed=False,
            reason=f"安全拦截：检测到禁止的 SQL 语法节点 {type(node).__name__}",
            error_code="FORBIDDEN_SQL_NODE",
        )

    # 先按作用域处理当前节点挂载的 WITH 子句
    scope_ctes: frozenset[str] = visible_ctes
    with_clause = node.args.get("with_")
    if isinstance(with_clause, exp.With):
        if with_clause.args.get("recursive"):
            return SQLGuardResult(
                allowed=False,
                reason="安全拦截：禁止使用 WITH RECURSIVE 递归 CTE（防无限递归 DoS）",
                error_code="RECURSIVE_CTE_NOT_ALLOWED",
            )
        mutable_ctes = set(visible_ctes)
        for cte in with_clause.expressions:
            if not isinstance(cte, exp.CTE):
                continue
            alias = (cte.alias_or_name or "").strip().lower()
            if _is_forbidden_cte_alias(alias):
                return SQLGuardResult(
                    allowed=False,
                    reason=(
                        f"安全拦截：禁止 CTE 使用系统表或非白名单表名作为别名（{alias or 'empty'}）"
                    ),
                    error_code="FORBIDDEN_CTE_ALIAS",
                )
            # 非递归 CTE 定义体内只能看到外层与此前已声明的 CTE，严禁引用自身导致同名遮蔽
            if cte.this is not None:
                err = _validate_ast_scoped(
                    cte.this,
                    visible_ctes=frozenset(mutable_ctes),
                    allowed_tables=allowed_tables,
                    referenced_tables=referenced_tables,
                )
                if err is not None:
                    return err
            mutable_ctes.add(alias)
        scope_ctes = frozenset(mutable_ctes)

    if isinstance(node, exp.Select):
        if node.args.get("into") is not None:
            return SQLGuardResult(
                allowed=False,
                reason="安全拦截：禁止使用 SELECT INTO 写入新表",
                error_code="SELECT_INTO_NOT_ALLOWED",
            )
        if node.args.get("locks"):
            return SQLGuardResult(
                allowed=False,
                reason="安全拦截：禁止使用 FOR UPDATE / FOR SHARE 行锁子句",
                error_code="ROW_LOCK_NOT_ALLOWED",
            )

    if isinstance(node, exp.Join):
        kind = (node.kind or "").strip().lower()
        side = (node.side or "").strip().lower()
        if kind == "cross" or side == "cross":
            return SQLGuardResult(
                allowed=False,
                reason="安全拦截：禁止使用 CROSS JOIN 笛卡尔积查询",
                error_code="CROSS_JOIN_NOT_ALLOWED",
            )
        on_expr = node.args.get("on")
        using_expr = node.args.get("using")
        if on_expr is None and not using_expr:
            return SQLGuardResult(
                allowed=False,
                reason="安全拦截：禁止无 ON / USING 连接条件的隐式笛卡尔积 JOIN",
                error_code="UNCONDITIONAL_JOIN_NOT_ALLOWED",
            )
        if on_expr is not None and not any(
            isinstance(sub, exp.Column) for sub in on_expr.walk()
        ):
            return SQLGuardResult(
                allowed=False,
                reason="安全拦截：JOIN 的 ON 条件必须包含有效字段关联，禁止恒真笛卡尔积",
                error_code="UNCONDITIONAL_JOIN_NOT_ALLOWED",
            )

    # 禁止访问系统 Schema 对象或通过 schema.func() 绕过函数校验
    if isinstance(node, exp.Dot):
        left_name = (node.this.name if hasattr(node.this, "name") else "").strip().lower()
        if left_name in _FORBIDDEN_SCHEMA_PREFIXES:
            return SQLGuardResult(
                allowed=False,
                reason=f"安全拦截：禁止访问系统 Schema 对象 {left_name}",
                error_code="FORBIDDEN_SCHEMA_ACCESS",
            )
        if isinstance(node.expression, (exp.Anonymous, exp.Func)):
            return SQLGuardResult(
                allowed=False,
                reason=(
                    "安全拦截：禁止使用带 Schema 限定符的函数调用 "
                    f"{node.sql(dialect='postgres')}"
                ),
                error_code="SCHEMA_QUALIFIED_FUNCTION_NOT_ALLOWED",
            )

    # 严格只读分析函数白名单校验（排除 SQL 逻辑连接符 AND/OR/XOR 与 EXISTS 谓词，
    # 它们在 sqlglot 中继承自 exp.Func，但保留 RegexpLike 等正则节点拦截防 ReDoS）
    if isinstance(node, exp.Anonymous):
        anon_name = (node.name or "").strip().lower()
        if anon_name not in ALLOWED_ANONYMOUS_SQL_FUNCTIONS:
            return SQLGuardResult(
                allowed=False,
                reason=f"安全拦截：函数 {anon_name or 'unknown'} 不在只读分析函数白名单内",
                error_code="FORBIDDEN_SQL_FUNCTION",
            )
    elif isinstance(node, exp.Func) and not isinstance(node, (exp.Connector, exp.Exists)):
        func_name = (node.sql_name() or "").strip().lower()
        if func_name not in ALLOWED_SQL_FUNCTIONS:
            bad_name = func_name or type(node).__name__
            return SQLGuardResult(
                allowed=False,
                reason=f"安全拦截：函数 {bad_name} 不在只读分析函数白名单内",
                error_code="FORBIDDEN_SQL_FUNCTION",
            )

    # 校验所有 Table 引用（严格按当前词法作用域 scope_ctes）
    if isinstance(node, exp.Table):
        catalog = (node.catalog or "").strip().lower()
        schema = (node.db or "").strip().lower()
        tbl_name = (node.name or "").strip().lower()

        if catalog:
            return SQLGuardResult(
                allowed=False,
                reason=f"安全拦截：禁止跨库目录访问 {catalog}.{schema}.{tbl_name}",
                error_code="CROSS_CATALOG_NOT_ALLOWED",
            )
        if schema not in ALLOWED_SCHEMAS:
            return SQLGuardResult(
                allowed=False,
                reason=f"安全拦截：禁止访问非 public Schema 表 {schema}.{tbl_name}",
                error_code="FORBIDDEN_SCHEMA_TABLE",
            )
        # 表函数（如 FROM pg_ls_dir('.')）中 node.this 为 Func/Anonymous，继续递归子节点拦截
        if not isinstance(node.this, (exp.Anonymous, exp.Func)):
            if not tbl_name:
                return SQLGuardResult(
                    allowed=False,
                    reason="安全拦截：检测到无效的空表名引用",
                    error_code="INVALID_TABLE_REFERENCE",
                )
            if not (not schema and tbl_name in scope_ctes):
                if tbl_name not in allowed_tables:
                    return SQLGuardResult(
                        allowed=False,
                        reason=(
                            f"安全拦截：表 {tbl_name} 不在只读白名单"
                            f"（仅允许 {', '.join(sorted(allowed_tables))}）"
                        ),
                        error_code="TABLE_NOT_IN_WHITELIST",
                    )
                if tbl_name not in referenced_tables:
                    referenced_tables.append(tbl_name)

    # 递归校验除已处理的 with_ 外的全部子节点
    for arg_key, arg_val in node.args.items():
        if arg_key == "with_":
            continue
        if isinstance(arg_val, exp.Expression):
            err = _validate_ast_scoped(
                arg_val,
                visible_ctes=scope_ctes,
                allowed_tables=allowed_tables,
                referenced_tables=referenced_tables,
            )
            if err is not None:
                return err
        elif isinstance(arg_val, list):
            for item in arg_val:
                if isinstance(item, exp.Expression):
                    err = _validate_ast_scoped(
                        item,
                        visible_ctes=scope_ctes,
                        allowed_tables=allowed_tables,
                        referenced_tables=referenced_tables,
                    )
                    if err is not None:
                        return err

    return None


def validate_and_rewrite_readonly_sql(
    sql: str,
    *,
    max_rows: int = 50,
    allowed_tables: frozenset[str] = ALLOWED_SQL_TABLES,
) -> SQLGuardResult:
    """
    第一道防线：sqlglot AST 静态只读安全护栏（dialect='postgres'）。
    1. 单语句硬约束；
    2. 根节点仅允许 SELECT / UNION / INTERSECT / EXCEPT，全树禁止写操作、DDL/DCL/TCL、数据修改 CTE；
    3. 词法作用域表白名单校验（阻断 CTE 同名遮蔽、禁止 WITH RECURSIVE 与无条件笛卡尔积）；
    4. 严格只读分析函数白名单（彻底封死系统 XML/文件/目录/锁/休眠/正则 DoS/版本信息函数）；
    5. 最外层、UNION 及子查询内层统一执行 LIMIT <= max_rows 钳位。
    """
    if not sql or not sql.strip():
        return SQLGuardResult(
            allowed=False,
            reason="SQL 语句不能为空",
            error_code="EMPTY_SQL",
        )

    try:
        parsed_raw = sqlglot.parse(sql, read="postgres")
    except ParseError as exc:
        return SQLGuardResult(
            allowed=False,
            reason=f"SQL 语法解析失败，已被 AST 护栏拒绝：{exc}",
            error_code="SQL_PARSE_ERROR",
        )

    statements = [st for st in parsed_raw if st is not None]
    if len(statements) != 1:
        return SQLGuardResult(
            allowed=False,
            reason=f"安全拦截：仅允许单条只读 SQL 语句，检测到 {len(statements)} 条语句",
            error_code="MULTI_STATEMENT_NOT_ALLOWED",
        )

    stmt = statements[0]
    if not isinstance(stmt, _ALLOWED_ROOT_TYPES):
        return SQLGuardResult(
            allowed=False,
            reason=f"安全拦截：仅允许 SELECT 只读查询，拒绝 {type(stmt).__name__} 语句",
            error_code="NON_SELECT_STATEMENT",
        )

    referenced_tables: list[str] = []
    err = _validate_ast_scoped(
        stmt,
        visible_ctes=frozenset(),
        allowed_tables=allowed_tables,
        referenced_tables=referenced_tables,
    )
    if err is not None:
        return err

    applied_limit = _enforce_limits_recursive(stmt, max_rows)
    rewritten_sql = stmt.sql(dialect="postgres")
    return SQLGuardResult(
        allowed=True,
        rewritten_sql=rewritten_sql,
        referenced_tables=referenced_tables,
        limit_applied=applied_limit,
    )


def _iter_filter_expressions(stmt: exp.Expression) -> list[exp.Expression]:
    """收集查询 AST 中全部 WHERE / HAVING / JOIN ON 过滤表达式。"""
    exprs: list[exp.Expression] = []
    for node in stmt.walk():
        if isinstance(node, (exp.Where, exp.Having)) and node.this is not None:
            exprs.append(node.this)
        elif isinstance(node, exp.Join) and node.args.get("on") is not None:
            exprs.append(node.args["on"])
    return exprs


def _is_column_named(node: exp.Expression | None, col_name: str) -> bool:
    if isinstance(node, exp.Column):
        return (node.name or "").strip().lower() == col_name
    return False


def _has_group_by_column(stmt: exp.Expression, col_name: str) -> bool:
    for group_node in stmt.find_all(exp.Group):
        for col in group_node.find_all(exp.Column):
            if (col.name or "").strip().lower() == col_name:
                return True
    return False


def _extract_filter_predicates_for_column(
    filter_exprs: list[exp.Expression],
    col_name: str,
) -> tuple[bool, bool, set[str]]:
    """
    检查指定列在过滤子句中的约束形态，返回：
    (has_effective_filter, has_single_value_filter, in_literal_values)
    - 忽略无实际业务过滤效力的 IS NOT NULL；
    - 识别 = / != / <> / LIKE / ILIKE / IN (...) 约束；
    - 收集 IN 列表中去重后的字符串字面量，用于检测跨口径混合 IN。
    """
    has_effective = False
    has_single_value = False
    in_values: set[str] = set()

    for root in filter_exprs:
        for node in root.walk():
            if isinstance(node, exp.EQ):
                if _is_column_named(node.this, col_name) or _is_column_named(
                    node.expression, col_name
                ):
                    has_effective = True
                    has_single_value = True
            elif isinstance(node, exp.NEQ):
                if _is_column_named(node.this, col_name) or _is_column_named(
                    node.expression, col_name
                ):
                    has_effective = True
            elif isinstance(node, (exp.Like, exp.ILike)):
                if _is_column_named(node.this, col_name):
                    has_effective = True
            elif isinstance(node, exp.In) and _is_column_named(node.this, col_name):
                has_effective = True
                lits: set[str] = set()
                for item in node.expressions or []:
                    if isinstance(item, exp.Literal):
                        lits.add(str(item.this).strip().lower())
                in_values.update(lits)
                if len(lits) == 1:
                    has_single_value = True

    return has_effective, has_single_value, in_values


def analyze_sql_semantics(
    sql: str,
    *,
    referenced_tables: list[str] | None = None,
) -> list[SQLSemanticWarning]:
    """
    确定性 SQL 后置语义防错账校验（纯 sqlglot AST，零 LLM）：
    1. UNAPPROVED_ROWS_MAY_BE_INCLUDED：
       直接查询原始基表 contract_ledger / financial_metrics_ledger 且未在 WHERE/HAVING/ON
       有效过滤 review_status，也未按 review_status 分组，可能混入 PENDING_REVIEW 未复核数据；
    2. MIXED_SCOPE_AGGREGATION：
       对 financial_metrics_ledger / v_approved_financial_metrics 执行聚合（SUM/AVG/COUNT 等），
       但未按 reporting_scope 过滤单一口径或分组（或 IN 显式混合多个 reporting_scope），
       且未同时精确限定单主体 entity_name 与单指标 metric_name，存在合并/母公司/分部跨口径错加风险。
    """
    if not sql or not sql.strip():
        return []
    try:
        parsed = [st for st in sqlglot.parse(sql, read="postgres") if st is not None]
    except ParseError:
        return []
    if len(parsed) != 1:
        return []

    stmt = parsed[0]
    if referenced_tables is None:
        tables = sorted(
            {
                (tbl.name or "").strip().lower()
                for tbl in stmt.find_all(exp.Table)
                if not isinstance(tbl.this, (exp.Anonymous, exp.Func)) and tbl.name
            }
        )
    else:
        tables = [t.strip().lower() for t in referenced_tables]

    table_set = set(tables)
    filter_exprs = _iter_filter_expressions(stmt)
    warnings: list[SQLSemanticWarning] = []

    # 1. 未复核记录混入风险校验
    raw_ledger_hits = sorted(table_set.intersection(_RAW_LEDGER_TABLES))
    if raw_ledger_hits:
        has_review_filter, _, _ = _extract_filter_predicates_for_column(
            filter_exprs, "review_status"
        )
        has_review_group = _has_group_by_column(stmt, "review_status")
        if not has_review_filter and not has_review_group:
            warnings.append(
                SQLSemanticWarning(
                    code="UNAPPROVED_ROWS_MAY_BE_INCLUDED",
                    message=(
                        f"查询直接访问原始基表（{', '.join(raw_ledger_hits)}）且未过滤或分组 "
                        "review_status，结果可能包含 PENDING_REVIEW 未复核记录。"
                        "统计汇总请改用已核准视图 v_approved_contracts / "
                        "v_approved_financial_metrics，"
                        "或在 WHERE 中显式限定 review_status。"
                    ),
                    tables=raw_ledger_hits,
                    details={"missing_filter": "review_status"},
                )
            )

    # 2. 财务指标跨口径聚合风险校验
    fin_hits = sorted(table_set.intersection(_FINANCIAL_METRIC_TABLES))
    if fin_hits and any(isinstance(n, exp.AggFunc) for n in stmt.find_all(exp.AggFunc)):
        has_scope_filter, has_single_scope, scope_in_values = (
            _extract_filter_predicates_for_column(filter_exprs, "reporting_scope")
        )
        has_scope_group = _has_group_by_column(stmt, "reporting_scope")

        # 显式使用 reporting_scope IN (...) 混合多个口径且未 GROUP BY reporting_scope
        multi_scope_in = len(scope_in_values) >= 2 and not has_scope_group

        has_entity_filter, has_single_entity, _ = _extract_filter_predicates_for_column(
            filter_exprs, "entity_name"
        )
        has_metric_filter, has_single_metric, _ = _extract_filter_predicates_for_column(
            filter_exprs, "metric_name"
        )
        has_entity_group = _has_group_by_column(stmt, "entity_name")
        has_metric_group = _has_group_by_column(stmt, "metric_name")

        # 安全口径条件：
        # (a) 已按 reporting_scope 单值过滤或 GROUP BY reporting_scope（且无多口径混合 IN）；
        # (b) 或已精确限定/分组 entity_name + metric_name（避免同一主体下合并行与分部行混加）。
        scope_safely_constrained = (
            (has_single_scope or has_scope_group) and not multi_scope_in
        ) or (
            (has_single_entity or has_entity_group or has_entity_filter)
            and (has_single_metric or has_metric_group)
            and not multi_scope_in
        )

        if multi_scope_in or not scope_safely_constrained:
            scopes_csv = ", ".join(sorted(scope_in_values))
            reason_detail = (
                f"WHERE 中 reporting_scope IN ({scopes_csv}) 混合多口径且未分组"
                if multi_scope_in
                else (
                    "聚合查询未限定单一 reporting_scope（或按 reporting_scope 分组），"
                    "存在合并/母公司/分部口径错加风险"
                )
            )
            warnings.append(
                SQLSemanticWarning(
                    code="MIXED_SCOPE_AGGREGATION",
                    message=(
                        f"财务台账聚合查询存在跨口径错账风险：{reason_detail}。"
                        "请改查 v_approved_financial_metrics 并在 WHERE 中显式限定 "
                        "reporting_scope（'consolidated' / 'parent' / 'segment'）"
                        "或按 reporting_scope 分组。"
                    ),
                    tables=fin_hits,
                    details={
                        "has_scope_filter": has_scope_filter,
                        "has_scope_group": has_scope_group,
                        "scope_in_values": sorted(scope_in_values),
                    },
                )
            )

    return warnings


def format_semantic_warning_notice(warnings: list[SQLSemanticWarning]) -> str | None:
    if not warnings:
        return None
    lines = [
        "【SQL 语义防错账告警】本次查询触发语义风险提示，该批结果不会进入引用核验豁免池："
    ]
    for item in warnings:
        lines.append(f"- [{item.code}] {item.message}")
    lines.append(
        "请优先改用 v_approved_contracts / v_approved_financial_metrics 并限定口径后重新查询。"
    )
    return "\n".join(lines)


def _serialize_db_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (dict, list)):
        return value
    return value


def _sanitize_db_error(exc: Exception) -> str:
    raw_msg = str(getattr(exc, "orig", exc))
    first_line = raw_msg.splitlines()[0].strip() if raw_msg else "数据库查询执行失败"
    # 剥离可能包含的连接串前缀，仅保留对 LLM 自修复有用的列名/语法提示
    if "postgresql" in first_line.lower():
        return "数据库只读查询执行失败，请检查字段名与 SQL 语法"
    return first_line[:300]


class SafeSQLTool:
    """
    带三重纵深防御的只读 Text-to-SQL 工具：
    - 防线 1：sqlglot AST 静态只读护栏 + 作用域表白名单 + 函数白名单 + 递归 LIMIT 钳位；
    - 防线 2：PostgreSQL 事务内 SET LOCAL TRANSACTION READ ONLY + SET LOCAL statement_timeout；
    - 防线 3：条件启用最小权限只读角色 SET LOCAL ROLE doc_intel_sql_ro（仅 3 张业务表 SELECT）。
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        max_rows: int = 50,
        statement_timeout_ms: int = 3000,
        readonly_role: str | None = "doc_intel_sql_ro",
    ) -> None:
        self._session_factory = session_factory
        self._max_rows = max_rows
        self._statement_timeout_ms = statement_timeout_ms
        cleaned_role = (readonly_role or "").strip().lower()
        self._readonly_role: str | None = (
            cleaned_role if cleaned_role and _SAFE_ROLE_IDENT_RE.fullmatch(cleaned_role) else None
        )
        self._role_available: bool | None = None

    @property
    def max_rows(self) -> int:
        return self._max_rows

    @property
    def statement_timeout_ms(self) -> int:
        return self._statement_timeout_ms

    @property
    def readonly_role(self) -> str | None:
        return self._readonly_role

    async def _can_use_readonly_role(self, session: AsyncSession) -> bool:
        if not self._readonly_role:
            return False
        if self._role_available is not None:
            return self._role_available
        try:
            row = (
                await session.execute(
                    text(
                        "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname = :rol) "
                        "AND pg_has_role(current_user, :rol, 'MEMBER')"
                    ),
                    {"rol": self._readonly_role},
                )
            ).scalar_one()
            self._role_available = bool(row)
        except Exception:
            self._role_available = False
        return self._role_available

    async def execute(self, sql: str) -> SQLToolExecutionResult:
        start_ts = time.perf_counter()
        guard = validate_and_rewrite_readonly_sql(sql, max_rows=self._max_rows)
        if not guard.allowed or not guard.rewritten_sql:
            elapsed = max(0, int((time.perf_counter() - start_ts) * 1000))
            return SQLToolExecutionResult(
                ok=False,
                blocked_by_guard=True,
                raw_sql=sql,
                rewritten_sql=None,
                latency_ms=elapsed,
                error=guard.reason or "SQL 未通过 AST 安全护栏",
                error_code=guard.error_code or "SQL_GUARD_BLOCKED",
            )

        rewritten = guard.rewritten_sql
        try:
            async with self._session_factory() as session, session.begin():
                use_role = await self._can_use_readonly_role(session)
                # 第二/三道防线：数据库内核层只读事务 + 语句超时 + 最小权限只读角色隔离
                await session.execute(text("SET LOCAL TRANSACTION READ ONLY"))
                await session.execute(
                    text(f"SET LOCAL statement_timeout = '{int(self._statement_timeout_ms)}ms'")
                )
                if use_role and self._readonly_role:
                    await session.execute(text(f'SET LOCAL ROLE "{self._readonly_role}"'))
                result = await session.execute(text(rewritten))
                columns = list(result.keys())
                raw_rows = result.fetchmany(self._max_rows)

            serialized_rows = [
                {col: _serialize_db_value(val) for col, val in zip(columns, row, strict=False)}
                for row in raw_rows
            ]
            semantic_warnings = analyze_sql_semantics(
                rewritten,
                referenced_tables=guard.referenced_tables,
            )
            warning_notice = format_semantic_warning_notice(semantic_warnings)
            elapsed = max(0, int((time.perf_counter() - start_ts) * 1000))
            return SQLToolExecutionResult(
                ok=True,
                blocked_by_guard=False,
                raw_sql=sql,
                rewritten_sql=rewritten,
                columns=columns,
                rows=serialized_rows,
                row_count=len(serialized_rows),
                latency_ms=elapsed,
                semantic_warnings=semantic_warnings,
                semantic_warning_notice=warning_notice,
            )
        except (DBAPIError, SQLAlchemyError) as exc:
            elapsed = max(0, int((time.perf_counter() - start_ts) * 1000))
            safe_err = _sanitize_db_error(exc)
            logger.info("SafeSQLTool DB error (recoverable): %s", safe_err)
            return SQLToolExecutionResult(
                ok=False,
                blocked_by_guard=False,
                raw_sql=sql,
                rewritten_sql=rewritten,
                latency_ms=elapsed,
                error=safe_err,
                error_code="SQL_EXECUTION_ERROR",
            )
