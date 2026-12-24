from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import asyncpg
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db.migrate import EXPECTED_TABLES, apply_migrations, check_schema
from app.db.models import (
    AuditLog,
    CleaningLineageLog,
    ContractLedger,
    Document,
    DocumentChunk,
    FinancialMetricsLedger,
    QueryTrace,
    ReviewQueueItem,
)
from app.db.session import DatabaseManager


def _valid_hash(seed: str) -> str:
    return (seed * 64)[:64]


@pytest.mark.asyncio
async def test_migration_is_idempotent_and_creates_all_8_tables(pg_test_db_url: str) -> None:
    settings = get_settings()
    # 重复执行迁移必须幂等成功（001 + 002 + 003）
    applied = await apply_migrations(pg_test_db_url, settings.migrations_dir)
    assert "001_init.sql" in applied
    assert "002_add_extracted_status.sql" in applied
    assert "003_add_indexing_status.sql" in applied

    status = await check_schema(pg_test_db_url)
    assert status["ok"] is True
    assert status["missing"] == []
    assert set(EXPECTED_TABLES).issubset(set(status["existing"]))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_accept_extracted_document_status(db_manager: DatabaseManager) -> None:
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                file_name="extracted.pdf",
                file_type="pdf",
                file_hash=_valid_hash("9"),
                doc_category="contract",
                file_size_bytes=256,
                status="EXTRACTED",
                storage_path="/tmp/extracted.pdf",
            )
        )
    async with db_manager.session_factory() as session:
        doc = (
            await session.execute(select(Document).where(Document.file_hash == _valid_hash("9")))
        ).scalar_one()
        assert doc.status == "EXTRACTED"


