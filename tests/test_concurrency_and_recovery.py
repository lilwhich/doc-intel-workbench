from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pymupdf as fitz
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import Document, DocumentChunk, QueryTrace
from app.db.session import DatabaseManager
from app.errors import RetrievalError
from app.main import create_app
from app.schemas.chat import ChatRequest
from app.services.ingestion import pdf_parser
from app.services.ingestion.ocr_router import OCRBlockResult, StubOCRProvider
from app.services.retrieval.clients import EmbeddingResult
from app.services.retrieval.hybrid_retriever import (
    HybridRetriever,
    detect_adaptive_recall_plan,
)
from app.services.retrieval.index_manager import (
    BM25ChunkRecord,
    BM25MemoryIndex,
    IndexManager,
    tokenize_for_bm25,
)
from tests.conftest import build_mixed_scanned_pdf
from tests.test_hybrid_retriever import (
    DeterministicEmbeddingStub,
    KeywordRerankStub,
    _seed_doc_with_chunks,
)
from tests.test_refusal_and_sse import StubChatClient


def _make_record(doc_id: uuid.UUID, idx: int, text: str) -> BM25ChunkRecord:
    return BM25ChunkRecord(
        chunk_id=uuid.uuid4(),
        doc_id=doc_id,
        file_name=f"doc_{idx}.pdf",
        doc_category="financial_report",
        chunk_type="text",
        page_num=idx + 1,
        section_title=f"章节{idx}",
        context_prefix=f"[文件: doc_{idx}.pdf | 章节: 章节{idx} | 页码: P{idx + 1}]",
        content=text,
        bbox=[],
        tokens=tokenize_for_bm25(text),
    )


class _BatchFaultEmbeddingStub:
    """支持在指定分批序号注入 429 限流异常的 Embedding 测试替身。"""

    def __init__(self, *, fail_on_call: int | None = None) -> None:
        self.fail_on_call = fail_on_call
        self.call_count = 0
        self.batch_sizes: list[int] = []

    async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
        self.call_count += 1
        self.batch_sizes.append(len(texts))
        if self.fail_on_call is not None and self.call_count == self.fail_on_call:
            raise RetrievalError("Embedding API HTTP 429 Too Many Requests")
        vectors = [[0.5, 0.5, 0.5, 0.5, 0.0, 0.0, 0.0, 0.0] for _ in texts]
        return EmbeddingResult(vectors=vectors, latency_ms=3, model="fault-stub")


class _AsyncRecordingOCRProvider:
    """异步 OCR 替身，用于验证工作线程中的扫描页能安全桥接回事件循环执行异步 OCR。"""

    def __init__(self) -> None:
        self.pages_called: list[int] = []

    async def recognize_page(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]:
        await asyncio.sleep(0.01)
        self.pages_called.append(page_num)
        return [
            OCRBlockResult(
                text=f"OCR recognized page {page_num} bytes={len(image_bytes)}",
                confidence=Decimal("0.96"),
            )
        ]


