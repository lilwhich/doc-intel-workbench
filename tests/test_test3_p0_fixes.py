from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

import httpx
import pymupdf as fitz
import pytest
from pydantic import BaseModel
from sqlalchemy import select, text

from app.config import Settings
from app.db.models import (
    ContractLedger,
    Document,
    DocumentChunk,
    FinancialMetricsLedger,
    ReviewQueueItem,
)
from app.db.session import DatabaseManager
from app.main import create_app
from app.schemas.extraction import (
    ChunkSourceRef,
    LLMCallResult,
    LLMExtractedField,
    LLMFinancialMetricRecord,
    LLMReportExtractionOutput,
    TokenUsage,
)
from app.schemas.review import ReviewRejectRequest, ReviewResolveRequest
from app.services.extraction.extractor import StructuredExtractor
from app.services.ingestion.file_validator import validate_upload_bytes
from app.services.ingestion.ocr_router import StubOCRProvider
from app.services.retrieval.clients import EmbeddingResult, RerankResult, RerankScoreItem
from app.services.retrieval.index_manager import IndexManager
from app.services.review.service import ReviewService

TModel = TypeVar("TModel", bound=BaseModel)


class _DeterministicEmbedder:
    async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
        vecs: list[list[float]] = []
        for idx, t in enumerate(texts):
            seed = float((sum(ord(ch) for ch in t) + idx) % 97 + 1) / 100.0
            vecs.append([seed, 1.0 - seed, 0.5, 0.25])
        return EmbeddingResult(vectors=vecs, latency_ms=1)


class _StubReranker:
    async def rerank(
        self, *, query: str, documents: list[str], top_n: int
    ) -> RerankResult:
        items = [
            RerankScoreItem(index=i, relevance_score=max(0.6, 0.95 - i * 0.05))
            for i in range(min(top_n, len(documents)))
        ]
        return RerankResult(items=items, latency_ms=1)


class _ScriptedLLM:
    def __init__(self, responses: list[BaseModel]) -> None:
        self._responses = list(responses)
        self.calls = 0
        self.prompts: list[str] = []

    async def generate_structured(
        self,
        *,
        prompt: str,
        response_model: type[TModel],
        temperature: float = 0.0,
    ) -> LLMCallResult[TModel]:
        self.calls += 1
        self.prompts.append(prompt)
        data = self._responses[min(self.calls - 1, len(self._responses) - 1)]
        assert isinstance(data, response_model)
        return LLMCallResult(
            data=data,
            latency_ms=5,
            token_usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
        )


def _make_pdf(path: Path, lines: list[str]) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 70
    for line in lines:
        page.insert_text((50, y), line, fontsize=11)
        y += 20
    doc.save(str(path))
    doc.close()
    return path.read_bytes()


# ---------------- T3-01: reject 必须保持 REJECTED，严禁污染已核准视图与摘要 ----------------


