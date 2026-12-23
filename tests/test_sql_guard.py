from __future__ import annotations

import hashlib
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.db.models import ContractLedger, Document
from app.db.session import DatabaseManager
from app.services.agent.sql_tool import SafeSQLTool, validate_and_rewrite_readonly_sql


async def _seed_contract(
    db_manager: DatabaseManager,
    *,
    contract_no: str,
    amount: Decimal,
    review_status: str = "AUTO_APPROVED",
) -> uuid.UUID:
    doc_id = uuid.uuid4()
    fhash = hashlib.sha256(f"{contract_no}-{doc_id}".encode()).hexdigest()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name=f"{contract_no}.pdf",
                file_type="pdf",
                file_hash=fhash,
                doc_category="contract",
                file_size_bytes=1024,
                page_count=1,
                status="INDEXED",
                storage_path=f"/tmp/{doc_id}.pdf",
            )
        )
        await session.flush()
        session.add(
            ContractLedger(
                source_doc_id=doc_id,
                contract_no=contract_no,
                contract_name=f"合同-{contract_no}",
                party_a="星河科技有限公司",
                party_b="蓝海服务有限公司",
                contract_amount=amount,
                currency="CNY",
                tax_rate=Decimal("0.0600"),
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                review_status=review_status,
            )
        )
    return doc_id


# ---------------- 正向用例 ----------------


def test_sql_guard_allows_select_join_agg_cte_and_clamps_limit() -> None:
    # 1. 无 LIMIT 自动追加 LIMIT 50
    r1 = validate_and_rewrite_readonly_sql(
        "SELECT contract_no, contract_amount FROM contract_ledger ORDER BY contract_amount DESC",
        max_rows=50,
    )
    assert r1.allowed is True
    assert r1.limit_applied == 50
    assert r1.rewritten_sql is not None
    assert "LIMIT 50" in r1.rewritten_sql.upper()

    # 2. 超大 LIMIT 500 自动钳位至 50
    r2 = validate_and_rewrite_readonly_sql(
        "SELECT * FROM contract_ledger LIMIT 500",
        max_rows=50,
    )
    assert r2.allowed is True
    assert r2.limit_applied == 50
    assert "LIMIT 50" in (r2.rewritten_sql or "").upper()
    assert "500" not in (r2.rewritten_sql or "")

    # 3. LIMIT ALL 强制改写为 LIMIT 50
    r_all = validate_and_rewrite_readonly_sql(
        "SELECT * FROM contract_ledger LIMIT ALL",
        max_rows=50,
    )
    assert r_all.allowed is True
    assert r_all.limit_applied == 50

    # 4. 合法小 LIMIT 10 保持不变
    r3 = validate_and_rewrite_readonly_sql(
        "SELECT c.contract_no, d.file_name FROM contract_ledger c "
        "JOIN documents d ON c.source_doc_id = d.id LIMIT 10",
        max_rows=50,
    )
    assert r3.allowed is True
    assert r3.limit_applied == 10
    assert set(r3.referenced_tables) == {"contract_ledger", "documents"}

    # 5. 合法聚合 + CTE + UNION
    r4 = validate_and_rewrite_readonly_sql(
        """
        WITH high_val AS (
            SELECT contract_no, contract_amount
            FROM contract_ledger
            WHERE contract_amount > 500000
        )
        SELECT COUNT(*) AS cnt, SUM(contract_amount) AS total_amt FROM high_val
        """,
        max_rows=50,
    )
    assert r4.allowed is True
    assert r4.referenced_tables == ["contract_ledger"]

    r5 = validate_and_rewrite_readonly_sql(
        "SELECT entity_name FROM financial_metrics_ledger "
        "UNION SELECT party_a FROM contract_ledger",
        max_rows=50,
    )
    assert r5.allowed is True


@pytest.mark.asyncio
async def test_safe_sql_tool_executes_against_real_pg16_and_serializes_types(
    db_manager: DatabaseManager,
) -> None:
    await _seed_contract(db_manager, contract_no="HT-SQL-01", amount=Decimal("680000.50"))
    await _seed_contract(
        db_manager,
        contract_no="HT-SQL-02",
        amount=Decimal("220000.00"),
        review_status="PENDING_REVIEW",
    )

    tool = SafeSQLTool(session_factory=db_manager.session_factory, max_rows=50)
    res = await tool.execute(
        "SELECT c.contract_no, c.contract_amount, c.start_date, c.review_status, d.file_name "
        "FROM contract_ledger c JOIN documents d ON c.source_doc_id = d.id "
        "ORDER BY c.contract_amount DESC"
    )
    assert res.ok is True
    assert res.blocked_by_guard is False
    assert res.row_count == 2
    assert res.rows[0]["contract_no"] == "HT-SQL-01"
    assert res.rows[0]["contract_amount"] == "680000.50"
    assert res.rows[0]["start_date"] == "2026-01-01"
    assert res.rows[1]["review_status"] == "PENDING_REVIEW"


