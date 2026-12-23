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
from app.db.models import AuditLog, ContractLedger, Document, ReviewQueueItem
from app.db.session import DatabaseManager
from app.main import create_app
from app.services.extraction.llm_client import GeminiLLMClient
from app.services.ingestion.ocr_router import StubOCRProvider


def _gemini_json_response(payload_dict: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {"content": {"parts": [{"text": json.dumps(payload_dict, ensure_ascii=False)}]}}
            ],
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 80,
                "totalTokenCount": 180,
            },
        },
    )


def _build_pdf(output_path: Path, lines: list[str]) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 70
    for line in lines:
        page.insert_text((50, y), line, fontsize=11, fontname="helv")
        y += 22
    doc.save(str(output_path))
    doc.close()
    return output_path.read_bytes()


async def _seed_needs_review_contract(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
    *,
    sync_calls: list[tuple[uuid.UUID, int]] | None = None,
):
    lines = [
        "Contract Number: HT-2026-REV1",
        "Contract Name: Review Loop Test Contract",
        "Party A: Acme Buyer Ltd",
        "Party B: Zenith Supplier Ltd",
        "Total Amount: 500,000.00",
        "VAT Rate: 7%",
        "Start Date: 2026-06-01",
        "End Date: 2026-03-01",
    ]
    llm_payload = {
        "fields": [
            {
                "raw_key": "contract_no",
                "raw_value": "HT-2026-REV1",
                "evidence_quote": "Contract Number: HT-2026-REV1",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "contract_name",
                "raw_value": "Review Loop Test Contract",
                "evidence_quote": "Contract Name: Review Loop Test Contract",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "party_a",
                "raw_value": "Acme Buyer Ltd",
                "evidence_quote": "Party A: Acme Buyer Ltd",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "party_b",
                "raw_value": "Zenith Supplier Ltd",
                "evidence_quote": "Party B: Zenith Supplier Ltd",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "contract_amount",
                "raw_value": "500,000.00",
                "evidence_quote": "Total Amount: 500,000.00",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "tax_rate",
                "raw_value": "7%",
                "evidence_quote": "VAT Rate: 7%",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "start_date",
                "raw_value": "2026-06-01",
                "evidence_quote": "Start Date: 2026-06-01",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "end_date",
                "raw_value": "2026-03-01",
                "evidence_quote": "End Date: 2026-03-01",
                "source_chunk_index": 0,
            },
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
    llm_client = GeminiLLMClient.from_settings(
        settings, transport=httpx.MockTransport(lambda _r: _gemini_json_response(llm_payload))
    )

    async def _sync_hook(doc_id: uuid.UUID, audit_id: int) -> None:
        if sync_calls is not None:
            sync_calls.append((doc_id, audit_id))

    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        post_review_sync_hook=_sync_hook,
        enable_indexing=False,
    )
    pdf_bytes = _build_pdf(tmp_path / "review_contract.pdf", lines)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as seed_client:
        up = await seed_client.post(
            "/api/v1/documents/upload",
            files={"file": ("review_contract.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        assert up.status_code == 202
        doc_id = uuid.UUID(up.json()["doc_id"])
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )
    return client, doc_id


# ---------------- 正向闭环用例 ----------------


@pytest.mark.asyncio
async def test_review_queue_resolve_full_closed_loop_and_audits(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    sync_calls: list[tuple[uuid.UUID, int]] = []
    client, doc_id = await _seed_needs_review_contract(
        tmp_path, pg_test_db_url, db_manager, sync_calls=sync_calls
    )
    async with client:
        # 1. 查询 OPEN 复核队列（含 tax_rate 与 end_date 两条）
        list_resp = await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})
        assert list_resp.status_code == 200
        body = list_resp.json()
        assert body["total"] == 2
        by_field = {item["field_name"]: item for item in body["items"]}
        assert set(by_field.keys()) == {"tax_rate", "end_date"}

        # 2. 查看单条复核详情（含 evidence_bbox、台账快照、清洗血缘）
        tax_review_id = by_field["tax_rate"]["id"]
        detail_resp = await client.get(f"/api/v1/reviews/{tax_review_id}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert len(detail["review"]["evidence_bbox"]) >= 1
        assert detail["ledger_snapshot"]["review_status"] == "PENDING_REVIEW"
        assert detail["ledger_snapshot"]["tax_rate"] is None
        assert len(detail["lineage_logs"]) == 1
        assert detail["lineage_logs"][0]["status"] == "FAILED"

        # 3. 修正第一条（tax_rate -> "6%"）：此时还有 1 条 OPEN，文档仍保持 NEEDS_REVIEW
        res1 = await client.post(
            f"/api/v1/reviews/{tax_review_id}/resolve",
            json={
                "resolved_value": "6%",
                "reviewer_note": "核对发票条款确认为 6% 服务业税率",
                "operator": "auditor_zhang",
            },
        )
        assert res1.status_code == 200
        r1_json = res1.json()
        assert r1_json["review"]["status"] == "RESOLVED"
        assert r1_json["review"]["resolved_value"] == "0.0600"
        assert r1_json["audit_log"]["after_value"] == "0.0600"
        assert r1_json["audit_log"]["vector_synced"] is False
        assert r1_json["remaining_open_reviews"] == 1
        assert r1_json["document_status"] == "NEEDS_REVIEW"
        assert sync_calls == []

        # 4. 修正最后一条（end_date）：台账升级 MANUALLY_APPROVED，文档推进 EXTRACTED
        end_review_id = by_field["end_date"]["id"]
        res2 = await client.post(
            f"/api/v1/reviews/{end_review_id}/resolve",
            json={
                "resolved_value": "2026年12月31日",
                "reviewer_note": "原文扫描件识别误读，实际到期日为年底",
                "operator": "auditor_zhang",
            },
        )
        assert res2.status_code == 200
        r2_json = res2.json()
        assert r2_json["review"]["resolved_value"] == "2026-12-31"
        assert r2_json["remaining_open_reviews"] == 0
        assert r2_json["ledger_review_status"] == "MANUALLY_APPROVED"
        assert r2_json["document_status"] == "EXTRACTED"
        assert len(sync_calls) == 1
        assert sync_calls[0][0] == doc_id

        # 5. 查询文档血缘与审计轨迹端点
        lin_resp = await client.get(f"/api/v1/documents/{doc_id}/lineage")
        assert lin_resp.status_code == 200
        assert lin_resp.json()["total"] >= 8

        aud_resp = await client.get(f"/api/v1/documents/{doc_id}/audits")
        assert aud_resp.status_code == 200
        assert aud_resp.json()["total"] == 2
        assert all(item["vector_synced"] is False for item in aud_resp.json()["items"])

    # 校验数据库落库状态一致
    async with db_manager.session_factory() as session:
        ledger = (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalar_one()
        assert ledger.tax_rate == Decimal("0.0600")
        assert ledger.end_date is not None and ledger.end_date.isoformat() == "2026-12-31"
        assert ledger.review_status == "MANUALLY_APPROVED"
        assert ledger.field_evidence["tax_rate"]["verified_by"] == "manual"


@pytest.mark.asyncio
async def test_reject_review_writes_audit_and_converges_status(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    client, doc_id = await _seed_needs_review_contract(tmp_path, pg_test_db_url, db_manager)
    async with client:
        items = (
            await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})
        ).json()["items"]
        for idx, item in enumerate(items):
            resp = await client.post(
                f"/api/v1/reviews/{item['id']}/reject",
                json={"reviewer_note": "该项无效作废", "operator": "auditor_li"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["review"]["status"] == "REJECTED"
            assert body["audit_log"]["after_value"] is None
            if idx == len(items) - 1:
                assert body["document_status"] == "EXTRACTED"
                assert body["ledger_review_status"] == "MANUALLY_APPROVED"

        audits = (await client.get(f"/api/v1/documents/{doc_id}/audits")).json()
        assert audits["total"] == len(items)


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_duplicate_resolve_or_reject_returns_409_conflict(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    client, doc_id = await _seed_needs_review_contract(tmp_path, pg_test_db_url, db_manager)
    async with client:
        items = (
            await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})
        ).json()["items"]
        tax_item = next(i for i in items if i["field_name"] == "tax_rate")
        review_id = tax_item["id"]

        ok = await client.post(
            f"/api/v1/reviews/{review_id}/resolve",
            json={"resolved_value": "6%", "operator": "auditor_a"},
        )
        assert ok.status_code == 200

        # 重复 resolve 返回 409
        dup_resolve = await client.post(
            f"/api/v1/reviews/{review_id}/resolve",
            json={"resolved_value": "13%", "operator": "auditor_b"},
        )
        assert dup_resolve.status_code == 409

        # 对已 RESOLVED 的项 reject 返回 409
        dup_reject = await client.post(
            f"/api/v1/reviews/{review_id}/reject",
            json={"operator": "auditor_b"},
        )
        assert dup_reject.status_code == 409


@pytest.mark.asyncio
async def test_invalid_human_input_returns_422_and_makes_zero_db_changes(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    client, doc_id = await _seed_needs_review_contract(tmp_path, pg_test_db_url, db_manager)
    async with client:
        items = (
            await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})
        ).json()["items"]
        by_field = {i["field_name"]: i["id"] for i in items}

        # 1. 非法税率 7% -> 422
        r_tax = await client.post(
            f"/api/v1/reviews/{by_field['tax_rate']}/resolve",
            json={"resolved_value": "7%", "operator": "auditor_x"},
        )
        assert r_tax.status_code == 422

        # 2. 不存在的日历日期 2026-02-30 -> 422
        r_date1 = await client.post(
            f"/api/v1/reviews/{by_field['end_date']}/resolve",
            json={"resolved_value": "2026-02-30", "operator": "auditor_x"},
        )
        assert r_date1.status_code == 422

        # 3. 仍早于 start_date (2026-06-01) 的到期日期 -> 422
        r_date2 = await client.post(
            f"/api/v1/reviews/{by_field['end_date']}/resolve",
            json={"resolved_value": "2026-05-01", "operator": "auditor_x"},
        )
        assert r_date2.status_code == 422

    # 断言数据库零改动
    async with db_manager.session_factory() as session:
        open_reviews = (
            await session.execute(
                select(ReviewQueueItem).where(
                    ReviewQueueItem.doc_id == doc_id, ReviewQueueItem.status == "OPEN"
                )
            )
        ).scalars().all()
        assert len(open_reviews) == 2
        audits = (
            await session.execute(select(AuditLog).where(AuditLog.doc_id == doc_id))
        ).scalars().all()
        assert audits == []
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.status == "NEEDS_REVIEW"


@pytest.mark.asyncio
async def test_negative_amount_resolve_returns_422(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    client, doc_id = await _seed_needs_review_contract(tmp_path, pg_test_db_url, db_manager)
    # 插入一条针对 contract_amount 的 OPEN 复核项测试负数金额拦截
    async with db_manager.session_factory() as session, session.begin():
        ledger = (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalar_one()
        amt_review = ReviewQueueItem(
            doc_id=doc_id,
            target_table="contract_ledger",
            record_id=ledger.id,
            field_name="contract_amount",
            extracted_value="500000.00",
            raw_value="500,000.00",
            evidence_bbox=[],
            trigger_tier="TIER3_OCR_OR_CONSISTENCY",
            trigger_reason="双采样不一致",
            status="OPEN",
        )
        session.add(amt_review)
        await session.flush()
        amt_review_id = amt_review.id

    async with client:
        bad = await client.post(
            f"/api/v1/reviews/{amt_review_id}/resolve",
            json={"resolved_value": "-50000", "operator": "auditor_x"},
        )
        assert bad.status_code == 422


@pytest.mark.asyncio
async def test_nonexistent_review_and_document_ids_return_404(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    client, _doc_id = await _seed_needs_review_contract(tmp_path, pg_test_db_url, db_manager)
    missing = uuid.uuid4()
    async with client:
        assert (await client.get(f"/api/v1/reviews/{missing}")).status_code == 404
        assert (
            await client.post(
                f"/api/v1/reviews/{missing}/resolve",
                json={"resolved_value": "6%", "operator": "auditor"},
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/v1/reviews/{missing}/reject",
                json={"operator": "auditor"},
            )
        ).status_code == 404
        assert (await client.get(f"/api/v1/documents/{missing}/lineage")).status_code == 404
        assert (await client.get(f"/api/v1/documents/{missing}/audits")).status_code == 404