@pytest.mark.asyncio
async def test_t3_01_rejected_blank_contract_excluded_from_approved_view_and_summary(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """空白合同全部 reject 后：台账 REJECTED、不进已核准视图、无台账摘要，正文可检索。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        gemini_api_key="test-key",
    )
    emb = _DeterministicEmbedder()
    rr = _StubReranker()
    # 模拟空白合同仅抽到示范文本编号，缺少全部必填主体/金额/日期
    from app.schemas.extraction import LLMContractExtractionOutput

    llm = _ScriptedLLM(
        [
            LLMContractExtractionOutput(
                fields=[
                    LLMExtractedField(
                        raw_key="contract_no",
                        raw_value="SDF-2025-0002",
                        evidence_quote="Template No: SDF-2025-0002",
                        source_chunk_index=0,
                    )
                ]
            )
        ]
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        llm_client=llm,
        embedding_provider=emb,
        rerank_provider=rr,
        enable_extraction=True,
        enable_indexing=True,
    )
    pdf_bytes = _make_pdf(
        tmp_path / "blank_template.pdf",
        [
            "Template No: SDF-2025-0002",
            "Article 29 Buyer Information Confidentiality Clause.",
        ],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/documents/upload",
            files={"file": ("blank_template.pdf", pdf_bytes, "application/pdf")},
            data={"doc_category": "contract"},
        )
        assert up.status_code == 202
        doc_id = uuid.UUID(up.json()["doc_id"])

        revs = (await client.get("/api/v1/reviews", params={"doc_id": str(doc_id)})).json()["items"]
        assert len(revs) >= 4
        for item in revs:
            r = await client.post(
                f"/api/v1/reviews/{item['id']}/reject",
                json={"operator": "auditor", "reviewer_note": "blank template"},
            )
            assert r.status_code == 200

        doc_after = (await client.get(f"/api/v1/documents/{doc_id}")).json()
        assert doc_after["status"] == "INDEXED"

    async with db_manager.session_factory() as session:
        ledger = (
            await session.execute(
                select(ContractLedger).where(ContractLedger.source_doc_id == doc_id)
            )
        ).scalar_one()
        assert ledger.review_status == "REJECTED"

        approved_cnt = (
            await session.execute(text("SELECT COUNT(*) FROM v_approved_contracts"))
        ).scalar_one()
        assert approved_cnt == 0

        summary_cnt = (
            await session.execute(
                select(DocumentChunk).where(
                    DocumentChunk.doc_id == doc_id,
                    DocumentChunk.chunk_type == "structured_summary",
                )
            )
        ).scalars().all()
        assert len(summary_cnt) == 0

    # 正文切片仍已建索引并可检索
    bm25_cnt = await app.state.index_manager.bm25_index.count()
    chroma_cnt = await app.state.index_manager.chroma_count()
    assert bm25_cnt >= 1
    assert chroma_cnt == bm25_cnt


@pytest.mark.asyncio
async def test_t3_01_mixed_resolve_and_reject_on_same_record_stays_rejected(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """同一台账记录存在 1 条 RESOLVED + 1 条 REJECTED 时，不得晋升为 MANUALLY_APPROVED。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    doc_id = uuid.uuid4()
    rec_id = uuid.uuid4()
    r1_id = uuid.uuid4()
    r2_id = uuid.uuid4()

    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="mixed_fin.pdf",
                file_type="pdf",
                file_hash="a" * 64,
                doc_category="financial_report",
                file_size_bytes=1024,
                page_count=1,
                is_scanned=False,
                status="NEEDS_REVIEW",
                storage_path=str(tmp_path / "mixed_fin.pdf"),
            )
        )
        session.add(
            FinancialMetricsLedger(
                id=rec_id,
                source_doc_id=doc_id,
                entity_name="测试公司",
                fiscal_period="2024-FY",
                metric_name="营业收入",
                metric_value=Decimal("1000.0000"),
                metric_unit="CNY",
                review_status="PENDING_REVIEW",
                field_evidence={},
            )
        )
        session.add_all(
            [
                ReviewQueueItem(
                    id=r1_id,
                    doc_id=doc_id,
                    target_table="financial_metrics_ledger",
                    record_id=rec_id,
                    field_name="fiscal_period",
                    extracted_value="2024-FY",
                    raw_value="2024年",
                    trigger_tier="TIER2_GROUNDING",
                    trigger_reason="test1",
                    status="OPEN",
                ),
                ReviewQueueItem(
                    id=r2_id,
                    doc_id=doc_id,
                    target_table="financial_metrics_ledger",
                    record_id=rec_id,
                    field_name="metric_value",
                    extracted_value="1000.0000",
                    raw_value="1000",
                    trigger_tier="TIER3_OCR_OR_CONSISTENCY",
                    trigger_reason="test2",
                    status="OPEN",
                ),
            ]
        )

    svc = ReviewService(settings=settings)
    async with db_manager.session_factory() as session:
        res1 = await svc.resolve_review(
            session,
            r1_id,
            ReviewResolveRequest(resolved_value="2024-FY", operator="op1"),
        )
        assert res1.remaining_open_reviews == 1

        res2 = await svc.reject_review(
            session,
            r2_id,
            ReviewRejectRequest(operator="op1", reviewer_note="数值作废"),
        )
        assert res2.remaining_open_reviews == 0
        assert res2.ledger_review_status == "REJECTED"
        assert res2.document_status == "EXTRACTED"

        approved_cnt = (
            await session.execute(text("SELECT COUNT(*) FROM v_approved_financial_metrics"))
        ).scalar_one()
        assert approved_cnt == 0


# ---------------- T3-02: 电子表不因封面图触发双采样；真 OCR 财报双采样可精确对齐 ----------------


