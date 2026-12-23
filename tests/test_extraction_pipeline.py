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
    CleaningLineageLog,
    ContractLedger,
    DocumentChunk,
    FinancialMetricsLedger,
    ReviewQueueItem,
)
from app.db.session import DatabaseManager
from app.main import create_app
from app.services.extraction.llm_client import GeminiLLMClient
from app.services.ingestion.ocr_router import OCRBlockResult, StubOCRProvider
from tests.conftest import build_interleaved_docx, build_mixed_scanned_pdf


def _gemini_json_response(payload_dict: dict[str, Any]) -> httpx.Response:
    body = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(payload_dict, ensure_ascii=False)}],
                }
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 320,
            "candidatesTokenCount": 140,
            "totalTokenCount": 460,
        },
    }
    return httpx.Response(200, json=body)


def _build_contract_text_pdf(output_path: Path, lines: list[str]) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 70
    for line in lines:
        page.insert_text((50, y), line, fontsize=11, fontname="helv")
        y += 22
    doc.save(str(output_path))
    doc.close()
    return output_path


def _clean_contract_lines() -> list[str]:
    return [
        "Contract Number: HT-2026-8801",
        "Contract Name: Cloud Data Platform Agreement",
        "Party A: StarRiver Technology Ltd",
        "Party B: BlueSea Cloud Services Ltd",
        "Total Amount: 1,205,000.00",
        "Currency: CNY",
        "VAT Rate: 6%",
        "Start Date: 2026-01-05",
        "End Date: 2026-12-31",
        "Payment Terms: Pay within 30 days after acceptance",
    ]


def _clean_contract_llm_payload(chunk_index: int = 0) -> dict[str, Any]:
    return {
        "fields": [
            {
                "raw_key": "Contract Number",
                "raw_value": "HT-2026-8801",
                "evidence_quote": "Contract Number: HT-2026-8801",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "Contract Name",
                "raw_value": "Cloud Data Platform Agreement",
                "evidence_quote": "Contract Name: Cloud Data Platform Agreement",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "Party A",
                "raw_value": "StarRiver Technology Ltd",
                "evidence_quote": "Party A: StarRiver Technology Ltd",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "Party B",
                "raw_value": "BlueSea Cloud Services Ltd",
                "evidence_quote": "Party B: BlueSea Cloud Services Ltd",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "Total Amount",
                "raw_value": "1,205,000.00",
                "evidence_quote": "Total Amount: 1,205,000.00",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "Currency",
                "raw_value": "CNY",
                "evidence_quote": "Currency: CNY",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "VAT Rate",
                "raw_value": "6%",
                "evidence_quote": "VAT Rate: 6%",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "Start Date",
                "raw_value": "2026-01-05",
                "evidence_quote": "Start Date: 2026-01-05",
                "source_chunk_index": chunk_index,
            },
            {
                "raw_key": "End Date",
                "raw_value": "2026-12-31",
                "evidence_quote": "End Date: 2026-12-31",
                "source_chunk_index": chunk_index,
            },
        ]
    }


def _make_settings(tmp_path: Path, pg_test_db_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        gemini_api_key="test-key",
        llm_max_retries=2,
        llm_retry_base_delay_seconds=0.0,
    )


# ---------------- 正向集成用例 ----------------


