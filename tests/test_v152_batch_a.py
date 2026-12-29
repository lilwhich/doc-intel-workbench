from __future__ import annotations

import hashlib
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
    QueryTrace,
    ReviewQueueItem,
)
from app.db.session import DatabaseManager
from app.errors import RetrievalError
from app.main import create_app
from app.schemas.extraction import TokenUsage
from app.services.agent.llm_tools_client import AgentTurnResponse, ToolCallRequest
from app.services.ingestion.ocr_router import StubOCRProvider
from app.services.ingestion.pdf_parser import compute_document_is_scanned, parse_pdf
from app.services.retrieval.clients import EmbeddingResult
from app.services.retrieval.index_manager import IndexManager
from app.services.retrieval.pii_masker import StreamingPIIMasker, mask_pii
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub
from tests.test_refusal_and_sse import StubChatClient, _parse_sse_stream


class _CountingEmbeddingProvider:
    """可统计调用次数与入参条数、并可按需注入 429 异常的 Embedding Mock。"""

    def __init__(self, *, fail_429: bool = False) -> None:
        self.fail_429 = fail_429
        self.calls: list[list[str]] = []

    def reset_counts(self) -> None:
        self.calls.clear()

    async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
        self.calls.append(list(texts))
        if self.fail_429:
            raise RetrievalError("Embedding API HTTP 429: rate limit exceeded")
        vecs: list[list[float]] = []
        for idx, t in enumerate(texts):
            h = sum(ord(ch) for ch in t) + idx
            vecs.append(
                [
                    float((h % 89) + 1) / 100.0,
                    float(((h * 3) % 89) + 1) / 100.0,
                    0.5,
                    0.25,
                ]
            )
        return EmbeddingResult(vectors=vecs, latency_ms=1)


class _ScriptedToolClient:
    def __init__(self, turns: list[AgentTurnResponse]) -> None:
        self._turns = list(turns)
        self._idx = 0

    async def generate_turn(
        self,
        *,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        system_instruction: str,
        temperature: float = 0.0,
    ) -> AgentTurnResponse:
        turn = self._turns[min(self._idx, len(self._turns) - 1)]
        self._idx += 1
        return turn


def _make_mixed_ratio_pdf(path: Path, *, total_pages: int, scanned_pages: set[int]) -> Path:
    doc = fitz.open()
    for pno in range(1, total_pages + 1):
        page = doc.new_page(width=595, height=842)
        if pno in scanned_pages:
            # 插入整页光栅图模拟扫描页（无电子文字层）
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 120, 160), False)
            pix.clear_with(245)
            page.insert_image(fitz.Rect(20, 20, 575, 822), pixmap=pix)
        else:
            page.insert_text(
                (50, 100),
                (
                    f"Page {pno}: Electronic annual report section content with sufficient "
                    "characters to exceed scanned threshold reliably."
                ),
                fontsize=11,
            )
    doc.save(str(path))
    doc.close()
    return path


# ==============================================================================
# 模块一（T4-12）：Chunk 级增量热同步 & is_scanned OCR 页占比判定
# ==============================================================================


