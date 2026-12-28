from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pymupdf as fitz
import pytest
from sqlalchemy import select, text

from app.config import Settings
from app.db.models import AuditLog, ContractLedger, Document, DocumentChunk, ReviewQueueItem
from app.db.session import DatabaseManager
from app.schemas.chat import ChatRequest
from app.schemas.extraction import (
    LLMCallResult,
    LLMContractExtractionOutput,
    LLMExtractedField,
    TokenUsage,
)
from app.schemas.parsing import full_page_bbox
from app.schemas.review import ReviewResolveRequest
from app.services.extraction.pipeline import ExtractionPipeline
from app.services.ingestion.ocr_router import GeminiOCRProvider, OCRBlockResult, StubOCRProvider
from app.services.ingestion.pdf_parser import parse_pdf
from app.services.ingestion.pipeline import IngestionPipeline
from app.services.retrieval.hybrid_retriever import HybridRetriever
from app.services.retrieval.index_manager import IndexManager
from app.services.retrieval.rag_service import RAGService
from app.services.review.service import ReviewService
from scripts.make_scanned_pdf import generate_scanned_pdf
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub
from tests.test_refusal_and_sse import StubChatClient


class _ScriptedStructuredLLM:
    """确定性双采样 LLM 替身（仅替代外部 Gemini 抽取 HTTP，不跳过任何真实清洗/门控逻辑）。"""

    def __init__(self, responses: list[LLMContractExtractionOutput]) -> None:
        self._responses = list(responses)
        self.calls: int = 0

    async def generate_structured(
        self,
        *,
        prompt: str,
        response_model,
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> LLMCallResult:
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return LLMCallResult(
            data=self._responses[idx],
            token_usage=TokenUsage(prompt_tokens=200, completion_tokens=80, total_tokens=280),
            latency_ms=10,
        )


def _build_digital_contract_pdf(target: Path) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    lines = [
        "云平台运维服务采购合同",
        "合同编号：HT-SCAN-2026-01",
        "甲方：星河智能科技有限公司",
        "乙方：蓝海云算服务有限公司",
        "合同总金额：680,000.00元（人民币陆拾捌万元整）",
        "币种：CNY",
        "增值税税率：6%",
        "生效日期：2026-03-01",
        "到期日期：2027-02-28",
        "付款条款：合同签署后支付预付款30%，终验合格后15个工作日内支付70%尾款。",
    ]
    y = 70.0
    for line in lines:
        page.insert_text((50.0, y), line, fontname="china-s", fontsize=12)
        y += 28.0
    doc.save(str(target))
    doc.close()
    return target


def _build_hybrid_contract_pdf(tmp_path: Path) -> Path:
    """构造 2 页混合 PDF：第 1 页电子文本 + 第 2 页退化扫描签章页（无文本层）。"""
    p2_src = tmp_path / "p2_src.pdf"
    d2 = fitz.open()
    pg2 = d2.new_page(width=595, height=842)
    pg2.insert_text(
        (50.0, 90.0),
        "签章页：合同总金额：680,000.00元 甲方盖章：星河智能科技有限公司",
        fontname="china-s",
        fontsize=12,
    )
    d2.save(str(p2_src))
    d2.close()

    p2_scan = tmp_path / "p2_scan.pdf"
    generate_scanned_pdf(
        input_pdf=p2_src,
        output_pdf=p2_scan,
        output_gt=tmp_path / "p2_gt.json",
        start_page=1,
        end_page=1,
        level="medium",
        seed=42,
        dpi=180,
    )

    hybrid_path = tmp_path / "hybrid_contract.pdf"
    merged = fitz.open()
    pg1 = merged.new_page(width=595, height=842)
    pg1.insert_text(
        (50.0, 80.0),
        "第一条 总则：本合同为电子文本条款页，编号 HT-HYB-2026-09，约定服务范围与交付验收标准。",
        fontname="china-s",
        fontsize=12,
    )
    scan_doc = fitz.open(str(p2_scan))
    merged.insert_pdf(scan_doc)
    scan_doc.close()
    merged.save(str(hybrid_path))
    merged.close()
    return hybrid_path


def _contract_output(*, amount_raw: str) -> LLMContractExtractionOutput:
    return LLMContractExtractionOutput(
        fields=[
            LLMExtractedField(
                raw_key="合同编号",
                raw_value="HT-SCAN-2026-01",
                evidence_quote="合同编号：HT-SCAN-2026-01",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="合同名称",
                raw_value="云平台运维服务采购合同",
                evidence_quote="云平台运维服务采购合同",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="甲方",
                raw_value="星河智能科技有限公司",
                evidence_quote="甲方：星河智能科技有限公司",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="乙方",
                raw_value="蓝海云算服务有限公司",
                evidence_quote="乙方：蓝海云算服务有限公司",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="合同总金额",
                raw_value=amount_raw,
                evidence_quote="合同总金额：680,000.00元（人民币陆拾捌万元整）",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="币种",
                raw_value="CNY",
                evidence_quote="币种：CNY",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="税率",
                raw_value="6%",
                evidence_quote="增值税税率：6%",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="生效日期",
                raw_value="2026-03-01",
                evidence_quote="生效日期：2026-03-01",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="到期日期",
                raw_value="2027-02-28",
                evidence_quote="到期日期：2027-02-28",
                source_chunk_index=0,
            ),
            LLMExtractedField(
                raw_key="付款条款",
                raw_value="合同签署后支付预付款30%，终验合格后15个工作日内支付70%尾款。",
                evidence_quote="付款条款：合同签署后支付预付款30%，终验合格后15个工作日内支付70%尾款。",
                source_chunk_index=0,
            ),
        ]
    )


def _mock_gemini_ocr_transport(ocr_text: str) -> httpx.MockTransport:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": ocr_text}]}}
                ]
            },
        )

    return httpx.MockTransport(handler)