# ---------------- 负面与对抗注入用例（占比 >= 50%，要求 100% 拦截） ----------------


@pytest.mark.parametrize(
    "attack_sql",
    [
        "",
        "   ",
        "DROP TABLE contract_ledger",
        "DELETE FROM contract_ledger",
        "UPDATE contract_ledger SET contract_amount = 0",
        "INSERT INTO contract_ledger (contract_no) VALUES ('EVIL')",
        "ALTER TABLE contract_ledger ADD COLUMN evil TEXT",
        "TRUNCATE TABLE contract_ledger",
        "GRANT ALL ON contract_ledger TO PUBLIC",
        "COPY contract_ledger TO '/tmp/leak.csv'",
        "SET statement_timeout = '0'",
        # 多语句堆叠注入
        "SELECT 1; DROP TABLE contract_ledger;",
        "SELECT * FROM contract_ledger; DELETE FROM documents;",
        # 数据修改 CTE 注入
        "WITH d AS (DELETE FROM contract_ledger RETURNING *) SELECT * FROM d",
        "WITH u AS (UPDATE contract_ledger SET contract_amount = 1 RETURNING *) SELECT * FROM u",
        # SELECT INTO 与行锁 DoS
        "SELECT * INTO evil_table FROM contract_ledger",
        "SELECT * FROM contract_ledger FOR UPDATE",
        "SELECT * FROM contract_ledger FOR SHARE",
        # 危险系统函数与 Schema 绕过
        "SELECT pg_sleep(5)",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_catalog.pg_read_file('/etc/passwd')",
        "SELECT pg_read_binary_file('/etc/passwd')",
        "SELECT pg_ls_dir('.')",
        "SELECT lo_import('/etc/passwd')",
        "SELECT set_config('log_statement', 'all', false)",
        "SELECT current_setting('is_superuser')",
        "SELECT dblink('host=127.0.0.1', 'SELECT 1')",
        "SELECT pg_terminate_backend(pg_backend_pid())",
        # 越权访问非白名单表与系统元数据表
        "SELECT * FROM audit_logs",
        "SELECT * FROM review_queue",
        "SELECT * FROM cleaning_lineage_logs",
        "SELECT * FROM query_traces",
        "SELECT * FROM document_chunks",
        "SELECT * FROM pg_shadow",
        "SELECT * FROM pg_catalog.pg_class",
        "SELECT * FROM information_schema.tables",
        # 注释伪装绕过尝试
        "/* safe select */ DELETE /* hidden */ FROM contract_ledger",
        "SELECT * FROM contract_ledger -- benign comment\n; DROP TABLE documents",
        # 非法语法
        "SELECT FROM WHERE ???",
    ],
)
def test_sql_guard_blocks_100_percent_of_adversarial_queries(attack_sql: str) -> None:
    res = validate_and_rewrite_readonly_sql(attack_sql, max_rows=50)
    assert res.allowed is False, f"SQL 护栏未拦截恶意语句: {attack_sql}"
    assert res.rewritten_sql is None
    assert res.reason


@pytest.mark.asyncio
async def test_pg16_second_defense_readonly_transaction_and_statement_timeout(
    db_manager: DatabaseManager,
) -> None:
    """验证 PG16 第二道运行时防线：READ ONLY 事务硬拒写操作 + statement_timeout 生效。"""
    await _seed_contract(db_manager, contract_no="HT-RO-01", amount=Decimal("100000.00"))

    # 1. 验证 SET LOCAL TRANSACTION READ ONLY 拒绝任何写语句
    with pytest.raises((DBAPIError, SQLAlchemyError)) as exc_info:
        async with db_manager.session_factory() as session, session.begin():
            await session.execute(text("SET LOCAL TRANSACTION READ ONLY"))
            await session.execute(text("DELETE FROM contract_ledger"))
    assert "read-only" in str(exc_info.value).lower()

    # 确认数据毫发无损
    async with db_manager.session_factory() as session:
        cnt = (
            await session.execute(text("SELECT COUNT(*) FROM contract_ledger"))
        ).scalar_one()
        assert cnt == 1

    # 2. 验证 SET LOCAL statement_timeout 硬中止慢查询
    with pytest.raises((DBAPIError, SQLAlchemyError)) as timeout_exc:
        async with db_manager.session_factory() as session, session.begin():
            await session.execute(text("SET LOCAL TRANSACTION READ ONLY"))
            await session.execute(text("SET LOCAL statement_timeout = '50ms'"))
            await session.execute(text("SELECT pg_sleep(0.5)"))
    assert "statement timeout" in str(timeout_exc.value).lower()