@pytest.mark.asyncio
async def test_t4_12_resolve_hotsync_embeds_only_single_summary_for_50_body_chunks(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """50 个正文切片的文档经 HITL resolve 热同步：Embedding 仅调用 1 次且正文向量零改动。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
        embedding_batch_size=10,
    )
    emb = _CountingEmbeddingProvider()
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=emb,
        rerank_provider=KeywordRerankStub(),
        chat_client=StubChatClient(),
        enable_extraction=False,
        enable_indexing=True,
    )
    idx_mgr: IndexManager = app.state.index_manager

    doc_id = uuid.uuid4()
    ledger_id = uuid.uuid4()
    review_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="large_contract_50chunks.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="contract",
                file_size_bytes=4096,
                page_count=50,
                is_scanned=False,
                status="NEEDS_REVIEW",
                storage_path=str(tmp_path / "uploads" / f"{doc_id}.pdf"),
            )
        )
        await session.flush()
        for i in range(50):
            session.add(
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=i,
                    section_title=f"第{i + 1}条",
                    chunk_type="text",
                    context_prefix=(
                        f"[文件: large_contract_50chunks.pdf | "
                        f"章节: 第{i + 1}条 | 页码: P{i + 1}]"
                    ),
                    content=f"合同第 {i + 1} 条正文约定：乙方应按季度提供合规审计报告。",
                    page_num=i + 1,
                    bbox=[],
                )
            )
        session.add(
            ContractLedger(
                id=ledger_id,
                source_doc_id=doc_id,
                contract_no="HT-2026-BIG50",
                contract_name="大型服务协议",
                party_a="示例甲方",
                party_b="示例乙方",
                contract_amount=None,
                currency="CNY",
                review_status="PENDING_REVIEW",
                field_evidence={},
            )
        )
        session.add(
            ReviewQueueItem(
                id=review_id,
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=ledger_id,
                field_name="contract_amount",
                extracted_value=None,
                raw_value="待核对",
                trigger_tier="TIER1_RULE",
                trigger_reason="金额缺失",
                status="OPEN",
            )
        )

    # 先为 NEEDS_REVIEW 文档建立纯正文索引（50 块）
    init_res = await idx_mgr.index_document(doc_id)
    assert init_res.status == "NEEDS_REVIEW"
    assert init_res.indexed_chunks == 50
    assert init_res.has_structured_summary is False

    # 快照记录 50 个正文向量 ID 与 embedding 数值，验证热同步后零改动
    def _snapshot_body_vectors() -> dict[str, list[float]]:
        col = idx_mgr._get_collection()
        got = col.get(where={"doc_id": str(doc_id)}, include=["embeddings", "metadatas"])
        return {
            str(cid): [float(x) for x in vec]
            for cid, vec in zip(got["ids"], got["embeddings"], strict=True)
        }

    body_before = _snapshot_body_vectors()
    assert len(body_before) == 50

    # 清零计数后触发人工复核 resolve -> 走增量热同步
    emb.reset_counts()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            f"/api/v1/reviews/{review_id}/resolve",
            json={
                "resolved_value": "9,880,000.00",
                "reviewer_note": "核对原件金额为 988 万元",
                "operator": "auditor_li",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["document_status"] == "INDEXED"
        assert resp.json()["audit_log"]["vector_synced"] is True

    # 核心断言：Embedding API 严格只调用 1 次，且仅嵌入 1 条 structured_summary
    assert len(emb.calls) == 1
    assert len(emb.calls[0]) == 1
    assert "9880000.00" in emb.calls[0][0]
    assert "结构化合同台账摘要" in emb.calls[0][0]

    # 校验 50 条正文向量丝毫未改 + 新增 1 条 structured_summary（总计 51）
    all_after = _snapshot_body_vectors()
    assert len(all_after) == 51
    for cid, old_vec in body_before.items():
        assert cid in all_after
        assert all_after[cid] == pytest.approx(old_vec)

    assert await idx_mgr.chroma_count() == 51
    assert await idx_mgr.bm25_index.count() == 51
    ret = await app.state.hybrid_retriever.retrieve("9880000.00 合同台账摘要")
    assert any(
        ev.chunk_type == "structured_summary" and "9880000.00" in ev.content
        for ev in ret.evidences
    )


@pytest.mark.asyncio
async def test_t4_12_summary_embedding_429_preserves_body_and_old_summary_and_audit_false(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """向摘要 Embedding 注入 429 异常时，原有正文与旧摘要向量绝不被删，vector_synced 保持 False。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    emb = _CountingEmbeddingProvider()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )

    doc_id = uuid.uuid4()
    ledger_id = uuid.uuid4()
    review_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="indexed_contract.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="contract",
                file_size_bytes=2048,
                page_count=2,
                is_scanned=False,
                status="EXTRACTED",
                storage_path=str(tmp_path / "uploads" / f"{doc_id}.pdf"),
            )
        )
        await session.flush()
        session.add_all(
            [
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=0,
                    section_title="第一条",
                    chunk_type="text",
                    context_prefix="[文件: indexed_contract.pdf | 章节: 第一条 | 页码: P1]",
                    content="正文第一条约定原金额为 100 万元。",
                    page_num=1,
                    bbox=[],
                ),
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=1,
                    section_title="第二条",
                    chunk_type="text",
                    context_prefix="[文件: indexed_contract.pdf | 章节: 第二条 | 页码: P2]",
                    content="正文第二条约定付款周期为三十日。",
                    page_num=2,
                    bbox=[],
                ),
            ]
        )
        session.add(
            ContractLedger(
                id=ledger_id,
                source_doc_id=doc_id,
                contract_no="HT-2026-OLD1",
                contract_name="旧版合同",
                party_a="甲方",
                party_b="乙方",
                contract_amount=Decimal("1000000.00"),
                currency="CNY",
                review_status="AUTO_APPROVED",
                field_evidence={},
            )
        )
        session.add(
            ReviewQueueItem(
                id=review_id,
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=ledger_id,
                field_name="contract_amount",
                extracted_value="1000000.00",
                raw_value="1000000.00",
                trigger_tier="TIER1_RULE",
                trigger_reason="复核测试",
                status="RESOLVED",
            )
        )

    # 先全量建索引（2 正文 + 1 旧摘要 = 3）
    first_res = await idx_mgr.index_document(doc_id)
    assert first_res.indexed_chunks == 3
    assert first_res.has_structured_summary is True
    assert await idx_mgr.chroma_count() == 3
    assert await idx_mgr.bm25_index.count() == 3

    # 新增一条待同步审计并将台账金额更新为新值，随后向 Embedding 注入 429
    async with db_manager.session_factory() as session, session.begin():
        ledger = (
            await session.execute(select(ContractLedger).where(ContractLedger.id == ledger_id))
        ).scalar_one()
        ledger.contract_amount = Decimal("2500000.00")
        audit = AuditLog(
            review_id=review_id,
            doc_id=doc_id,
            target_table="contract_ledger",
            record_id=ledger_id,
            field_name="contract_amount",
            before_value="1000000.00",
            after_value="2500000.00",
            operator="auditor",
            vector_synced=False,
        )
        session.add(audit)
        await session.flush()
        audit_id = audit.id

    emb.reset_counts()
    emb.fail_429 = True
    with pytest.raises(RetrievalError, match="429"):
        await idx_mgr.sync_structured_summary(doc_id, audit_log_ids=[audit_id])

    # 断言：仅尝试调用 1 次摘要 Embedding；原有 2 正文 + 1 旧摘要全数健在；vector_synced 保持 False
    assert len(emb.calls) == 1
    assert len(emb.calls[0]) == 1
    assert await idx_mgr.chroma_count() == 3
    assert await idx_mgr.bm25_index.count() == 3
    bm25_records = await idx_mgr.bm25_index.get_records_map(doc_ids={doc_id})
    old_summaries = [r for r in bm25_records.values() if r.chunk_type == "structured_summary"]
    assert len(old_summaries) == 1
    assert "1000000.00" in old_summaries[0].content

    async with db_manager.session_factory() as session:
        audit_after = (
            await session.execute(select(AuditLog).where(AuditLog.id == audit_id))
        ).scalar_one()
        assert audit_after.vector_synced is False