@pytest.mark.asyncio
async def test_t3_02_cover_page_ocr_does_not_force_dual_sample_on_electronic_tables() -> None:
    """电子年报仅 P1 封面图走 ocr_block、P9 财务主表为 table 块时，不触发无意义双采样。"""
    chunks = [
        ChunkSourceRef(
            chunk_index=0,
            chunk_type="ocr_block",
            section_title="封面",
            content="2024 年度报告 示例集团股份有限公司",
            page_num=1,
            bbox=[],
        ),
        ChunkSourceRef(
            chunk_index=1,
            chunk_type="table",
            section_title="六、主要会计数据和财务指标",
            content="| 项目 | 2024年 |\n| --- | --- |\n| 营业收入（千元） | 407,149,600 |",
            page_num=9,
            bbox=[],
        ),
    ]
    first_out = LLMReportExtractionOutput(
        metrics=[
            LLMFinancialMetricRecord(
                fields=[
                    LLMExtractedField(
                        raw_key="entity_name",
                        raw_value="示例集团股份有限公司",
                        evidence_quote="示例集团股份有限公司",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="fiscal_period",
                        raw_value="2024年",
                        evidence_quote="2024年",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="metric_name",
                        raw_value="营业收入",
                        evidence_quote="营业收入（千元）",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="metric_value",
                        raw_value="407,149,600",
                        evidence_quote="407,149,600",
                        source_chunk_index=1,
                    ),
                    LLMExtractedField(
                        raw_key="metric_unit",
                        raw_value="千元",
                        evidence_quote="营业收入（千元）",
                        source_chunk_index=1,
                    ),
                ]
            )
        ]
    )
    llm = _ScriptedLLM([first_out])
    extractor = StructuredExtractor(llm, settings=Settings(_env_file=None))
    res = await extractor.extract_document(
        doc_category="financial_report",
        chunks=chunks,
        is_scanned=True,  # 因 P1 封面图导致文档级 is_scanned=True
        dual_sample_fields=["metric_value", "metric_unit", "fiscal_period"],
    )
    assert llm.calls == 1
    assert res.dual_sample_triggered is False
    assert all(not f.dual_sampled for f in res.records[0].fields)


@pytest.mark.asyncio
async def test_t3_02_ocr_financial_table_triggers_dual_sample_and_aligns_keys() -> None:
    """来自 ocr_block 的财报指标触发双采样，并兼容 2024年/年度 与带括号单位指标名对齐。"""
    chunks = [
        ChunkSourceRef(
            chunk_index=0,
            chunk_type="ocr_block",
            section_title="主要财务指标",
            content="示例公司 2024年 营业收入（千元） 284,420,059 归母净利润 10,170,427",
            page_num=5,
            bbox=[],
        )
    ]
    first_out = LLMReportExtractionOutput(
        metrics=[
            LLMFinancialMetricRecord(
                fields=[
                    LLMExtractedField(
                        raw_key="entity_name",
                        raw_value="示例公司",
                        evidence_quote="示例公司",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="fiscal_period",
                        raw_value="2024年",
                        evidence_quote="2024年",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_name",
                        raw_value="营业收入",
                        evidence_quote="营业收入（千元）",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_value",
                        raw_value="284,420,059",
                        evidence_quote="284,420,059",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_unit",
                        raw_value="千元",
                        evidence_quote="千元",
                        source_chunk_index=0,
                    ),
                ]
            )
        ]
    )
    # 二次采样带括号单位与同义期间（2024年度），应精确对齐而非返回 None
    second_out = LLMReportExtractionOutput(
        metrics=[
            LLMFinancialMetricRecord(
                fields=[
                    LLMExtractedField(
                        raw_key="entity_name",
                        raw_value="示例公司",
                        evidence_quote="示例公司",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="fiscal_period",
                        raw_value="2024年度",
                        evidence_quote="2024年",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_name",
                        raw_value="营业收入（千元）",
                        evidence_quote="营业收入（千元）",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_value",
                        raw_value="284,420,059",
                        evidence_quote="284,420,059",
                        source_chunk_index=0,
                    ),
                    LLMExtractedField(
                        raw_key="metric_unit",
                        raw_value="千元",
                        evidence_quote="千元",
                        source_chunk_index=0,
                    ),
                ]
            )
        ]
    )
    llm = _ScriptedLLM([first_out, second_out])
    extractor = StructuredExtractor(llm, settings=Settings(_env_file=None))
    res = await extractor.extract_document(
        doc_category="financial_report",
        chunks=chunks,
        is_scanned=True,
        dual_sample_fields=["metric_value", "metric_unit", "fiscal_period"],
    )
    assert llm.calls == 2
    assert res.dual_sample_triggered is True
    assert "必须同时完整输出 `entity_name`、`metric_name` 与 `fiscal_period`" in llm.prompts[1]
    by_key = {f.raw_key: f for f in res.records[0].fields}
    assert by_key["metric_value"].dual_sampled is True
    assert by_key["metric_value"].second_sample_value == "284,420,059"
    assert by_key["fiscal_period"].second_sample_value == "2024年度"


