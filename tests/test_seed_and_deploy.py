from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from app.config import PROJECT_ROOT, Settings
from app.db.models import Document
from app.db.session import DatabaseManager
from app.main import create_app
from app.services.cleaning.engine import (
    DeclarativeCleaningEngine,
    RawFieldInput,
    load_mapping_ruleset,
)
from app.services.cleaning.gatekeeper import ThreeTierGatekeeper
from app.services.ingestion.chunker import chunk_document
from app.services.ingestion.ocr_router import StubOCRProvider
from app.services.ingestion.pdf_parser import parse_pdf
from scripts.seed_demo_corpus import generate_demo_corpus_files, seed_demo_corpus

# ---------------- 1. 合成演示语料确定性、M1 解析与幂等入库测试 ----------------


@pytest.mark.asyncio
async def test_demo_corpus_generation_is_byte_deterministic_and_m1_parsable(
    tmp_path: Path,
) -> None:
    dir_a = tmp_path / "corpus_a"
    dir_b = tmp_path / "corpus_b"
    files_a = generate_demo_corpus_files(dir_a)
    files_b = generate_demo_corpus_files(dir_b)

    assert set(files_a.keys()) == {
        "policy",
        "contract_1",
        "contract_2",
        "contract_3",
        "report_fallback",
    }

    for key, path_a in files_a.items():
        path_b = files_b[key]
        bytes_a = path_a.read_bytes()
        bytes_b = path_b.read_bytes()
        assert bytes_a == bytes_b, f"{key} 两次生成字节不一致"
        assert hashlib.sha256(bytes_a).hexdigest() == hashlib.sha256(bytes_b).hexdigest()
        assert len(bytes_a) < 50 * 1024, f"{key} 合成 PDF 体积过大"

        parsed = await parse_pdf(path_a)
        assert parsed.page_count >= 1
        assert parsed.is_scanned is False
        chunks = chunk_document(parsed, path_a.name)
        assert len(chunks) >= 3
        assert any(c.chunk_type == "table" for c in chunks)


def test_dirty_contract_3_triggers_tier1_cross_field_review_rule() -> None:
    """验证合同 3（小写 880,000.00 vs 大写 捌拾陆万元整）经真实清洗+门控必然触发 TIER1_RULE。"""
    settings = Settings(_env_file=None)
    ruleset = load_mapping_ruleset(settings.mappings_dir / settings.contract_rules_file)
    engine = DeclarativeCleaningEngine(ruleset)
    gatekeeper = ThreeTierGatekeeper(engine)

    cleaned = engine.clean_record(
        [
            RawFieldInput(raw_key="合同编号", raw_value="HT-2026-0309"),
            RawFieldInput(raw_key="合同名称", raw_value="年度品牌营销全案代理合同"),
            RawFieldInput(raw_key="甲方", raw_value="南方智算科技有限公司"),
            RawFieldInput(raw_key="乙方", raw_value="星辰全域传媒有限公司"),
            RawFieldInput(raw_key="合同金额", raw_value="人民币 880,000.00 元"),
            RawFieldInput(raw_key="大写金额", raw_value="人民币捌拾陆万元整"),
            RawFieldInput(raw_key="生效日期", raw_value="2026年03月01日"),
            RawFieldInput(raw_key="到期日期", raw_value="2026年12月31日"),
        ]
    )
    gate_res = gatekeeper.evaluate_record(
        cleaning_result=cleaned,
        anchored_fields=[],
        all_chunks=[],
    )
    assert gate_res.needs_review is True
    amt_eval = gate_res.field_evaluations["contract_amount"]
    assert amt_eval.needs_review is True
    assert amt_eval.review_candidate is not None
    assert "TIER1_RULE" in amt_eval.review_candidate.triggered_tiers