@pytest.mark.asyncio
async def test_t4_12_reject_hotsync_keeps_t3_01_behavior_with_zero_embedding_calls(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """/reject 保持 T3-01 行为：无 structured_summary、台账 REJECTED、0 次 Embedding。"""
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    emb = _CountingEmbeddingProvider()
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=emb,
        rerank_provider=KeywordRerankStub(),
        chat_client=StubChatClient(),
        enable_extraction=False,
        enable_indexing=True,
    )
    idx_mgr: IndexManager = app.state.index_manager

    doc_id = uuid.uuid4()
    ledger_id = uuid.uuid4()
    review_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="blank_reject_contract.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="contract",
                file_size_bytes=1024,
                page_count=1,
                is_scanned=False,
                status="NEEDS_REVIEW",
                storage_path=str(tmp_path / "uploads" / f"{doc_id}.pdf"),
            )
        )
        await session.flush()
        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=0,
                section_title="第一条",
                chunk_type="text",
                context_prefix="[文件: blank_reject_contract.pdf | 章节: 第一条 | 页码: P1]",
                content="本合同范本为未签约示范文本。",
                page_num=1,
                bbox=[],
            )
        )
        session.add(
            ContractLedger(
                id=ledger_id,
                source_doc_id=doc_id,
                contract_no="DEMO-001",
                contract_name="空白范本",
                review_status="PENDING_REVIEW",
                field_evidence={},
            )
        )
        session.add(
            ReviewQueueItem(
                id=review_id,
                doc_id=doc_id,
                target_table="contract_ledger",
                record_id=ledger_id,
                field_name="contract_amount",
                extracted_value=None,
                raw_value=None,
                trigger_tier="TIER1_RULE",
                trigger_reason="缺少必填字段",
                status="OPEN",
            )
        )

    await idx_mgr.index_document(doc_id)
    emb.reset_counts()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            f"/api/v1/reviews/{review_id}/reject",
            json={"operator": "auditor_li", "reviewer_note": "空白模板驳回"},
        )
        assert resp.status_code == 200
        assert resp.json()["ledger_review_status"] == "REJECTED"
        assert resp.json()["document_status"] == "INDEXED"

    # 驳回后无已核准摘要，增量热同步无需调用 Embedding API（0 次）且保留正文索引
    assert len(emb.calls) == 0
    assert await idx_mgr.chroma_count() == 1
    assert await idx_mgr.bm25_index.count() == 1
    async with db_manager.session_factory() as session:
        summaries = (
            await session.execute(
                select(DocumentChunk).where(
                    DocumentChunk.doc_id == doc_id,
                    DocumentChunk.chunk_type == "structured_summary",
                )
            )
        ).scalars().all()
        assert summaries == []


