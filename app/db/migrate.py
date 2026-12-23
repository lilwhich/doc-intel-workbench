from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg

from app.config import Settings, get_settings

EXPECTED_TABLES: tuple[str, ...] = (
    "documents",
    "document_chunks",
    "contract_ledger",
    "financial_metrics_ledger",
    "cleaning_lineage_logs",
    "review_queue",
    "audit_logs",
    "query_traces",
)


def _to_asyncpg_dsn(database_url: str) -> str:
    if database_url.startswith("postgresql+asyncpg://"):
        return "postgresql://" + database_url.removeprefix("postgresql+asyncpg://")
    return database_url


def list_migration_files(migrations_dir: Path) -> list[Path]:
    return sorted(p for p in migrations_dir.glob("*.sql") if p.is_file())


async def apply_migrations(
    database_url: str | None = None,
    migrations_dir: Path | None = None,
) -> list[str]:
    """按编号顺序执行 SQL 迁移脚本（要求脚本自身幂等）。"""
    settings = get_settings()
    dsn = _to_asyncpg_dsn(database_url or settings.effective_database_url)
    target_dir = migrations_dir or settings.migrations_dir
    files = list_migration_files(target_dir)

    conn = await asyncpg.connect(dsn)
    applied: list[str] = []
    try:
        for sql_file in files:
            sql_text = sql_file.read_text(encoding="utf-8")
            async with conn.transaction():
                await conn.execute(sql_text)
            applied.append(sql_file.name)
    finally:
        await conn.close()
    return applied


async def check_schema(database_url: str | None = None) -> dict[str, object]:
    """校验 8 张核心表是否已全部存在于 public schema。"""
    settings = get_settings()
    dsn = _to_asyncpg_dsn(database_url or settings.effective_database_url)
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        )
        existing = {row["table_name"] for row in rows}
    finally:
        await conn.close()

    missing = [t for t in EXPECTED_TABLES if t not in existing]
    return {
        "ok": len(missing) == 0,
        "expected": list(EXPECTED_TABLES),
        "existing": sorted(existing),
        "missing": missing,
    }


async def _main(settings: Settings | None = None) -> None:
    cfg = settings or get_settings()
    applied = await apply_migrations(cfg.effective_database_url, cfg.migrations_dir)
    status = await check_schema(cfg.effective_database_url)
    print(f"Applied migrations: {applied}")
    print(f"Schema check: {status}")
    if not status["ok"]:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(_main())