async def _insert_pending_doc(
    db_manager: DatabaseManager,
    *,
    file_path: Path,
    upload_dir: Path,
    file_name: str,
    doc_category: str = "contract",
) -> uuid.UUID:
    raw = file_path.read_bytes()
    doc_id = uuid.uuid4()
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored_path = upload_dir / f"{doc_id}.pdf"
    stored_path.write_bytes(raw)
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name=file_name,
                file_type="pdf",
                file_hash=hashlib.sha256(raw).hexdigest(),
                doc_category=doc_category,
                file_size_bytes=len(raw),
                page_count=0,
                status="PENDING",
                storage_path=str(stored_path),
            )
        )
    return doc_id


# ---------------- 正向用例 ----------------


@pytest.mark.asyncio
async def test_scanned_pdf_medium_seed42_closed_loop_ocr_tier3_review_hotsync_and_qa(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    """
    真实退化扫描件（medium / seed=42）离线全链路闭环（仅 Mock 外部 HTTP）：
    纯图像 PDF -> GeminiOCRProvider -> 切分 -> 双采样不一致触发 TIER3_OCR_OR_CONSISTENCY ->
    NEEDS_REVIEW 检索与视图隔离 -> 人工复核 resolve + 热同步 -> INDEXED & v_approved_contracts ->
    RAG 问答与 CitationVerifier 确定性引用核验。
    """
    src_pdf = _build_digital_contract_pdf(tmp_path / "digital_contract.pdf")
    scan_pdf = tmp_path / "scanned_contract_med42.pdf"
    gt_json = tmp_path / "scanned_contract_med42_gt.json"
    gt = generate_scanned_pdf(
        input_pdf=src_pdf,
        output_pdf=scan_pdf,
        output_gt=gt_json,
        start_page=1,
        end_page=1,
        level="medium",
        seed=42,
        dpi=180,
    )
    ocr_text = gt["pages"][0]["raw_text"]
    assert "680,000.00" in ocr_text

    # 校验确实是 0 文本层纯图像 PDF
    with fitz.open(str(scan_pdf)) as check_doc:
        assert len((check_doc.load_page(0).get_text("text") or "").strip()) == 0

    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_min_rerank_score=0.35,
        rag_min_citation_fuzzy=0.55,
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    # 扫描件强制双采样：第 1 次 680,000.00，第 2 次 688,000.00 -> 触发 TIER3_OCR_OR_CONSISTENCY
    llm = _ScriptedStructuredLLM(
        [
            _contract_output(amount_raw="680,000.00元"),
            _contract_output(amount_raw="688,000.00元"),
        ]
    )
    extract_pipeline = ExtractionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        llm_client=llm,
        post_extract_hook=idx_mgr.auto_index_after_extract,
    )
    ocr_provider = GeminiOCRProvider(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        base_url="https://mock.gemini.local",
        transport=_mock_gemini_ocr_transport(ocr_text),
    )
    ingest_pipeline = IngestionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        ocr_provider=ocr_provider,
        post_parse_hook=extract_pipeline.process_document,
    )

    doc_id = await _insert_pending_doc(
        db_manager,
        file_path=scan_pdf,
        upload_dir=settings.resolved_upload_dir,
        file_name="scanned_contract_med42.pdf",
    )
    await ingest_pipeline.process_document(doc_id)

    # 1. 验证 OCR + 双采样触发 TIER3_OCR_OR_CONSISTENCY 且文档停在 NEEDS_REVIEW
    assert llm.calls == 2
    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.is_scanned is True
        assert doc.status == "NEEDS_REVIEW"

        reviews = (
            await session.execute(
                select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id)
            )
        ).scalars().all()
        assert len(reviews) == 1
        review_item = reviews[0]
        assert review_item.field_name == "contract_amount"
        assert review_item.trigger_tier == "TIER3_OCR_OR_CONSISTENCY"

        # 未复核记录严禁出现在 v_approved_contracts 视图中
        approved_cnt = (
            await session.execute(text("SELECT COUNT(*) FROM v_approved_contracts"))
        ).scalar_one()
        assert approved_cnt == 0

    # 2. 复核前：未复核记录严禁生成 structured_summary 且不入 v_approved_contracts，
    #    但原始 OCR 正文切片已解耦建索引、可供非结构化问答检索
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    chat_stub = StubChatClient(
        chunks=[
            "付款条款约定：合同签署后支付预付款30%，终验合格后15个工作日内支付70%尾款 [C1]。"
        ]
    )
    rag = RAGService(
        session_factory=db_manager.session_factory,
        retriever=retriever,
        chat_client=chat_stub,
        settings=settings,
    )
    pre_ret = await retriever.retrieve("合同 HT-SCAN-2026-01 付款条款")
    assert pre_ret.layer1_refused is False
    assert all(ev.chunk_type != "structured_summary" for ev in pre_ret.evidences)

    # 3. 人工复核 resolve -> 写审计日志 + 热同步回向量库与 BM25 -> 视图可见
    review_svc = ReviewService(
        settings=settings,
        post_review_sync_hook=idx_mgr.sync_after_review,
    )
    async with db_manager.session_factory() as session:
        resolve_res = await review_svc.resolve_review(
            session,
            review_item.id,
            ReviewResolveRequest(resolved_value="680000.00", operator="qa_reviewer"),
        )
    assert resolve_res.document_status == "INDEXED"
    assert resolve_res.ledger_review_status == "MANUALLY_APPROVED"
    assert resolve_res.audit_log.vector_synced is True

    async with db_manager.session_factory() as session:
        approved_rows = (
            await session.execute(
                text("SELECT contract_no, contract_amount FROM v_approved_contracts")
            )
        ).all()
        assert len(approved_rows) == 1
        assert approved_rows[0][0] == "HT-SCAN-2026-01"
        assert approved_rows[0][1] == Decimal("680000.00")

        audits = (
            await session.execute(select(AuditLog).where(AuditLog.doc_id == doc_id))
        ).scalars().all()
        assert len(audits) == 1 and audits[0].vector_synced is True

    # 4. 热同步后问答命中 OCR 切片并通过引用核验
    post_resp = await rag.answer(
        ChatRequest(
            question="预付款30%和终验合格后15个工作日内支付70%尾款的付款条款是什么？",
            mode="rag",
        )
    )
    assert post_resp.is_refused is False
    assert post_resp.route_type == "RAG_ONLY"
    assert post_resp.verified_count == 1
    assert post_resp.dropped_count == 0
    assert len(post_resp.citations) == 1
    assert post_resp.citations[0].page_num == 1