def test_t4_12_is_scanned_ratio_threshold_unit() -> None:
    assert compute_document_is_scanned(total_pages=362, ocr_pages=1) is False
    assert compute_document_is_scanned(total_pages=10, ocr_pages=4) is True
    assert compute_document_is_scanned(total_pages=20, ocr_pages=3) is True
    assert compute_document_is_scanned(total_pages=50, ocr_pages=3) is False
    assert compute_document_is_scanned(total_pages=2, ocr_pages=1) is True
    assert compute_document_is_scanned(total_pages=10, ocr_pages=0) is False
    assert compute_document_is_scanned(total_pages=0, ocr_pages=0) is False


@pytest.mark.asyncio
async def test_t4_12_parse_pdf_cover_only_ocr_marks_is_scanned_false(tmp_path: Path) -> None:
    """10 页电子 PDF 仅封面 P1 走 OCR 时 is_scanned=False；4 页走 OCR 时 is_scanned=True。"""
    cover_only = _make_mixed_ratio_pdf(
        tmp_path / "cover_only_10p.pdf", total_pages=10, scanned_pages={1}
    )
    ocr1 = StubOCRProvider(page_texts={1: "2024 年度报告封面"})
    parsed1 = await parse_pdf(cover_only, ocr_provider=ocr1)
    assert parsed1.page_count == 10
    assert ocr1.called_pages == [1]
    assert parsed1.is_scanned is False

    mostly_scanned = _make_mixed_ratio_pdf(
        tmp_path / "four_scanned_10p.pdf", total_pages=10, scanned_pages={1, 2, 3, 4}
    )
    ocr2 = StubOCRProvider(
        page_texts={1: "扫1", 2: "扫2", 3: "扫3", 4: "扫4"}
    )
    parsed2 = await parse_pdf(mostly_scanned, ocr_provider=ocr2)
    assert parsed2.page_count == 10
    assert sorted(ocr2.called_pages) == [1, 2, 3, 4]
    assert parsed2.is_scanned is True


# ==============================================================================
# 模块二（T4-04）：问答输出层上下文感知 PII 脱敏中间件与 SSE 防泄漏
# ==============================================================================


def test_t4_04_pii_masker_positive_bank_phone_id_card() -> None:
    sample = (
        "甲方开户银行：中国建设银行苏州支行，账号：32250199763600001234；\n"
        "乙方收款账户：**6222 0210 0100 1234 5678**，"
        "開戶行：招商銀行，賬號：6225-8812-3456-7890；\n"
        "联系人张三，联系电话：13812345678，Mobile: 139-8765-4321；\n"
        "法定代表人身份证号：11010119900101123X，另一证件号：320509198812314567。"
    )
    res = mask_pii(sample, enabled=True)

    assert "32250199763600001234" not in res.text
    assert "****1234" in res.text
    assert "6222 0210 0100 1234 5678" not in res.text
    assert "****5678" in res.text
    assert "6225-8812-3456-7890" not in res.text
    assert "****7890" in res.text
    assert "13812345678" not in res.text
    assert "*******5678" in res.text
    assert "139-8765-4321" not in res.text
    assert "*******4321" in res.text
    assert "11010119900101123X" not in res.text
    assert "**************123X" in res.text
    assert "320509198812314567" not in res.text
    assert "**************4567" in res.text

    assert res.redacted_count == 7
    assert res.counts_by_type == {"bank_account": 3, "phone": 2, "id_card": 2}


