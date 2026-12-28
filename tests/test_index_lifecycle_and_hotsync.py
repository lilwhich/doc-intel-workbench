from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pymupdf as fitz
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import (
    AuditLog,
    ContractLedger,
    Document,
    DocumentChunk,
    FinancialMetricsLedger,
)
from app.db.session import DatabaseManager
from app.main import create_app
from app.services.extraction.llm_client import GeminiLLMClient
from app.services.ingestion.ocr_router import StubOCRProvider
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub
from tests.test_refusal_and_sse import StubChatClient


def _gemini_json_response(payload_dict: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {"content": {"parts": [{"text": json.dumps(payload_dict, ensure_ascii=False)}]}}
            ],
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 80,
                "totalTokenCount": 200,
            },
        },
    )


def _make_pdf(output_path: Path, lines: list[str]) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 70
    for line in lines:
        page.insert_text((50, y), line, fontsize=11, fontname="helv")
        y += 22
    doc.save(str(output_path))
    doc.close()
    return output_path.read_bytes()


def _dirty_contract_llm_payload() -> dict[str, Any]:
    return {
        "fields": [
            {
                "raw_key": "contract_no",
                "raw_value": "HT-2026-HOT1",
                "evidence_quote": "Contract Number: HT-2026-HOT1",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "contract_name",
                "raw_value": "HotSync Enterprise Contract",
                "evidence_quote": "Contract Name: HotSync Enterprise Contract",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "party_a",
                "raw_value": "StarRiver Ltd",
                "evidence_quote": "Party A: StarRiver Ltd",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "party_b",
                "raw_value": "BlueSea Ltd",
                "evidence_quote": "Party B: BlueSea Ltd",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "contract_amount",
                "raw_value": "BAD_AMOUNT",
                "evidence_quote": "Total Amount: BAD_AMOUNT",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "start_date",
                "raw_value": "2026-01-01",
                "evidence_quote": "Start Date: 2026-01-01",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "end_date",
                "raw_value": "2026-12-31",
                "evidence_quote": "End Date: 2026-12-31",
                "source_chunk_index": 0,
            },
        ]
    }


def _dirty_contract_lines() -> list[str]:
    return [
        "Contract Number: HT-2026-HOT1",
        "Contract Name: HotSync Enterprise Contract",
        "Party A: StarRiver Ltd",
        "Party B: BlueSea Ltd",
        "Total Amount: BAD_AMOUNT",
        "Start Date: 2026-01-01",
        "End Date: 2026-12-31",
    ]


# ---------------- 正向与闭环用例 ----------------


@pytest.mark.asyncio
async def test_review_resolve_triggers_hotsync_makes_new_amount_searchable_and_flips_vector_synced(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        gemini_api_key="test-key",
        llm_retry_base_delay_seconds=0.0,
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub(fixed_score=0.90)
    llm = GeminiLLMClient.from_settings(
        settings,
        transport=httpx.MockTransport(
            lambda _r: _gemini_json_response(_dirty_contract_llm_payload())
        ),
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm,
        embedding_provider=emb,
        rerank_provider=rr,
        chat_client=StubChatClient(),
        enable_extraction=True,
        enable_indexing=True,
    )
    pdf_bytes = _make_pdf(tmp_path / "hotsync_contract.pdf", _dirty_contract_lines())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("hotsync_contract.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])

        # NEEDS_REVIEW 文档已自动建立纯正文索引（不生成未复核台账摘要），且维持 NEEDS_REVIEW 状态
        d_before = await client.get(f"/api/v1/documents/{doc_id}")
        assert d_before.json()["status"] == "NEEDS_REVIEW"
        idx_before = await client.post(f"/api/v1/documents/{doc_id}/index")
        assert idx_before.status_code == 200
        assert idx_before.json()["status"] == "NEEDS_REVIEW"
        assert idx_before.json()["has_structured_summary"] is False

        # 人工复核将金额修正为 2,880,000.00 -> 自动触发热同步
        reviews_resp = await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})
        reviews = reviews_resp.json()["items"]
        assert len(reviews) == 1
        res = await client.post(
            f"/api/v1/reviews/{reviews[0]['id']}/resolve",
            json={
                "resolved_value": "2,880,000.00",
                "reviewer_note": "人工核对原件确认为 288 万元",
                "operator": "auditor_wang",
            },
        )
        assert res.status_code == 200

        # 文档应由热同步钩子推进至 INDEXED，且无需重启即可通过 BM25+Chroma 搜到最新金额
        d_after = await client.get(f"/api/v1/documents/{doc_id}")
        assert d_after.json()["status"] == "INDEXED"

        audits = (await client.get(f"/api/v1/documents/{doc_id}/audits")).json()["items"]
        assert len(audits) == 1
        assert audits[0]["vector_synced"] is True

    # 验证 Chroma 数量 == BM25 数量，且新金额已出现在 structured_summary 检索结果中
    chroma_cnt = await app.state.index_manager.chroma_count()
    bm25_cnt = await app.state.index_manager.bm25_index.count()
    assert chroma_cnt == bm25_cnt
    assert chroma_cnt >= 2

    ret = await app.state.hybrid_retriever.retrieve("2880000.00 合同金额摘要")
    assert not ret.layer1_refused
    assert any(
        "2880000.00" in ev.content and ev.chunk_type == "structured_summary"
        for ev in ret.evidences
    )