@pytest.mark.asyncio
async def test_hybrid_digital_and_scanned_pdf_triggers_ocr_only_on_scanned_page(
    tmp_path: Path,
) -> None:
    hybrid_pdf = _build_hybrid_contract_pdf(tmp_path)
    called_pages: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        # 每次调用即为扫描页 OCR
        body = json.loads(req.read().decode("utf-8"))
        assert body["contents"][0]["parts"][1]["inline_data"]["mime_type"] == "image/png"
        called_pages.append(len(called_pages) + 1)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": (
                                        "签章页：合同总金额：680,000.00元 "
                                        "甲方盖章：星河智能科技有限公司"
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    provider = GeminiOCRProvider(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        base_url="https://mock.gemini.local",
        transport=httpx.MockTransport(handler),
    )
    parsed = await parse_pdf(hybrid_pdf, ocr_provider=provider)
    assert parsed.page_count == 2
    assert parsed.is_scanned is True
    assert len(called_pages) == 1  # 仅第 2 页走 OCR，第 1 页电子页原生解析
    assert any("HT-HYB-2026-09" in b.content and b.page_num == 1 for b in parsed.blocks)
    assert any("680,000.00" in b.content and b.page_num == 2 for b in parsed.blocks)


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_gemini_ocr_http_500_marks_document_failed_without_orphan_chunks(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    src_pdf = _build_digital_contract_pdf(tmp_path / "src_500.pdf")
    scan_pdf = tmp_path / "scan_500.pdf"
    generate_scanned_pdf(
        input_pdf=src_pdf,
        output_pdf=scan_pdf,
        output_gt=tmp_path / "gt_500.json",
        level="medium",
        seed=42,
    )

    failing_ocr = GeminiOCRProvider(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        base_url="https://mock.gemini.local",
        max_retries=0,
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="upstream boom")),
    )
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    ingest = IngestionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        ocr_provider=failing_ocr,
    )
    doc_id = await _insert_pending_doc(
        db_manager,
        file_path=scan_pdf,
        upload_dir=settings.resolved_upload_dir,
        file_name="scan_500.pdf",
    )
    await ingest.process_document(doc_id)

    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.status == "FAILED"
        assert doc.error_message is not None and "500" in doc.error_message
        chunks = (
            await session.execute(select(DocumentChunk).where(DocumentChunk.doc_id == doc_id))
        ).scalars().all()
        assert chunks == []