def test_t4_04_pii_masker_zero_false_positives_and_toggle() -> None:
    safe_text = (
        "合同编号：JSZC-320509-202401011234，项目编号：HT-2026-000123456789；\n"
        "户名：苏州新华物业有限公司，统一社会信用代码：913205091234567890，"
        "另一公司信用代码：91510100MA61234567，开户行：中国银行；\n"
        "2024年12月31日总资产为 178,886,253,000.00 元，营业收入 337488000000.0000 元，"
        "年度预算 121298800000元，有效期 2024-01-01 至 2026-12-31；\n"
        "无锚词纯数字编号 9876543210987654 也不应被误杀。"
    )
    res = mask_pii(safe_text, enabled=True)
    assert res.text == safe_text
    assert res.redacted_count == 0
    assert res.counts_by_type == {}

    # 开关关闭时原文透传
    raw_sensitive = "开户行：工行，账号：62220210010012345678，手机号：13812345678"
    disabled = mask_pii(raw_sensitive, enabled=False)
    assert disabled.text == raw_sensitive
    assert disabled.redacted_count == 0


def test_t4_04_streaming_pii_masker_across_arbitrary_splits() -> None:
    """跨分片切割银行账号、后置锚词与拆包小数金额：零明文泄漏且小数金额不误伤。"""
    chunks = [
        "甲方开户行：工行，账",
        "号：6222",
        "0210 0100 ",
        "1234 5678，金额 ",
        "178886253000",
        ".",
        "00 元；后置锚词测试 ",
        "32250199763600009999",
        "（乙方收款",
        "账户）。",
    ]
    masker = StreamingPIIMasker(enabled=True)
    emitted: list[str] = []
    for piece in chunks:
        out = masker.feed(piece)
        if out:
            emitted.append(out)
    tail = masker.finish()
    if tail:
        emitted.append(tail)

    # 任何单帧及全量拼接均不得包含明文银行账号
    for frame in emitted:
        assert "62220210" not in frame
        assert "6222 0210" not in frame
        assert "32250199763600009999" not in frame

    joined = "".join(emitted)
    assert "6222" not in joined
    assert "32250199763600009999" not in joined
    assert "****5678" in joined
    assert "****9999" in joined
    assert "178886253000.00 元" in joined
    assert masker.redacted_count == 2
    assert masker.counts_by_type == {"bank_account": 2}


@pytest.mark.asyncio
async def test_t4_04_sync_and_sse_chat_mask_pii_after_citation_verification(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """端到端校验：CitationVerifier 先核验通过，随后脱敏输出与 trace；SSE 全程 0 明文账号。"""
    bank_a = "32250199763600001234"
    bank_b = "62220210010098765432"
    phone = "13812345678"

    chat_stub = StubChatClient(
        chunks=[
            "甲方开户行建设银行账号为 ",
            bank_a[:8],
            bank_a[8:],
            "，乙方收款账户工商银行账号为 ",
            bank_b[:10],
            bank_b[10:],
            "，联系人电话 ",
            phone[:5],
            phone[5:],
            " [C1]。",
        ]
    )
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_min_rerank_score=0.35,
        rag_min_citation_fuzzy=0.55,
        pii_masking_enabled=True,
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.90),
        chat_client=chat_stub,
        enable_extraction=False,
        enable_indexing=True,
    )

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="xinhua_property_contract.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
                doc_category="contract",
                file_size_bytes=2048,
                page_count=26,
                status="EXTRACTED",
                storage_path=f"/tmp/{doc_id}.pdf",
            )
        )
        await session.flush()
        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=0,
                section_title="付款账户信息",
                chunk_type="text",
                context_prefix=(
                    "[文件: xinhua_property_contract.pdf | 章节: 付款账户信息 | 页码: P26]"
                ),
                content=(
                    f"甲方开户行：建设银行，账号：{bank_a}；"
                    f"乙方收款账户：工商银行，账号：{bank_b}；联系人电话：{phone}。"
                ),
                page_num=26,
                bbox=[{"page": 26, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.4}],
            )
        )
    await app.state.index_manager.index_document(doc_id)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. 同步 JSON 接口：脱敏且不破坏引用核验通过率
        sync_resp = await client.post(
            "/api/v1/chat",
            json={"question": "请提供甲乙双方银行账号与联系人电话"},
        )
        assert sync_resp.status_code == 200
        body = sync_resp.json()
        assert body["verified_count"] == 1
        assert body["dropped_count"] == 0
        assert bank_a not in body["answer"]
        assert bank_b not in body["answer"]
        assert phone not in body["answer"]
        assert "****1234" in body["answer"]
        assert "****5432" in body["answer"]
        assert "*******5678" in body["answer"]
        assert bank_a not in json.dumps(body, ensure_ascii=False)
        assert bank_b not in json.dumps(body, ensure_ascii=False)
        assert phone not in json.dumps(body, ensure_ascii=False)

        # 2. SSE 流式接口：拼接全部 SSE 帧，全程 0 明文银行账号/手机号
        stream_resp = await client.post(
            "/api/v1/chat/stream",
            json={"question": "请提供甲乙双方银行账号与联系人电话"},
        )
        assert stream_resp.status_code == 200
        raw_sse = stream_resp.text
        assert bank_a not in raw_sse
        assert bank_b not in raw_sse
        assert phone not in raw_sse

        events = _parse_sse_stream(raw_sse)
        delta_text = "".join(e[1]["content"] for e in events if e[0] == "delta")
        assert "****1234" in delta_text
        assert "****5432" in delta_text
        assert "*******5678" in delta_text
        cit_ev = next(e[1] for e in events if e[0] == "citations")
        assert cit_ev["verified_count"] == 1
        assert cit_ev["dropped_count"] == 0

    # 3. 检查 query_traces：记录脱敏计数且不含任何明文 PII
    async with db_manager.session_factory() as session:
        traces = (await session.execute(select(QueryTrace))).scalars().all()
        assert len(traces) == 2
        for tr in traces:
            assert tr.citation_debug["pii_redacted_count"] == 3
            assert tr.citation_debug["pii_redacted_by_type"] == {
                "bank_account": 2,
                "phone": 1,
            }
            dumped = json.dumps(tr.citation_debug, ensure_ascii=False)
            assert bank_a not in dumped
            assert bank_b not in dumped
            assert phone not in dumped