@pytest.mark.asyncio
async def test_valid_insert_and_cascade_delete(db_manager: DatabaseManager) -> None:
    doc_id = uuid.uuid4()
    record_id = uuid.uuid4()
    review_id = uuid.uuid4()

    async with db_manager.session_factory() as session, session.begin():
        doc = Document(
            id=doc_id,
            file_name="contract.pdf",
            file_type="pdf",
            file_hash=_valid_hash("a"),
            doc_category="contract",
            file_size_bytes=1024,
            page_count=2,
            is_scanned=False,
            status="PARSED",
            storage_path=f"/tmp/{doc_id}.pdf",
        )
        session.add(doc)
        await session.flush()

        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=0,
                section_title="第一章",
                chunk_type="text",
                context_prefix="[文件: contract.pdf | 章节: 第一章 | 页码: P1]",
                content="测试正文内容",
                page_num=1,
                bbox=[{"page": 1, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.4}],
            )
        )
        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=1,
                section_title="第二章",
                chunk_type="table",
                context_prefix="[文件: contract.pdf | 章节: 第二章 | 页码: P1]",
                content="| A | B |\n| --- | --- |\n| 1 | 2 |",
                page_num=1,
                bbox=[],
            )
        )
        session.add(
            ContractLedger(
                id=record_id,
                source_doc_id=doc_id,
                contract_no="HT-001",
                contract_amount=Decimal("123456.78"),
                tax_rate=Decimal("0.0600"),
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
            )
        )
        session.add(
            FinancialMetricsLedger(
                source_doc_id=doc_id,
                entity_name="示例科技",
                fiscal_period="2026Q1",
                metric_name="营业收入",
                metric_value=Decimal("987654.3210"),
                metric_unit="CNY",
            )
        )
        session.add(
            CleaningLineageLog(
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=record_id,
                field_name="contract_amount",
                raw_value="123,456.78元",
                cleaned_value="123456.78",
                applied_rules=["strip_currency", "parse_decimal"],
                status="SUCCESS",
            )
        )
        session.add(
            ReviewQueueItem(
                id=review_id,
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=record_id,
                field_name="contract_amount",
                extracted_value="123456.78",
                evidence_bbox=[{"page": 1, "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.2}],
                trigger_tier="TIER2_GROUNDING",
                trigger_reason="低模糊匹配分",
                fuzzy_score=Decimal("0.720"),
            )
        )
        await session.flush()
        session.add(
            AuditLog(
                review_id=review_id,
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=record_id,
                field_name="contract_amount",
                before_value="123456.78",
                after_value="123456.80",
                operator="reviewer_a",
            )
        )
        session.add(
            QueryTrace(
                question="合同金额是多少？",
                route_type="sql_and_rag",
                latency_ms=250,
            )
        )

    # 删除文档主表应级联删除全部关联子表记录
    async with db_manager.session_factory() as session, session.begin():
        await session.execute(text("DELETE FROM documents WHERE id = :id"), {"id": doc_id})

    async with db_manager.session_factory() as session:
        assert (await session.execute(select(DocumentChunk))).scalars().all() == []
        assert (await session.execute(select(ContractLedger))).scalars().all() == []
        assert (await session.execute(select(FinancialMetricsLedger))).scalars().all() == []
        assert (await session.execute(select(CleaningLineageLog))).scalars().all() == []
        assert (await session.execute(select(ReviewQueueItem))).scalars().all() == []
        assert (await session.execute(select(AuditLog))).scalars().all() == []


@pytest.mark.asyncio
async def test_reject_invalid_document_status(db_manager: DatabaseManager) -> None:
    async with db_manager.session_factory() as session:
        session.add(
            Document(
                file_name="bad_status.pdf",
                file_type="pdf",
                file_hash=_valid_hash("b"),
                doc_category="other",
                file_size_bytes=100,
                status="INVALID_STATUS",
                storage_path="/tmp/x.pdf",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_size", [0, -100])
async def test_reject_non_positive_file_size(
    db_manager: DatabaseManager, bad_size: int
) -> None:
    async with db_manager.session_factory() as session:
        session.add(
            Document(
                file_name="bad_size.pdf",
                file_type="pdf",
                file_hash=_valid_hash("c"),
                doc_category="other",
                file_size_bytes=bad_size,
                status="PENDING",
                storage_path="/tmp/x.pdf",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio
async def test_reject_duplicate_file_hash(db_manager: DatabaseManager) -> None:
    dup_hash = _valid_hash("d")
    async with db_manager.session_factory() as session:
        session.add(
            Document(
                file_name="one.pdf",
                file_type="pdf",
                file_hash=dup_hash,
                doc_category="contract",
                file_size_bytes=512,
                status="PENDING",
                storage_path="/tmp/1.pdf",
            )
        )
        await session.commit()

    async with db_manager.session_factory() as session:
        session.add(
            Document(
                file_name="two.pdf",
                file_type="pdf",
                file_hash=dup_hash,
                doc_category="contract",
                file_size_bytes=512,
                status="PENDING",
                storage_path="/tmp/2.pdf",
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_bbox",
    [
        {"page": 1, "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.5},  # 非数组
        [{"page": 1, "x0": -0.1, "y0": 0.1, "x1": 0.5, "y1": 0.5}],  # 越界 < 0
        [{"page": 1, "x0": 0.1, "y0": 0.1, "x1": 1.2, "y1": 0.5}],  # 越界 > 1
        [{"page": 1, "x0": 0.5, "y0": 0.1, "x1": 0.5, "y1": 0.5}],  # 零宽 x0 == x1
        [{"page": 1, "x0": 0.1, "y0": 0.8, "x1": 0.5, "y1": 0.2}],  # 反向 y0 > y1
        [{"page": 0, "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.5}],  # page < 1
        [{"page": 1, "x0": 0.1, "y0": 0.1}],  # 缺少键
    ],
)
async def test_reject_invalid_chunk_bbox_constraints(
    db_manager: DatabaseManager, bad_bbox
) -> None:
    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session:
        session.add(
            Document(
                id=doc_id,
                file_name="bbox_check.pdf",
                file_type="pdf",
                file_hash=_valid_hash("e"),
                doc_category="other",
                file_size_bytes=200,
                status="PARSING",
                storage_path="/tmp/bbox.pdf",
            )
        )
        await session.commit()

    async with db_manager.session_factory() as session:
        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=0,
                chunk_type="text",
                content="非法坐标块",
                page_num=1,
                bbox=bad_bbox,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio
async def test_reject_invalid_contract_dates_and_tax_rate(pg_test_db_url: str) -> None:
    dsn = pg_test_db_url.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)
    try:
        doc_id = await conn.fetchval(
            """
            INSERT INTO documents (file_name, file_type, file_hash, file_size_bytes, storage_path)
            VALUES ('c.pdf', 'pdf', $1, 100, '/tmp/c.pdf')
            RETURNING id
            """,
            _valid_hash("f"),
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                """
                INSERT INTO contract_ledger (source_doc_id, start_date, end_date)
                VALUES ($1, '2026-10-01', '2026-01-01')
                """,
                doc_id,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                """
                INSERT INTO contract_ledger (source_doc_id, tax_rate)
                VALUES ($1, 1.5000)
                """,
                doc_id,
            )
    finally:
        await conn.close()