@pytest.mark.asyncio
async def test_bad_report_row_resolve_upserts_ledger_and_hotsyncs(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """02 -> 03 衔接边界：坏报表行跳过落台账，人工 resolve 给出合法数值时安全 Upsert 并热同步。"""
    report_lines = [
        "Entity: BlackSesame Group",
        "Period: 2024-FY",
        "Metric: Revenue",
        "Value: BAD_NUM",
        "Unit: CNY",
    ]
    report_payload = {
        "metrics": [
            {
                "fields": [
                    {
                        "raw_key": "entity_name",
                        "raw_value": "BlackSesame Group",
                        "evidence_quote": "Entity: BlackSesame Group",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "fiscal_period",
                        "raw_value": "2024-FY",
                        "evidence_quote": "Period: 2024-FY",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_name",
                        "raw_value": "Revenue",
                        "evidence_quote": "Metric: Revenue",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_value",
                        "raw_value": "BAD_NUM",
                        "evidence_quote": "Value: BAD_NUM",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_unit",
                        "raw_value": "CNY",
                        "evidence_quote": "Unit: CNY",
                        "source_chunk_index": 0,
                    },
                ]
            }
        ]
    }
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        gemini_api_key="test-key",
        llm_retry_base_delay_seconds=0.0,
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub(fixed_score=0.90)
    llm = GeminiLLMClient.from_settings(
        settings,
        transport=httpx.MockTransport(lambda _r: _gemini_json_response(report_payload)),
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm,
        embedding_provider=emb,
        rerank_provider=rr,
        chat_client=StubChatClient(),
        enable_extraction=True,
        enable_indexing=True,
    )
    pdf_bytes = _make_pdf(tmp_path / "bad_report.pdf", report_lines)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("bad_report.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "financial_report"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])

        # 初始时坏指标行未落 financial_metrics_ledger
        async with db_manager.session_factory() as session:
            before_rows = (
                await session.execute(
                    select(FinancialMetricsLedger).where(
                        FinancialMetricsLedger.source_doc_id == doc_id
                    )
                )
            ).scalars().all()
            assert before_rows == []

        reviews_resp = await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})
        reviews = reviews_resp.json()["items"]
        assert len(reviews) == 1
        res = await client.post(
            f"/api/v1/reviews/{reviews[0]['id']}/resolve",
            json={
                "resolved_value": "2,464,511,024.69",
                "reviewer_note": "补录审定营业收入",
                "operator": "auditor_chen",
            },
        )
        assert res.status_code == 200
        assert res.json()["ledger_review_status"] == "MANUALLY_APPROVED"

        doc_after = await client.get(f"/api/v1/documents/{doc_id}")
        assert doc_after.json()["status"] == "INDEXED"

    # 验证安全 Upsert 写入 financial_metrics_ledger 且热同步后立即可搜、vector_synced=TRUE
    async with db_manager.session_factory() as session:
        rows = (
            await session.execute(
                select(FinancialMetricsLedger).where(
                    FinancialMetricsLedger.source_doc_id == doc_id
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].entity_name == "BlackSesame Group"
        assert rows[0].fiscal_period == "2024-FY"
        assert rows[0].metric_name == "Revenue"
        assert rows[0].metric_value == Decimal("2464511024.6900")
        assert rows[0].review_status == "MANUALLY_APPROVED"

        audits = (
            await session.execute(select(AuditLog).where(AuditLog.doc_id == doc_id))
        ).scalars().all()
        assert len(audits) == 1 and audits[0].vector_synced is True

    ret = await app.state.hybrid_retriever.retrieve("2464511024.6900 Revenue")
    assert any("2464511024.6900" in ev.content for ev in ret.evidences)


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_hotsync_embedding_failure_does_not_rollback_review_and_allows_compensation(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        gemini_api_key="test-key",
        llm_retry_base_delay_seconds=0.0,
    )
    emb = DeterministicEmbeddingStub(fail=True)
    llm = GeminiLLMClient.from_settings(
        settings,
        transport=httpx.MockTransport(
            lambda _r: _gemini_json_response(_dirty_contract_llm_payload())
        ),
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm,
        embedding_provider=emb,
        rerank_provider=KeywordRerankStub(fixed_score=0.90),
        chat_client=StubChatClient(),
        enable_extraction=True,
        enable_indexing=True,
    )
    pdf_bytes = _make_pdf(tmp_path / "fail_sync.pdf", _dirty_contract_lines())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("fail_sync.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])
        reviews_resp = await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})
        reviews = reviews_resp.json()["items"]

        # Embedding 故障下 resolve 必须仍提交台账，保持 vector_synced=FALSE 且停在 EXTRACTED
        res = await client.post(
            f"/api/v1/reviews/{reviews[0]['id']}/resolve",
            json={"resolved_value": "1,500,000.00", "operator": "auditor_zhao"},
        )
        assert res.status_code == 200
        assert res.json()["document_status"] == "EXTRACTED"

        async with db_manager.session_factory() as session:
            ledger = (
                await session.execute(
                    select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
                )
            ).scalar_one()
            assert ledger.contract_amount == Decimal("1500000.00")
            assert ledger.review_status == "MANUALLY_APPROVED"

            doc = (
                await session.execute(select(Document).where(Document.id == doc_id))
            ).scalar_one()
            assert doc.status == "EXTRACTED"

            audit = (
                await session.execute(select(AuditLog).where(AuditLog.doc_id == doc_id))
            ).scalar_one()
            assert audit.vector_synced is False

        # Embedding 恢复后，通过手动 /index 端点完成补偿同步 -> INDEXED 且 vector_synced=TRUE
        emb.fail = False
        comp = await client.post(f"/api/v1/documents/{doc_id}/index")
        assert comp.status_code == 200
        assert comp.json()["status"] == "INDEXED"
        assert comp.json()["vector_synced_audits"] == 1

        async with db_manager.session_factory() as session:
            audit_after = (
                await session.execute(select(AuditLog).where(AuditLog.doc_id == doc_id))
            ).scalar_one()
            assert audit_after.vector_synced is True


@pytest.mark.asyncio
async def test_delete_document_atomically_cleans_chroma_bm25_pg_and_file_with_zero_ghost_recall(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub(fixed_score=0.90)
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=emb,
        rerank_provider=rr,
        chat_client=StubChatClient(),
        enable_extraction=True,
        enable_indexing=True,
    )
    pdf_bytes = _make_pdf(
        tmp_path / "ghost_policy.pdf",
        ["Policy Title: Travel Expense Guideline", "First tier hotel limit is 650 CNY per night."],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("ghost_policy.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "policy"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])
        assert (await client.get(f"/api/v1/documents/{doc_id}")).json()["status"] == "INDEXED"
        stored_file = settings.resolved_upload_dir / f"{doc_id}.pdf"
        assert stored_file.exists()
        assert await app.state.index_manager.chroma_count() >= 1
        assert await app.state.index_manager.bm25_index.count() >= 1

        # 执行原子删除
        del_resp = await client.delete(f"/api/v1/documents/{doc_id}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True

        # 验证 4 处全部清零（Chroma / BM25 / PG / 本地文件）且零幽灵召回
        assert await app.state.index_manager.chroma_count() == 0
        assert await app.state.index_manager.bm25_index.count() == 0
        assert not stored_file.exists()
        async with db_manager.session_factory() as session:
            assert (
                await session.execute(select(DocumentChunk).where(DocumentChunk.doc_id == doc_id))
            ).scalars().all() == []

        ret = await app.state.hybrid_retriever.retrieve("Travel Expense Guideline 650")
        assert ret.layer1_refused is True
        assert ret.evidences == []

        # 删除不存在文档返回 404
        assert (await client.delete(f"/api/v1/documents/{uuid.uuid4()}")).status_code == 404
        assert (await client.post(f"/api/v1/documents/{uuid.uuid4()}/index")).status_code == 404