# ---------------- T3-03: 默认 30MB 上限 + NEEDS_REVIEW 正文可检索且启动对账一致 ----------------


def test_t3_03_default_upload_limit_accepts_11mb_scanned_pdf() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.max_upload_size_bytes == 30 * 1024 * 1024
    pdf_11mb = b"%PDF-1.7\n" + b"0" * (11 * 1024 * 1024)
    validated = validate_upload_bytes(
        "large_scanned_contract.pdf",
        pdf_11mb,
        max_size_bytes=cfg.max_upload_size_bytes,
    )
    assert validated.file_size_bytes == len(pdf_11mb)


@pytest.mark.asyncio
async def test_t3_03_needs_review_body_indexed_and_reconciled_across_restart(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """NEEDS_REVIEW 建纯正文索引（无摘要、不入视图），重启对账一致且 FAILED 仍禁索引。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    emb = _DeterministicEmbedder()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    nr_doc_id = uuid.uuid4()
    failed_doc_id = uuid.uuid4()

    async with db_manager.session_factory() as session, session.begin():
        session.add_all(
            [
                Document(
                    id=nr_doc_id,
                    file_name="nr_contract.pdf",
                    file_type="pdf",
                    file_hash="b" * 64,
                    doc_category="contract",
                    file_size_bytes=2048,
                    page_count=1,
                    is_scanned=False,
                    status="NEEDS_REVIEW",
                    storage_path=str(tmp_path / "nr_contract.pdf"),
                ),
                Document(
                    id=failed_doc_id,
                    file_name="failed_doc.pdf",
                    file_type="pdf",
                    file_hash="c" * 64,
                    doc_category="contract",
                    file_size_bytes=1024,
                    page_count=1,
                    is_scanned=False,
                    status="FAILED",
                    storage_path=str(tmp_path / "failed_doc.pdf"),
                ),
            ]
        )
        await session.flush()
        session.add(
            DocumentChunk(
                doc_id=nr_doc_id,
                chunk_index=0,
                section_title="第一条",
                chunk_type="text",
                context_prefix="[文件: nr_contract.pdf | 章节: 第一条 | 页码: P1]",
                content="本合同约定质保期为二十四个月，交付后十个工作日验收。",
                page_num=1,
                bbox=[],
            )
        )
        session.add(
            ContractLedger(
                source_doc_id=nr_doc_id,
                contract_no="HT-NR-01",
                contract_name="待复核合同",
                contract_amount=Decimal("500000.00"),
                review_status="PENDING_REVIEW",
                field_evidence={},
            )
        )

    # 1. NEEDS_REVIEW 允许建纯正文索引，不生成 structured_summary 且不改写状态为 INDEXED
    res = await idx_mgr.index_document(nr_doc_id)
    assert res.status == "NEEDS_REVIEW"
    assert res.indexed_chunks == 1
    assert res.has_structured_summary is False
    assert await idx_mgr.bm25_index.count() == 1
    assert await idx_mgr.chroma_count() == 1

    # 2. 模拟服务重启：新 IndexManager 启动对账应保留该 NEEDS_REVIEW 正文向量并重建 BM25
    restarted = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    report = await restarted.reconcile_on_startup()
    assert report.removed_ghost_vectors == 0
    assert report.missing_vectors_detected == 0
    assert report.pg_indexed_chunks == 1
    assert report.chroma_count_after == 1
    assert report.bm25_loaded_chunks == 1

    # 3. FAILED 文档依然严禁建索引（409 Conflict）
    from app.errors import ConflictError

    with pytest.raises(ConflictError):
        await restarted.index_document(failed_doc_id)