@pytest.mark.asyncio
async def test_clean_contract_auto_approves_and_advances_to_extracted(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return _gemini_json_response(_clean_contract_llm_payload(0))

    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(settings, transport=httpx.MockTransport(handler))
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )
    pdf_bytes = _build_contract_text_pdf(
        tmp_path / "clean_contract.pdf", _clean_contract_lines()
    ).read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("clean_contract.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        assert up.status_code == 202
        doc_id = uuid.UUID(up.json()["doc_id"])

        detail = await client.get(f"/api/v1/documents/{doc_id}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "EXTRACTED"

    # 校验 Gemini 请求 Schema 中绝不含 bbox / confidence
    assert len(calls) == 1
    schema_props = calls[0]["generationConfig"]["responseSchema"]["properties"]["fields"]["items"][
        "properties"
    ]
    assert set(schema_props.keys()) == {
        "raw_key",
        "raw_value",
        "evidence_quote",
        "source_chunk_index",
    }

    async with db_manager.session_factory() as session:
        ledger = (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalar_one()
        assert ledger.review_status == "AUTO_APPROVED"
        assert ledger.contract_no == "HT-2026-8801"
        assert ledger.contract_amount == Decimal("1205000.00")
        assert ledger.tax_rate == Decimal("0.0600")
        # bbox 必须确定性来自 document_chunks
        chunk0 = (
            await session.execute(
                select(DocumentChunk).where(
                    DocumentChunk.doc_id == doc_id, DocumentChunk.chunk_index == 0
                )
            )
        ).scalar_one()
        assert ledger.field_evidence["contract_amount"]["evidence_bbox"] == chunk0.bbox

        reviews = (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
        ).scalars().all()
        assert reviews == []

        lineages = (
            await session.execute(
                select(CleaningLineageLog).where(CleaningLineageLog.doc_id == doc_id)
            )
        ).scalars().all()
        assert len(lineages) >= 9


@pytest.mark.asyncio
async def test_policy_document_skips_llm_and_advances_to_extracted(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    llm_called = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal llm_called
        llm_called += 1
        return httpx.Response(500)

    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(settings, transport=httpx.MockTransport(handler))
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )
    docx_bytes = build_interleaved_docx(tmp_path / "policy.docx").read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("policy.docx", docx_bytes, "application/octet-stream")},
            data={"doc_category": "policy"},
        )
        assert up.status_code == 202
        doc_id = up.json()["doc_id"]
        detail = await client.get(f"/api/v1/documents/{doc_id}")
        assert detail.json()["status"] == "EXTRACTED"

    assert llm_called == 0


@pytest.mark.asyncio
async def test_scanned_contract_triggers_dual_sampling_and_passes_on_equivalent_value(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    call_count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _gemini_json_response(_clean_contract_llm_payload(1))
        # 二次采样以不同格式返回相同金额/日期/税率，经标准化后应一致通过
        return _gemini_json_response(
            {
                "fields": [
                    {
                        "raw_key": "contract_amount",
                        "raw_value": "¥1205000",
                        "evidence_quote": "Total Amount: 1,205,000.00",
                        "source_chunk_index": 1,
                    },
                    {
                        "raw_key": "tax_rate",
                        "raw_value": "0.06",
                        "evidence_quote": "VAT Rate: 6%",
                        "source_chunk_index": 1,
                    },
                    {
                        "raw_key": "start_date",
                        "raw_value": "2026/01/05",
                        "evidence_quote": "Start Date: 2026-01-05",
                        "source_chunk_index": 1,
                    },
                    {
                        "raw_key": "end_date",
                        "raw_value": "2026.12.31",
                        "evidence_quote": "End Date: 2026-12-31",
                        "source_chunk_index": 1,
                    },
                ]
            }
        )

    ocr_text = "\n".join(_clean_contract_lines())
    ocr = StubOCRProvider(
        responder=lambda _img, p: [
            OCRBlockResult(
                text=ocr_text,
                bbox=[{"page": p, "x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}],
                confidence=Decimal("0.950"),
            )
        ]
    )
    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(settings, transport=httpx.MockTransport(handler))
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=ocr,
        llm_client=llm_client,
        enable_indexing=False,
    )
    mixed_pdf = build_mixed_scanned_pdf(tmp_path / "scanned_contract.pdf").read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("scanned_contract.pdf", mixed_pdf, "application/pdf")},
            data={"doc_category": "contract"},
        )
        assert up.status_code == 202
        doc_id = up.json()["doc_id"]
        detail = await client.get(f"/api/v1/documents/{doc_id}")
        assert detail.json()["is_scanned"] is True
        assert detail.json()["status"] == "EXTRACTED"

    assert call_count == 2


# ---------------- 负面与边界集成用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_dirty_contract_safely_persists_nulls_without_integrity_error(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    # 含非法税率 7% + 到期日早于生效日 + 大小写金额矛盾
    dirty_lines = [
        "Contract Number: HT-2026-DIRTY",
        "Contract Name: Dirty Data Contract",
        "Party A: Alpha Corp",
        "Party B: Beta Corp",
        "Total Amount: 1,000,000.00",
        "Amount In Words: 人民币壹佰零壹万元整",
        "VAT Rate: 7%",
        "Start Date: 2026-10-01",
        "End Date: 2026-01-01",
    ]
    dirty_payload = {
        "fields": [
            {
                "raw_key": "contract_no",
                "raw_value": "HT-2026-DIRTY",
                "evidence_quote": "Contract Number: HT-2026-DIRTY",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "contract_name",
                "raw_value": "Dirty Data Contract",
                "evidence_quote": "Contract Name: Dirty Data Contract",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "party_a",
                "raw_value": "Alpha Corp",
                "evidence_quote": "Party A: Alpha Corp",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "party_b",
                "raw_value": "Beta Corp",
                "evidence_quote": "Party B: Beta Corp",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "contract_amount",
                "raw_value": "1,000,000.00",
                "evidence_quote": "Total Amount: 1,000,000.00",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "contract_amount_upper_raw",
                "raw_value": "人民币壹佰零壹万元整",
                "evidence_quote": "Amount In Words: 人民币壹佰零壹万元整",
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
                "raw_value": "2026-10-01",
                "evidence_quote": "Start Date: 2026-10-01",
                "source_chunk_index": 0,
            },
            {
                "raw_key": "end_date",
                "raw_value": "2026-01-01",
                "evidence_quote": "End Date: 2026-01-01",
                "source_chunk_index": 0,
            },
        ]
    }

    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(
        settings, transport=httpx.MockTransport(lambda _r: _gemini_json_response(dirty_payload))
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )
    pdf_bytes = _build_contract_text_pdf(tmp_path / "dirty.pdf", dirty_lines).read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("dirty.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])
        detail = await client.get(f"/api/v1/documents/{doc_id}")
        assert detail.json()["status"] == "NEEDS_REVIEW"

    async with db_manager.session_factory() as session:
        ledger = (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalar_one()
        assert ledger.review_status == "PENDING_REVIEW"
        # 非法税率与倒置到期日必须安全置 NULL，不得引发 DB IntegrityError
        assert ledger.tax_rate is None
        assert ledger.end_date is None

        reviews = (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
        ).scalars().all()
        review_fields = {r.field_name for r in reviews}
        assert {"tax_rate", "end_date", "contract_amount"}.issubset(review_fields)


@pytest.mark.asyncio
async def test_dirty_report_skips_unparseable_metric_row_but_writes_lineage_and_review(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    report_lines = [
        "Entity: Sample Corp",
        "Period: 2025-FY",
        "Revenue: N/A_BAD_NUMBER CNY",
    ]
    report_payload = {
        "metrics": [
            {
                "fields": [
                    {
                        "raw_key": "entity_name",
                        "raw_value": "Sample Corp",
                        "evidence_quote": "Entity: Sample Corp",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "fiscal_period",
                        "raw_value": "2025-FY",
                        "evidence_quote": "Period: 2025-FY",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_name",
                        "raw_value": "Revenue",
                        "evidence_quote": "Revenue: N/A_BAD_NUMBER CNY",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_value",
                        "raw_value": "N/A_BAD_NUMBER",
                        "evidence_quote": "Revenue: N/A_BAD_NUMBER CNY",
                        "source_chunk_index": 0,
                    },
                    {
                        "raw_key": "metric_unit",
                        "raw_value": "CNY",
                        "evidence_quote": "Revenue: N/A_BAD_NUMBER CNY",
                        "source_chunk_index": 0,
                    },
                ]
            }
        ]
    }
    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(
        settings, transport=httpx.MockTransport(lambda _r: _gemini_json_response(report_payload))
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )
    pdf_bytes = _build_contract_text_pdf(tmp_path / "dirty_report.pdf", report_lines).read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("dirty_report.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "financial_report"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])
        detail = await client.get(f"/api/v1/documents/{doc_id}")
        assert detail.json()["status"] == "NEEDS_REVIEW"

    async with db_manager.session_factory() as session:
        # 无法解析数值的坏指标不强行写坏台账行
        metrics = (
            await session.execute(
                select(FinancialMetricsLedger).where(
                    FinancialMetricsLedger.source_doc_id == doc_id
                )
            )
        ).scalars().all()
        assert metrics == []
        reviews = (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
        ).scalars().all()
        assert len(reviews) == 1
        assert reviews[0].field_name == "metric_value"
        assert reviews[0].trigger_tier == "TIER1_RULE"
        lineages = (
            await session.execute(
                select(CleaningLineageLog).where(CleaningLineageLog.doc_id == doc_id)
            )
        ).scalars().all()
        assert any(li.field_name == "metric_value" and li.status == "FAILED" for li in lineages)


@pytest.mark.asyncio
async def test_db_failure_during_review_insert_rolls_back_entire_transaction(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, monkeypatch
) -> None:
    # 制造脏税率合同，并在写 review_queue 时注入非法 trigger_tier 触发 DB 约束报错
    payload = _clean_contract_llm_payload(0)
    for f in payload["fields"]:
        if f["raw_key"] == "VAT Rate":
            f["raw_value"] = "7%"

    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(
        settings, transport=httpx.MockTransport(lambda _r: _gemini_json_response(payload))
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )

    from app.services.extraction.pipeline import ExtractionPipeline

    real_stage = ExtractionPipeline._stage_lineage_and_reviews

    def corrupt_review_insert(*, session, doc_id, record_id, cleaning_res, review_candidates):
        real_stage(
            session=session,
            doc_id=doc_id,
            record_id=record_id,
            cleaning_res=cleaning_res,
            review_candidates=review_candidates,
        )
        # 追加一条违背 trigger_tier CHECK 约束的坏 review_queue 记录，逼出事务回滚
        session.add(
            ReviewQueueItem(
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=record_id,
                field_name="tax_rate",
                trigger_tier="INVALID_TIER",
                trigger_reason="simulated db error",
            )
        )

    monkeypatch.setattr(
        ExtractionPipeline,
        "_stage_lineage_and_reviews",
        staticmethod(corrupt_review_insert),
    )

    pdf_bytes = _build_contract_text_pdf(
        tmp_path / "rollback.pdf", _clean_contract_lines()
    ).read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("rollback.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])
        detail = await client.get(f"/api/v1/documents/{doc_id}")
        assert detail.json()["status"] == "FAILED"

    async with db_manager.session_factory() as session:
        # 整事务原子回滚，不得留下任何孤儿台账或血缘记录
        assert (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalars().all() == []
        assert (
            await session.execute(
                select(CleaningLineageLog).where(CleaningLineageLog.doc_id == doc_id)
            )
        ).scalars().all() == []
        assert (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_out_of_bounds_chunk_index_degrades_safely_to_needs_review(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    payload = _clean_contract_llm_payload(0)
    payload["fields"][0]["source_chunk_index"] = 999

    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(
        settings, transport=httpx.MockTransport(lambda _r: _gemini_json_response(payload))
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )
    pdf_bytes = _build_contract_text_pdf(
        tmp_path / "oob.pdf", _clean_contract_lines()
    ).read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("oob.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])
        detail = await client.get(f"/api/v1/documents/{doc_id}")
        assert detail.json()["status"] == "NEEDS_REVIEW"

    async with db_manager.session_factory() as session:
        reviews = (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
        ).scalars().all()
        assert len(reviews) == 1
        assert reviews[0].field_name == "contract_no"
        assert reviews[0].trigger_tier == "TIER2_GROUNDING"
        assert "越界" in reviews[0].trigger_reason


@pytest.mark.asyncio
async def test_llm_timeout_and_malformed_json_retries_fail_and_retry_is_idempotent(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    mode = {"state": "timeout", "attempts": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        mode["attempts"] += 1
        if mode["state"] == "timeout":
            raise httpx.ReadTimeout("simulated timeout")
        if mode["state"] == "bad_json":
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "{not-valid-json"}]}}]},
            )
        if mode["state"] == "forbidden_key":
            # 试图返回禁止的 confidence 字段，必须被 Pydantic extra="forbid" 拒绝
            bad = _clean_contract_llm_payload(0)
            bad["fields"][0]["confidence"] = 0.99
            return _gemini_json_response(bad)
        return _gemini_json_response(_clean_contract_llm_payload(0))

    settings = _make_settings(tmp_path, pg_test_db_url)
    llm_client = GeminiLLMClient.from_settings(settings, transport=httpx.MockTransport(handler))
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm_client,
        enable_indexing=False,
    )
    pdf_bytes = _build_contract_text_pdf(
        tmp_path / "retry_extract.pdf", _clean_contract_lines()
    ).read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. 超时耗尽重试（1 + 2 = 3 次）-> FAILED
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("retry_extract.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        doc_id = uuid.UUID(up.json()["doc_id"])
        assert mode["attempts"] == 3
        d1 = await client.get(f"/api/v1/documents/{doc_id}")
        assert d1.json()["status"] == "FAILED"
        assert "超时" in (d1.json()["error_message"] or "")

        # 2. 畸形 JSON -> FAILED
        mode["state"] = "bad_json"
        r_bad = await client.post(f"/api/v1/documents/{doc_id}/retry")
        assert r_bad.status_code == 202
        d2 = await client.get(f"/api/v1/documents/{doc_id}")
        assert d2.json()["status"] == "FAILED"
        assert "合法 JSON" in (d2.json()["error_message"] or "")

        # 3. 含禁用字段 confidence -> FAILED
        mode["state"] = "forbidden_key"
        r_forbid = await client.post(f"/api/v1/documents/{doc_id}/retry")
        assert r_forbid.status_code == 202
        d3 = await client.get(f"/api/v1/documents/{doc_id}")
        assert d3.json()["status"] == "FAILED"

        # 4. 恢复正常后重跑 -> EXTRACTED 且幂等无重复台账/复核项
        mode["state"] = "ok"
        r_ok = await client.post(f"/api/v1/documents/{doc_id}/retry")
        assert r_ok.status_code == 202
        d4 = await client.get(f"/api/v1/documents/{doc_id}")
        assert d4.json()["status"] == "EXTRACTED"

    async with db_manager.session_factory() as session:
        ledgers = (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalars().all()
        assert len(ledgers) == 1
        assert ledgers[0].review_status == "AUTO_APPROVED"