class _MultiMetricEmbeddingStub:
    """按财务口径与指标维度构造区分向量的确定性替身，同时记录调用批次。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
        self.calls.append(list(texts))
        vectors: list[list[float]] = []
        for text in texts:
            vec = [
                1.5 if "合并" in text else 0.05,
                1.5 if "母公司" in text else 0.05,
                1.2 if "货币资金" in text else 0.05,
                1.2 if "应收账款" in text else 0.05,
                1.2 if "存货" in text else 0.05,
                1.2 if "营业收入" in text else 0.05,
                1.0 if "资产负债表" in text else 0.05,
                0.2,
            ]
            norm = math.sqrt(sum(v * v for v in vec))
            vectors.append([v / norm for v in vec])
        return EmbeddingResult(vectors=vectors, latency_ms=4, model="multi-metric-stub")


# ---------------- 任务 1：异步防阻塞与 CoW BM25 无锁并发测试 ----------------


@pytest.mark.asyncio
async def test_cow_bm25_rebuild_does_not_block_concurrent_reads_or_health(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, monkeypatch
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.9),
        chat_client=StubChatClient(),
        enable_extraction=False,
        enable_indexing=False,
    )
    bm25: BM25MemoryIndex = app.state.index_manager.bm25_index

    doc_old = uuid.uuid4()
    doc_new = uuid.uuid4()
    await bm25.replace_all(
        [
            _make_record(doc_old, 0, "合并资产负债表 货币资金 230,736,071.85 元"),
            _make_record(doc_old, 1, "审计机构 永拓会计师事务所 标准无保留意见"),
            _make_record(doc_old, 2, "合同违约责任 延迟交付每日千分之五违约金"),
        ]
    )

    build_started = threading.Event()
    allow_finish = threading.Event()
    orig_build = bm25._build_snapshot

    def _slow_build_snapshot(records_map):
        build_started.set()
        allow_finish.wait(timeout=3.0)
        return orig_build(records_map)

    monkeypatch.setattr(bm25, "_build_snapshot", _slow_build_snapshot)

    rebuild_task = asyncio.create_task(
        bm25.upsert_doc_records(
            doc_new,
            [_make_record(doc_new, 3, "最新增量切片 分部间抵销 28,009,042.46 元")],
        )
    )
    # 等待后台工作线程真正进入快照构造阶段
    for _ in range(100):
        if build_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert build_started.is_set()

    # 重建期间，并发检索、count 与 /health 必须无锁快速返回旧快照数据，绝不被阻塞
    t0 = time.perf_counter()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        search_res, cnt_during, health_resp = await asyncio.gather(
            bm25.search("货币资金", top_k=5),
            bm25.count(),
            client.get("/health"),
        )
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert elapsed_ms < 500, f"Concurrent reads blocked during CoW rebuild: {elapsed_ms:.1f}ms"
    assert health_resp.status_code == 200
    assert cnt_during == 3
    assert len(search_res) >= 1
    assert "货币资金" in search_res[0][0].content
    assert not rebuild_task.done()

    # 放行后台快照构造，验证微秒级原子引用切换后立即可检索到新切片
    allow_finish.set()
    await rebuild_task

    assert await bm25.count() == 4
    new_hits = await bm25.search("分部间抵销", top_k=5)
    assert len(new_hits) == 1
    assert new_hits[0][0].doc_id == doc_new


@pytest.mark.asyncio
async def test_pdf_parsing_offloaded_off_event_loop_and_supports_async_ocr(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, monkeypatch
) -> None:
    pdf_path = tmp_path / "slow_parse.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text(
        (50, 80),
        "Annual report electronic text content for offload test.",
        fontsize=12,
    )
    doc.save(str(pdf_path))
    doc.close()

    started = threading.Event()
    orig_parse_page = pdf_parser._parse_electronic_page

    def _delayed_parse_page(*args, **kwargs):
        started.set()
        time.sleep(0.30)
        return orig_parse_page(*args, **kwargs)

    monkeypatch.setattr(pdf_parser, "_parse_electronic_page", _delayed_parse_page)

    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        upload_dir=tmp_path / "uploads",
        chroma_persist_dir=tmp_path / "chroma",
    )
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=0.9),
        chat_client=StubChatClient(),
        enable_extraction=False,
        enable_indexing=False,
    )

    parse_task = asyncio.create_task(
        pdf_parser.parse_pdf(pdf_path, ocr_provider=StubOCRProvider(), settings=settings)
    )
    for _ in range(100):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()

    # PDF 解析在线程中耗时 300ms 时，主事件循环 /health 仍能在远小于 300ms 内完成响应
    t0 = time.perf_counter()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r1 = await client.get("/health")
    health_ms = (time.perf_counter() - t0) * 1000
    assert r1.status_code == 200
    assert health_ms < 200, f"Event loop blocked by PDF parsing ({health_ms:.1f}ms)"

    parsed = await parse_task
    assert parsed.page_count == 1
    assert len(parsed.blocks) >= 1

    # 额外验证混合扫描 PDF 在工作线程中可安全回调异步 OCRProvider
    monkeypatch.setattr(pdf_parser, "_parse_electronic_page", orig_parse_page)
    mixed_pdf = build_mixed_scanned_pdf(tmp_path / "mixed_offload.pdf")
    ocr = _AsyncRecordingOCRProvider()
    parsed_mixed = await pdf_parser.parse_pdf(mixed_pdf, ocr_provider=ocr, settings=settings)
    assert parsed_mixed.is_scanned is True
    assert ocr.pages_called == [2]
    assert any(b.block_type == "ocr_block" and b.page_num == 2 for b in parsed_mixed.blocks)


# ---------------- 任务 2：分批建索引半失败回滚与启动崩溃自愈 ----------------


@pytest.mark.asyncio
async def test_mid_batch_embedding_429_rolls_back_ghost_vectors_and_marks_failed(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        embedding_batch_size=10,
    )
    fault_emb = _BatchFaultEmbeddingStub(fail_on_call=2)
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=fault_emb,
    )
    chunks = [
        (f"章节{i}", f"第 {i} 段大规模年报测试内容，营业收入明细。", i + 1)
        for i in range(25)
    ]
    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="large_25_chunks.pdf",
        doc_category="policy",
        status="EXTRACTED",
        chunks=chunks,
    )

    # 刻意预先在 ChromaDB 写入一条该 doc_id 的旧残留向量，验证失败时会主动清零
    def _seed_stale_vector() -> None:
        col = idx_mgr._get_collection()
        col.upsert(
            ids=[str(uuid.uuid4())],
            embeddings=[[0.5, 0.5, 0.5, 0.5, 0.0, 0.0, 0.0, 0.0]],
            documents=["stale residual vector"],
            metadatas=[{"doc_id": str(doc_id), "doc_category": "policy"}],
        )

    await asyncio.to_thread(_seed_stale_vector)
    assert await idx_mgr.chroma_count() == 1

    # 第 2/3 批抛出 HTTP 429 异常
    with pytest.raises(RetrievalError, match="429"):
        await idx_mgr.index_document(doc_id)

    # 必须零残余向量、零 BM25 词条，且 PG 状态置为 FAILED 并记录清晰原因
    assert await idx_mgr.chroma_count() == 0
    assert await idx_mgr.bm25_index.count() == 0

    async with db_manager.session_factory() as session:
        doc = (await session.execute(select(Document).where(Document.id == doc_id))).scalar_one()
        assert doc.status == "FAILED"
        assert doc.error_message is not None
        assert "429" in doc.error_message
        chunk_rows = (
            await session.execute(select(DocumentChunk).where(DocumentChunk.doc_id == doc_id))
        ).scalars().all()
        assert all(c.chroma_id is None for c in chunk_rows)


@pytest.mark.asyncio
async def test_startup_reconciliation_recovers_stuck_docs_and_purges_ghost_vectors(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub(fixed_score=0.90)

    # 1. 先正常索引 1 份健康文档（2 切片）
    pre_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    healthy_doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="healthy_policy.pdf",
        doc_category="policy",
        status="EXTRACTED",
        chunks=[
            ("差旅标准", "一线城市出差住宿标准为每晚 600 元。", 1),
            ("市内交通", "市内交通费按每天 80 元包干。", 2),
        ],
    )
    await pre_mgr.index_document(healthy_doc_id)
    assert await pre_mgr.chroma_count() == 2

    # 2. 注入崩溃遗留场景：卡死在 INDEXING / PARSING / EXTRACTING 的文档 + Chroma 幽灵向量
    stuck_indexing_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="crashed_indexing.pdf",
        doc_category="financial_report",
        status="INDEXING",
        chunks=[
            ("利润表", "崩溃残留幽灵营业收入 9,999,999.00 元。", 1),
            ("资产表", "崩溃残留幽灵货币资金 8,888,888.00 元。", 2),
        ],
    )
    stuck_parsing_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="crashed_parsing.pdf",
        doc_category="contract",
        status="PARSING",
        chunks=[],
    )
    stuck_extracting_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="crashed_extracting.pdf",
        doc_category="contract",
        status="EXTRACTING",
        chunks=[("合同金额", "抽取卡死残留合同金额 7,777,777.00 元。", 1)],
    )

    orphan_doc_id = uuid.uuid4()

    def _inject_ghost_vectors() -> None:
        col = pre_mgr._get_collection()
        vec = [0.5, 0.5, 0.5, 0.5, 0.0, 0.0, 0.0, 0.0]
        col.upsert(
            ids=[
                str(uuid.uuid4()),
                str(uuid.uuid4()),
                str(uuid.uuid4()),
                str(uuid.uuid4()),
            ],
            embeddings=[vec, vec, vec, vec],
            documents=[
                "幽灵向量1 崩溃残留",
                "幽灵向量2 崩溃残留",
                "幽灵向量3 抽取卡死",
                "幽灵向量4 孤儿文档",
            ],
            metadatas=[
                {"doc_id": str(stuck_indexing_id), "doc_category": "financial_report"},
                {"doc_id": str(stuck_indexing_id), "doc_category": "financial_report"},
                {"doc_id": str(stuck_extracting_id), "doc_category": "contract"},
                {"doc_id": str(orphan_doc_id), "doc_category": "other"},
            ],
        )

    await asyncio.to_thread(_inject_ghost_vectors)
    # 启动前 Chroma 有 2 条正常 + 4 条幽灵 = 6 条
    assert await pre_mgr.chroma_count() == 6

    # 3. 模拟服务重启：运行 FastAPI lifespan 启动对账钩子
    app = create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=emb,
        rerank_provider=rr,
        chat_client=StubChatClient(),
        enable_extraction=False,
        enable_indexing=False,
    )
    async with app.router.lifespan_context(app):
        report = app.state.last_reconciliation
        assert set(report.recovered_stuck_doc_ids) == {
            str(stuck_indexing_id),
            str(stuck_parsing_id),
            str(stuck_extracting_id),
        }
        assert report.removed_ghost_vectors == 4
        assert report.pg_indexed_chunks == 2
        assert report.chroma_count_after == 2
        assert report.bm25_loaded_chunks == 2

        # 严格三方一致：PG(INDEXED chunks) == ChromaDB == BM25MemoryIndex == 2
        assert await app.state.index_manager.chroma_count() == 2
        assert await app.state.index_manager.bm25_index.count() == 2

        # 验证三份卡死文档均变为 FAILED 且可通过 /retry 触发重试
        async with db_manager.session_factory() as session:
            for sid, old_st in (
                (stuck_indexing_id, "INDEXING"),
                (stuck_parsing_id, "PARSING"),
                (stuck_extracting_id, "EXTRACTING"),
            ):
                doc = (
                    await session.execute(select(Document).where(Document.id == sid))
                ).scalar_one()
                assert doc.status == "FAILED"
                assert doc.error_message is not None and old_st in doc.error_message

            healthy = (
                await session.execute(select(Document).where(Document.id == healthy_doc_id))
            ).scalar_one()
            assert healthy.status == "INDEXED"

        # 幽灵内容不可再被召回，健康文档正常检索
        ghost_hits = await app.state.index_manager.bm25_index.search("崩溃残留幽灵营业收入")
        assert ghost_hits == []
        good_hits = await app.state.index_manager.bm25_index.search("一线城市出差住宿标准")
        assert len(good_hits) == 1
        assert good_hits[0][0].doc_id == healthy_doc_id


# ---------------- 任务 3：多口径/多指标自适应召回预算与 Prompt 防口算 ----------------


def test_adaptive_recall_plan_detects_dual_scope_and_multi_metric_deterministically() -> None:
    # 1. 双口径 + 多指标（模拟 141 页压测 S1）
    s1 = "2024年南方黑芝麻合并资产负债表与母公司资产负债表的货币资金和应收账款分别是多少？"
    p1 = detect_adaptive_recall_plan(s1)
    assert p1.triggered is True
    assert "dual_scope:合并/母公司" in p1.reasons
    assert any(r.startswith("multi_metric:") for r in p1.reasons)
    assert len(p1.sub_queries) == 2
    assert any("合并" in sq and "母公司" not in sq for sq in p1.sub_queries)
    assert any("母公司" in sq and "合并" not in sq for sq in p1.sub_queries)

    # 2. 跨页多指标（模拟 141 页压测 S3）
    s3 = "请列出报告中货币资金、应收账款和存货的期末余额分别是多少？"
    p3 = detect_adaptive_recall_plan(s3)
    assert p3.triggered is True
    assert p3.sub_queries == ()
    assert "multi_metric:3" in p3.reasons
    assert set(p3.matched_metrics) == {"货币资金", "应收账款", "存货"}

    # 3. 常规单指标问句不触发扩展，保持默认低耗时 top_k=5
    single = "南方黑芝麻2024年度营业收入是多少？"
    ps = detect_adaptive_recall_plan(single)
    assert ps.triggered is False
    assert ps.reasons == ()
    assert ps.sub_queries == ()


@pytest.mark.asyncio
async def test_adaptive_recall_expands_top_k_merges_dual_scope_and_logs_trace(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    # 阈值设为 20，索引 25 块模拟大规模年报池（> 阈值触发自适应扩展）
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_rerank_top_k=5,
        rag_adaptive_pool_threshold=20,
        rag_adaptive_expanded_top_k=8,
    )
    emb = _MultiMetricEmbeddingStub()
    rr = KeywordRerankStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )

    chunks: list[tuple[str, str, int]] = [
        (
            "合并资产负债表",
            "合并资产负债表 2024年期末 货币资金 230,736,071.85 元，应收账款 189,450,120.00 元。",
            3,
        ),
        (
            "母公司资产负债表",
            "母公司资产负债表 2024年期末 货币资金 85,120,400.00 元，应收账款 42,300,000.00 元。",
            6,
        ),
        (
            "资产负债表续页",
            "合并资产负债表续页 存货 期末余额 412,560,888.12 元。",
            4,
        ),
        (
            "合并利润表",
            "合并利润表 2024年度营业收入 2,464,511,024.69 元。",
            8,
        ),
    ]
    for i in range(21):
        chunks.append(
            (
                f"附注{i + 1}",
                f"合并报表附注第 {i + 1} 项：一般经营说明与货币资金日常周转管理摘要。",
                10 + i,
            )
        )

    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="full_annual_mock.pdf",
        doc_category="financial_report",
        status="EXTRACTED",
        chunks=chunks,
    )
    await idx_mgr.index_document(doc_id)
    emb.calls.clear()

    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )

    # A. 常规单指标查询：不触发扩展，effective_top_k 保持 5
    r_single = await retriever.retrieve("2024年度营业收入是多少？")
    assert r_single.retrieval_debug["effective_top_k"] == 5
    assert r_single.retrieval_debug["adaptive_expansion_triggered"] is False
    assert len(r_single.evidences) == 5
    assert len(emb.calls[-1]) == 1

    # B. 双口径并列查询：自动放宽 effective_top_k=8、拆分并行召回合并去重且双口径同时命中
    s1_q = "2024年合并资产负债表与母公司资产负债表的货币资金和应收账款分别是多少？"
    r_dual = await retriever.retrieve(s1_q)
    assert r_dual.retrieval_debug["effective_top_k"] == 8
    assert r_dual.retrieval_debug["adaptive_expansion_triggered"] is True
    assert "dual_scope:合并/母公司" in r_dual.retrieval_debug["adaptive_expansion_reasons"]
    assert len(r_dual.retrieval_debug["adaptive_sub_queries"]) == 2
    # 1 次批 Embedding 同时向量化 [原问句, 子问句1, 子问句2]
    assert len(emb.calls[-1]) == 3
    assert len(r_dual.evidences) == 8
    # 去重保证无重复 chunk_id，且合并与母公司两张表均进入最终重排结果
    ev_chunk_ids = [ev.chunk_id for ev in r_dual.evidences]
    assert len(ev_chunk_ids) == len(set(ev_chunk_ids))
    assert any("合并资产负债表" in ev.section_title for ev in r_dual.evidences)
    assert any("母公司资产负债表" in ev.section_title for ev in r_dual.evidences)

    # C. 多指标查询（非双口径）：自动放宽 effective_top_k=8 并命中全部 3 个指标块
    s3_q = "货币资金、应收账款和存货的期末余额分别是多少？"
    r_multi = await retriever.retrieve(s3_q)
    assert r_multi.retrieval_debug["effective_top_k"] == 8
    assert r_multi.retrieval_debug["adaptive_expansion_triggered"] is True
    assert "multi_metric:3" in r_multi.retrieval_debug["adaptive_expansion_reasons"]
    assert any("存货" in ev.content for ev in r_multi.evidences)
    assert any("货币资金" in ev.content for ev in r_multi.evidences)

    # D. 小型语料库（低于阈值 200）：不触发扩展，保持零额外开销
    small_settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_rerank_top_k=5,
        rag_adaptive_pool_threshold=200,
        rag_adaptive_expanded_top_k=8,
    )
    small_retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=small_settings,
    )
    r_small = await small_retriever.retrieve(s1_q)
    assert r_small.retrieval_debug["adaptive_expansion_triggered"] is False
    assert r_small.retrieval_debug["effective_top_k"] == 5

    # E. 验证 query_traces.retrieval_debug 完整持久化 effective_top_k 与扩展标记
    from app.services.retrieval.rag_service import RAGService

    rag = RAGService(
        session_factory=db_manager.session_factory,
        retriever=retriever,
        chat_client=StubChatClient(
            chunks=["合并货币资金为 230,736,071.85 元 [C1]，母公司为 85,120,400.00 元 [C2]。"]
        ),
        settings=settings,
    )
    chat_resp = await rag.answer(ChatRequest(question=s1_q, mode="rag"))
    async with db_manager.session_factory() as session:
        trace = (
            await session.execute(
                select(QueryTrace).where(QueryTrace.trace_id == chat_resp.trace_id)
            )
        ).scalar_one()
        assert trace.retrieval_debug["effective_top_k"] == 8
        assert trace.retrieval_debug["adaptive_expansion_triggered"] is True
        assert "dual_scope:合并/母公司" in trace.retrieval_debug["adaptive_expansion_reasons"]


def test_agent_system_prompt_strictly_bans_mental_arithmetic() -> None:
    prompt_text = (
        Path(__file__).resolve().parent.parent / "configs" / "prompts" / "agent_system_v1.txt"
    ).read_text(encoding="utf-8")
    assert "safe_calc" in prompt_text
    assert "哪怕是最简单的两数相加" in prompt_text
    assert "严禁将未经 `safe_calc` 计算的口算数字" in prompt_text


@pytest.mark.asyncio
async def test_accept_indexing_document_status_constraint(db_manager: DatabaseManager) -> None:
    fhash = hashlib.sha256(b"indexing-status-check").hexdigest()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                file_name="indexing_check.pdf",
                file_type="pdf",
                file_hash=fhash,
                doc_category="policy",
                file_size_bytes=128,
                status="INDEXING",
                storage_path="/tmp/indexing_check.pdf",
            )
        )
    async with db_manager.session_factory() as session:
        doc = (
            await session.execute(select(Document).where(Document.file_hash == fhash))
        ).scalar_one()
        assert doc.status == "INDEXING"