@pytest.mark.asyncio
async def test_seed_demo_corpus_is_idempotent_in_pg16(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    cfg = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    corpus_dir = tmp_path / "demo_corpus"

    first = await seed_demo_corpus(
        settings=cfg,
        db_manager=db_manager,
        corpus_dir=corpus_dir,
        prefer_local_annual_report=False,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
        run_migrations=False,
    )
    assert len(first) == 5
    assert all(row["deduplicated"] is False for row in first)
    assert all(row["status"] == "PARSED" for row in first)

    second = await seed_demo_corpus(
        settings=cfg,
        db_manager=db_manager,
        corpus_dir=corpus_dir,
        prefer_local_annual_report=False,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
        run_migrations=False,
    )
    assert len(second) == 5
    assert all(row["deduplicated"] is True for row in second)

    async with db_manager.session_factory() as session:
        total_docs = int((await session.execute(select(func.count(Document.id)))).scalar_one())
    assert total_docs == 5


# ---------------- 2. /health 探活加固与无密钥泄漏测试（正向 + 负面 503） ----------------


@pytest.mark.asyncio
async def test_health_endpoint_ok_and_exposes_no_secrets(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    cfg = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        gemini_api_key="SUPER_SECRET_DO_NOT_LEAK",
    )
    app = create_app(
        settings=cfg,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["db_ok"] is True
    assert isinstance(body["indexed_docs"], int)
    assert isinstance(body["bm25_chunks"], int)
    raw_text = resp.text.lower()
    for forbidden in ("super_secret", "api_key", "password", "database_url", "postgres://"):
        assert forbidden not in raw_text


@pytest.mark.asyncio
async def test_health_endpoint_returns_503_when_db_unavailable(tmp_path: Path) -> None:
    bad_cfg = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://postgres:wrong@127.0.0.1:1/nonexistent_db",
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    bad_mgr = DatabaseManager(bad_cfg)
    app = create_app(
        settings=bad_cfg,
        db_manager=bad_mgr,
        ocr_provider=StubOCRProvider(),
        enable_extraction=False,
        enable_indexing=False,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["db_ok"] is False
    finally:
        await bad_mgr.dispose()


# ---------------- 3. 2C2G 部署资产静态合规校验 ----------------


def test_dockerfile_meets_2c2g_and_security_requirements() -> None:
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "python:3.12-slim" in dockerfile
    assert "AS builder" in dockerfile and "AS runtime" in dockerfile
    assert "USER appuser" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "--workers 1" in dockerfile
    for forbidden in ("sentence-transformers", "torch", "langchain", "llamaindex"):
        assert forbidden not in dockerfile.lower()


def test_docker_compose_enforces_2c2g_memory_limits_and_single_worker() -> None:
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "postgres:16-alpine" in compose
    assert "shared_buffers=128MB" in compose
    assert "work_mem=4MB" in compose
    assert "effective_cache_size=384MB" in compose
    assert "max_connections=50" in compose
    assert "mem_limit: 512m" in compose
    assert "mem_limit: 900m" in compose
    assert "mem_limit: 128m" in compose
    assert "python -m app.db.migrate" in compose
    assert "--workers 1" in compose
    assert "./deploy/nginx.conf" in compose
    for env_key in (
        "DEMO_MODE",
        "DEMO_CHAT_RPM_PER_IP",
        "DEMO_CHAT_DAILY_PER_IP",
        "DEMO_UPLOAD_DAILY_PER_IP",
        "DEMO_PAGE_IMAGE_RPM_PER_IP",
        "TRUST_PROXY_HEADERS",
        "ANONYMIZED_TELEMETRY",
        "HTTPS_PROXY",
        "NO_PROXY",
    ):
        assert env_key in compose, f"docker-compose.yml 缺少透传环境变量 {env_key}"


def test_nginx_conf_disables_sse_buffering_and_sets_upload_limit() -> None:
    nginx = (PROJECT_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    assert "client_max_body_size 35m;" in nginx
    assert "/api/v1/chat/stream" in nginx
    assert "proxy_buffering off;" in nginx
    assert "proxy_cache off;" in nginx
    assert "chunked_transfer_encoding on;" in nginx
    assert "proxy_http_version 1.1;" in nginx
    assert "proxy_set_header Connection '';" in nginx
    assert "proxy_set_header X-Real-IP $remote_addr;" in nginx
    assert "proxy_read_timeout 120s;" in nginx


def test_deploy_vps_script_enforces_safe_env_parse_and_seed_before_app_order() -> None:
    script = (PROJECT_ROOT / "deploy" / "deploy-vps.sh").read_text(encoding="utf-8")
    assert script.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in script
    # 严禁危险的 source .env，必须走纯键值读取函数
    assert "\nsource .env" not in script
    assert "read_env_value()" in script
    assert "DEMO_MODE" in script
    assert "/health" in script
    assert "bm25_chunks" in script

    # 验证冷启动顺序：先拉起 postgres -> run --rm 迁移与灌库 -> 再拉起在线 app nginx
    idx_pg = script.index("docker compose up -d postgres")
    idx_mig = script.index("docker compose run --rm app python -m app.db.migrate")
    idx_seed = script.index(
        "docker compose run --rm app python -m scripts.seed_demo_corpus --offline-fallback-only"
    )
    idx_app = script.index("docker compose up -d app nginx")
    assert idx_pg < idx_mig < idx_seed < idx_app
    assert "docker compose exec" not in script
