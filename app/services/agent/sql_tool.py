from __future__ import annotations

import logging
import time
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import sqlglot
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlglot import exp
from sqlglot.errors import ParseError

logger = logging.getLogger(__name__)

# 严格白名单：仅允许访问 3 张业务表（严禁系统表与内部审计/复核表）
ALLOWED_SQL_TABLES: frozenset[str] = frozenset(
    {
        "contract_ledger",
        "financial_metrics_ledger",
        "documents",
    }
)

ALLOWED_SCHEMAS: frozenset[str] = frozenset({"", "public"})

# 危险函数黑名单（忽略大小写）
FORBIDDEN_SQL_FUNCTIONS: frozenset[str] = frozenset(
    {
        "pg_sleep",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "lo_import",
        "lo_export",
        "lo_get",
        "lo_put",
        "dblink",
        "dblink_exec",
        "dblink_connect",
        "current_setting",
        "set_config",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "query_to_xml",
        "pg_advisory_lock",
        "pg_advisory_xact_lock",
    }
)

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


class SQLQuerySnapshot(BaseModel):
    intent: str = ""
    sql: str
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False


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


def _extract_positive_int_limit(limit_node: exp.Limit) -> int | None:
    expr = limit_node.expression
    if isinstance(expr, exp.Literal) and not expr.is_string:
        try:
            val = int(expr.this)
            return val
        except (TypeError, ValueError):
            return None
    return None


def _enforce_outer_limit(stmt: exp.Expression, max_rows: int) -> int:
    """
    强制对最外层查询执行 LIMIT 钳位：
    - 无 LIMIT 时自动追加 LIMIT max_rows；
    - 已有 LIMIT 且 > max_rows 或为非正整数/ALL 时钳位改写为 LIMIT max_rows；
    - 同步移除超出上限的 FETCH 子句，避免绕过 LIMIT。
    """
    fetch_node = stmt.args.get("fetch")
    if fetch_node is not None:
        stmt.set("fetch", None)

    limit_node = stmt.args.get("limit")
    if isinstance(limit_node, exp.Limit):
        existing = _extract_positive_int_limit(limit_node)
        if existing is not None and 1 <= existing <= max_rows:
            return existing
        limit_node.set("expression", exp.Literal.number(max_rows))
        return max_rows

    stmt.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
    return max_rows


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
    3. 表白名单校验（排除 CTE 别名，禁止跨 schema 访问非 public 系统表）；
    4. 禁止 SELECT INTO、FOR UPDATE/FOR SHARE 与危险系统函数黑名单；
    5. 最外层自动追加或钳位 LIMIT <= max_rows。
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

    # 收集当前语句内声明的所有 CTE 别名，用于表白名单排除
    cte_names: set[str] = set()
    for cte in stmt.find_all(exp.CTE):
        alias = (cte.alias_or_name or "").strip().lower()
        if alias:
            cte_names.add(alias)

    referenced_tables: list[str] = []

    # 全 AST 遍历（涵盖所有 CTE、子查询、集合分支、投影与过滤表达式）
    for node in stmt.walk():
        if isinstance(node, _FORBIDDEN_NODE_TYPES):
            return SQLGuardResult(
                allowed=False,
                reason=f"安全拦截：检测到禁止的 SQL 语法节点 {type(node).__name__}",
                error_code="FORBIDDEN_SQL_NODE",
            )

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

        # 检查 schema.func() 形式的系统函数调用（如 pg_catalog.pg_read_file）
        if isinstance(node, exp.Dot):
            left_name = (node.this.name if hasattr(node.this, "name") else "").strip().lower()
            if left_name in _FORBIDDEN_SCHEMA_PREFIXES:
                return SQLGuardResult(
                    allowed=False,
                    reason=f"安全拦截：禁止访问系统 Schema 对象 {left_name}",
                    error_code="FORBIDDEN_SCHEMA_ACCESS",
                )

        # 检查危险函数黑名单（包括 sqlglot 解析为 Anonymous 或内建 Func 的函数）
        if isinstance(node, (exp.Anonymous, exp.Func)):
            func_candidates = set()
            if isinstance(node, exp.Anonymous):
                func_candidates.add((node.name or "").strip().lower())
            else:
                func_candidates.add((node.sql_name() or "").strip().lower())
                func_candidates.add((node.name or "").strip().lower())
            hit = func_candidates.intersection(FORBIDDEN_SQL_FUNCTIONS)
            if hit:
                return SQLGuardResult(
                    allowed=False,
                    reason=f"安全拦截：禁止调用危险系统函数 {', '.join(sorted(hit))}",
                    error_code="FORBIDDEN_SQL_FUNCTION",
                )

        # 校验所有 Table 引用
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
            if not tbl_name:
                return SQLGuardResult(
                    allowed=False,
                    reason="安全拦截：检测到无效的空表名引用",
                    error_code="INVALID_TABLE_REFERENCE",
                )
            # 属于本查询内声明的 CTE 别名（且未显式指定 schema）时放行
            if not schema and tbl_name in cte_names:
                continue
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

    applied_limit = _enforce_outer_limit(stmt, max_rows)
    rewritten_sql = stmt.sql(dialect="postgres")
    return SQLGuardResult(
        allowed=True,
        rewritten_sql=rewritten_sql,
        referenced_tables=referenced_tables,
        limit_applied=applied_limit,
    )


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
    带双重纵深防御的只读 Text-to-SQL 工具：
    - 防线 1：sqlglot AST 静态只读护栏 + 白名单 + LIMIT 钳位；
    - 防线 2：PostgreSQL 事务内 SET LOCAL TRANSACTION READ ONLY + SET LOCAL statement_timeout。
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        max_rows: int = 50,
        statement_timeout_ms: int = 3000,
    ) -> None:
        self._session_factory = session_factory
        self._max_rows = max_rows
        self._statement_timeout_ms = statement_timeout_ms

    @property
    def max_rows(self) -> int:
        return self._max_rows

    @property
    def statement_timeout_ms(self) -> int:
        return self._statement_timeout_ms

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
                # 第二道防线：数据库内核层只读事务 + 语句超时隔离
                await session.execute(text("SET LOCAL TRANSACTION READ ONLY"))
                await session.execute(
                    text(f"SET LOCAL statement_timeout = '{int(self._statement_timeout_ms)}ms'")
                )
                result = await session.execute(text(rewritten))
                columns = list(result.keys())
                raw_rows = result.fetchmany(self._max_rows)

            serialized_rows = [
                {col: _serialize_db_value(val) for col, val in zip(columns, row, strict=False)}
                for row in raw_rows
            ]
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