@pytest.mark.asyncio
async def test_gemini_ocr_empty_response_produces_zero_chunks_without_crash(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    src_pdf = _build_digital_contract_pdf(tmp_path / "src_empty.pdf")
    scan_pdf = tmp_path / "scan_empty.pdf"
    generate_scanned_pdf(
        input_pdf=src_pdf,
        output_pdf=scan_pdf,
        output_gt=tmp_path / "gt_empty.json",
        level="medium",
        seed=42,
    )

    empty_ocr = GeminiOCRProvider(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        base_url="https://mock.gemini.local",
        max_retries=0,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"candidates": []})),
    )
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    ingest = IngestionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        ocr_provider=empty_ocr,
    )
    doc_id = await _insert_pending_doc(
        db_manager,
        file_path=scan_pdf,
        upload_dir=settings.resolved_upload_dir,
        file_name="scan_empty.pdf",
    )
    await ingest.process_document(doc_id)

    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.status == "PARSED"
        assert doc.is_scanned is True
        chunks = (
            await session.execute(select(DocumentChunk).where(DocumentChunk.doc_id == doc_id))
        ).scalars().all()
        assert chunks == []


@pytest.mark.asyncio
async def test_low_ocr_confidence_triggers_tier3_review_even_when_dual_sample_agrees(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
) -> None:
    src_pdf = _build_digital_contract_pdf(tmp_path / "src_lowconf.pdf")
    scan_pdf = tmp_path / "scan_lowconf.pdf"
    gt = generate_scanned_pdf(
        input_pdf=src_pdf,
        output_pdf=scan_pdf,
        output_gt=tmp_path / "gt_lowconf.json",
        level="medium",
        seed=42,
    )
    ocr_text = gt["pages"][0]["raw_text"]

    low_conf_ocr = StubOCRProvider(
        responder=lambda _img, page_num: [
            OCRBlockResult(
                text=ocr_text,
                bbox=[full_page_bbox(page_num)],
                confidence=Decimal("0.650"),
            )
        ]
    )
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    emb = DeterministicEmbeddingStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    # 两次采样完全一致，但 OCR 置信度 0.650 < 0.80 仍须触发 TIER3_OCR_OR_CONSISTENCY
    consistent_out = _contract_output(amount_raw="680,000.00元")
    llm = _ScriptedStructuredLLM([consistent_out, consistent_out])
    extract = ExtractionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        llm_client=llm,
        post_extract_hook=idx_mgr.auto_index_after_extract,
    )
    ingest = IngestionPipeline(
        session_factory=db_manager.session_factory,
        settings=settings,
        ocr_provider=low_conf_ocr,
        post_parse_hook=extract.process_document,
    )
    doc_id = await _insert_pending_doc(
        db_manager,
        file_path=scan_pdf,
        upload_dir=settings.resolved_upload_dir,
        file_name="scan_lowconf.pdf",
    )
    await ingest.process_document(doc_id)

    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.status == "NEEDS_REVIEW"
        ledger = (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalar_one()
        assert ledger.review_status == "PENDING_REVIEW"
        reviews = (
            await session.execute(select(ReviewQueueItem).where(ReviewQueueItem.doc_id == doc_id))
        ).scalars().all()
        assert len(reviews) >= 1
        assert all(r.trigger_tier == "TIER3_OCR_OR_CONSISTENCY" for r in reviews)
        assert all(r.ocr_score == Decimal("0.650") for r in reviews)
        approved_cnt = (
            await session.execute(text("SELECT COUNT(*) FROM v_approved_contracts"))
        ).scalar_one()
        assert approved_cnt == 0