@pytest.mark.asyncio
async def test_t4_04_agent_sse_masks_bank_account_in_answer_and_sql_results(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    """Agent 模式同步与流式出口均脱敏银行账号，不泄漏到 delta / citations / trace。"""
    secret_acct = "6228480012345678901"
    tool_client = _ScriptedToolClient(
        turns=[
            AgentTurnResponse(
                text="",
                function_calls=[
                    ToolCallRequest(
                        name="sql_query",
                        args={
                            "sql": "SELECT contract_no, payment_terms FROM contract_ledger",
                            "intent": "查询合同付款账户条款",
                        },
                    )
                ],
                raw_model_content={"role": "model", "parts": []},
                token_usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            ),
            AgentTurnResponse(
                text=f"合同 HT-PII-01 的乙方收款账户账号为 {secret_acct}。",
                function_calls=[],
                raw_model_content={"role": "model", "parts": []},
                token_usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            ),
        ]
    )
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        pii_masking_enabled=True,
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.90),
        tool_client=tool_client,
        enable_extraction=False,
        enable_indexing=True,
    )

    doc_id = uuid.uuid4()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="pii_agent_contract.pdf",
                file_type="pdf",
                file_hash=hashlib.sha256(str(doc_id).encode()).hexdigest(),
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
                contract_no="HT-PII-01",
                contract_name="物业服务合同",
                party_a="甲方",
                party_b="乙方",
                contract_amount=Decimal("500000.00"),
                currency="CNY",
                payment_terms=f"转账至开户行工行，账号：{secret_acct}",
                review_status="AUTO_APPROVED",
                field_evidence={},
            )
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        stream_resp = await client.post(
            "/api/v1/chat/stream",
            json={"question": "查询合同 HT-PII-01 的收款账号", "mode": "agent"},
        )
        assert stream_resp.status_code == 200
        assert secret_acct not in stream_resp.text
        events = _parse_sse_stream(stream_resp.text)
        delta_text = "".join(e[1]["content"] for e in events if e[0] == "delta")
        assert "****8901" in delta_text

    async with db_manager.session_factory() as session:
        tr = (await session.execute(select(QueryTrace))).scalar_one()
        assert tr.citation_debug["pii_redacted_count"] == 1
        assert tr.citation_debug["pii_redacted_by_type"] == {"bank_account": 1}
        assert secret_acct not in json.dumps(tr.sql_debug, ensure_ascii=False)
