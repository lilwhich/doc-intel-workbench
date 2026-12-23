from __future__ import annotations

import hashlib
import math
import uuid
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.db.models import Document, DocumentChunk
from app.db.session import DatabaseManager
from app.errors import RetrievalError
from app.services.retrieval.clients import (
    EmbeddingResult,
    HTTPRerankClient,
    OpenAIEmbeddingClient,
    RerankResult,
    RerankScoreItem,
)
from app.services.retrieval.hybrid_retriever import HybridRetriever, rrf_fuse
from app.services.retrieval.index_manager import IndexManager, tokenize_for_bm25


class DeterministicEmbeddingStub:
    """确定性轻量向量替身：根据关键词槽位生成 8 维归一化向量，零重型本地模型。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
        self.calls.append(list(texts))
        if self.fail:
            raise RetrievalError("模拟 Embedding API 不可用")
        vectors: list[list[float]] = []
        for text in texts:
            vec = [
                1.0 if ("合同" in text or "违约" in text) else 0.05,
                1.0 if ("审计" in text or "永拓" in text) else 0.05,
                1.0 if ("食品" in text or "电商" in text or "营收" in text) else 0.05,
                1.0 if ("出差" in text or "住宿" in text) else 0.05,
                1.0 if ("4.2" in text or "条款" in text) else 0.05,
                1.0 if ("税率" in text or "付款" in text) else 0.05,
                1.0 if ("摘要" in text or "2880000" in text) else 0.05,
                0.2,
            ]
            norm = math.sqrt(sum(v * v for v in vec))
            vectors.append([v / norm for v in vec])
        return EmbeddingResult(vectors=vectors, latency_ms=5, model="stub-bge-m3")


class KeywordRerankStub:
    def __init__(
        self,
        *,
        fixed_score: float | None = None,
        fail: bool = False,
    ) -> None:
        self.fixed_score = fixed_score
        self.fail = fail
        self.calls: int = 0

    async def rerank(
        self,
        *,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> RerankResult:
        self.calls += 1
        if self.fail:
            raise RetrievalError("模拟 Rerank API 故障")
        q_tokens = set(tokenize_for_bm25(query))
        scored: list[RerankScoreItem] = []
        for idx, doc in enumerate(documents):
            if self.fixed_score is not None:
                score = self.fixed_score
            else:
                d_tokens = set(tokenize_for_bm25(doc))
                overlap = len(q_tokens.intersection(d_tokens))
                score = min(0.99, 0.20 + 0.25 * overlap)
            scored.append(RerankScoreItem(index=idx, relevance_score=score))
        scored.sort(key=lambda item: item.relevance_score, reverse=True)
        return RerankResult(items=scored[:top_n], latency_ms=4, model="stub-reranker")


async def _seed_doc_with_chunks(
    db_manager: DatabaseManager,
    *,
    file_name: str,
    doc_category: str,
    status: str,
    chunks: list[tuple[str, str, int]],
) -> uuid.UUID:
    doc_id = uuid.uuid4()
    fhash = hashlib.sha256(f"{file_name}-{doc_id}".encode()).hexdigest()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name=file_name,
                file_type="pdf",
                file_hash=fhash,
                doc_category=doc_category,
                file_size_bytes=1024,
                page_count=len(chunks),
                status=status,
                storage_path=f"/tmp/{doc_id}.pdf",
            )
        )
        await session.flush()
        for idx, (sec, content, page) in enumerate(chunks):
            session.add(
                DocumentChunk(
                    doc_id=doc_id,
                    chunk_index=idx,
                    section_title=sec,
                    chunk_type="text",
                    context_prefix=f"[文件: {file_name} | 章节: {sec} | 页码: P{page}]",
                    content=content,
                    page_num=page,
                    bbox=[{"page": page, "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.3}],
                )
            )
    return doc_id


# ---------------- 正向用例 ----------------


def test_config_alias_choices_supports_both_base_url_env_names(monkeypatch) -> None:
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://emb.example/v1")
    monkeypatch.setenv("RERANK_BASE_URL", "https://rr.example/v1")
    s1 = Settings(_env_file=None)
    assert s1.embedding_api_base_url == "https://emb.example/v1"
    assert s1.rerank_api_base_url == "https://rr.example/v1"

    monkeypatch.delenv("EMBEDDING_BASE_URL", raising=False)
    monkeypatch.delenv("RERANK_BASE_URL", raising=False)
    monkeypatch.setenv("EMBEDDING_API_BASE_URL", "https://emb2.example/v1")
    monkeypatch.setenv("RERANK_API_BASE_URL", "https://rr2.example/v1")
    s2 = Settings(_env_file=None)
    assert s2.embedding_api_base_url == "https://emb2.example/v1"
    assert s2.rerank_api_base_url == "https://rr2.example/v1"


def test_rrf_fuse_combines_dense_and_bm25_ranks_deterministically() -> None:
    c1, c2, c3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fused = rrf_fuse(
        dense_hits=[(c1, 0.92), (c2, 0.85)],
        bm25_hits=[(c2, 5.4), (c3, 3.1)],
        rrf_k=60,
        top_m=3,
    )
    # c2 同时命中两路，RRF 分应最高
    assert fused[0]["chunk_id"] == c2
    assert fused[0]["dense_rank"] == 2
    assert fused[0]["bm25_rank"] == 1
    expected_c2 = round(1 / 62 + 1 / 61, 6)
    assert fused[0]["rrf_score"] == expected_c2


@pytest.mark.asyncio
async def test_bm25_retrieves_exact_clause_number_and_rerank_truncates(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_rerank_top_k=2,
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )

    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="service_contract.pdf",
        doc_category="contract",
        status="EXTRACTED",
        chunks=[
            ("总则", "本合同适用于双方年度技术合作事项，合同编号 HT-2026-0099。", 1),
            ("违约责任", "第4.2条约定：乙方延期交付超过15日需按日支付千分之五违约金。", 2),
            ("保密条款", "双方对商业秘密负有三年保密义务。", 3),
        ],
    )
    await idx_mgr.index_document(doc_id)

    # 确认分词未丢失条款号 4.2 与合同编号 HT-2026-0099
    assert "4.2" in tokenize_for_bm25("第4.2条违约金怎么算？")
    assert "ht-2026-0099" in tokenize_for_bm25("查询合同编号 HT-2026-0099")

    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    result = await retriever.retrieve("第4.2条违约金约定是什么？")
    assert not result.layer1_refused
    assert len(result.evidences) == 2
    assert result.evidences[0].cite_key == "C1"
    assert "4.2" in result.evidences[0].content
    assert result.evidences[0].bm25_rank == 1
    assert result.retrieval_debug["bm25_hits"] >= 1


@pytest.mark.asyncio
async def test_http_embedding_and_rerank_clients_retry_and_parse_adapters() -> None:
    emb_attempts = 0

    def emb_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal emb_attempts
        emb_attempts += 1
        if emb_attempts == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.2, 0.8]},
                    {"index": 0, "embedding": [0.9, 0.1]},
                ]
            },
        )

    emb_client = OpenAIEmbeddingClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        retry_base_delay_seconds=0.0,
        transport=httpx.MockTransport(emb_handler),
    )
    emb_res = await emb_client.embed_texts(["first", "second"])
    assert emb_attempts == 2
    assert emb_res.vectors == [[0.9, 0.1], [0.2, 0.8]]
    # 空输入安全短路，不发 HTTP 请求
    empty_emb = await emb_client.embed_texts([])
    assert empty_emb.vectors == []
    assert emb_attempts == 2

    # DashScope 风格 output.results 适配器
    rr_client = HTTPRerankClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        retry_base_delay_seconds=0.0,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "output": {
                        "results": [
                            {"index": 1, "relevance_score": 0.91},
                            {"index": 0, "relevance_score": 0.42},
                        ]
                    }
                },
            )
        ),
    )
    rr_res = await rr_client.rerank(query="营业收入", documents=["doc0", "doc1"], top_n=2)
    assert [x.index for x in rr_res.items] == [1, 0]
    assert (await rr_client.rerank(query="   ", documents=["doc0"], top_n=1)).items == []


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_empty_corpus_triggers_layer1_refusal_with_zero_api_calls(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    res = await retriever.retrieve("公司差旅报销标准是多少？")
    assert res.layer1_refused is True
    assert res.refusal_reason == "EMPTY_INDEXED_CORPUS"
    assert emb.calls == []
    assert rr.calls == 0


@pytest.mark.asyncio
async def test_needs_review_and_failed_docs_are_isolated_from_retrieval(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    emb = DeterministicEmbeddingStub()
    rr = KeywordRerankStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )

    # 写入 NEEDS_REVIEW 和 FAILED 文档，并执行 startup_load_bm25
    await _seed_doc_with_chunks(
        db_manager,
        file_name="pending_contract.pdf",
        doc_category="contract",
        status="NEEDS_REVIEW",
        chunks=[("金额", "未复核机密金额 9,999,999.00 元", 1)],
    )
    await _seed_doc_with_chunks(
        db_manager,
        file_name="broken.pdf",
        doc_category="contract",
        status="FAILED",
        chunks=[("正文", "失败文档残留内容", 1)],
    )
    loaded = await idx_mgr.startup_load_bm25()
    assert loaded == 0

    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr,
        settings=settings,
    )
    res = await retriever.retrieve("未复核机密金额")
    assert res.layer1_refused is True
    assert res.evidences == []


@pytest.mark.asyncio
async def test_bm25_filters_out_zero_score_unrelated_chunks(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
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
    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="annual.pdf",
        doc_category="financial_report",
        status="EXTRACTED",
        chunks=[
            ("审计报告", "审计机构为永拓会计师事务所。", 1),
            ("分部信息", "食品业营业收入 1,793,140,500.79 元。", 2),
            ("补充资料", "净资产收益率说明。", 3),
        ],
    )
    await idx_mgr.index_document(doc_id)

    hits = await idx_mgr.bm25_index.search("火星探测器发射轨道参数", top_k=10)
    assert hits == []


@pytest.mark.asyncio
async def test_rerank_api_failure_raises_error_never_fakes_scores(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    emb = DeterministicEmbeddingStub()
    rr_fail = KeywordRerankStub(fail=True)
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="policy.pdf",
        doc_category="policy",
        status="EXTRACTED",
        chunks=[("差旅", "员工出差一线城市住宿报销标准为每晚 600 元。", 1)],
    )
    await idx_mgr.index_document(doc_id)

    retriever = HybridRetriever(
        index_manager=idx_mgr,
        embedding_provider=emb,
        rerank_provider=rr_fail,
        settings=settings,
    )
    with pytest.raises(RetrievalError):
        await retriever.retrieve("出差住宿标准")


def test_default_gemini_model_and_embedding_batch_size_override(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("EMBEDDING_BATCH_SIZE", raising=False)
    default_settings = Settings(_env_file=None)
    assert default_settings.gemini_model == "gemini-3.5-flash-lite"
    assert default_settings.embedding_batch_size == 10

    monkeypatch.setenv("EMBEDDING_BATCH_SIZE", "8")
    overridden = Settings(_env_file=None)
    assert overridden.embedding_batch_size == 8


@pytest.mark.asyncio
async def test_rerank_client_does_not_double_append_dashscope_reranks_endpoint() -> None:
    requested_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requested_urls.append(str(req.url))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.94},
                    {"index": 0, "relevance_score": 0.21},
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    cases = [
        (
            "https://dashscope.aliyuncs.com/compatible-api/v1/reranks",
            "https://dashscope.aliyuncs.com/compatible-api/v1/reranks",
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-api/v1/reranks/",
            "https://dashscope.aliyuncs.com/compatible-api/v1/reranks",
        ),
        (
            "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
            "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
        ),
        (
            "https://api.siliconflow.cn/v1/rerank",
            "https://api.siliconflow.cn/v1/rerank",
        ),
        (
            "https://api.siliconflow.cn/v1",
            "https://api.siliconflow.cn/v1/rerank",
        ),
    ]
    for base_url, expected_url in cases:
        requested_urls.clear()
        client = HTTPRerankClient(
            base_url=base_url,
            api_key="sk-test",
            model="qwen3-rerank",
            retry_base_delay_seconds=0.0,
            transport=transport,
        )
        res = await client.rerank(query="营业收入", documents=["doc0", "doc1"], top_n=2)
        assert requested_urls == [expected_url]
        assert [item.index for item in res.items] == [1, 0]
        assert res.items[0].relevance_score == pytest.approx(0.94)


@pytest.mark.asyncio
async def test_index_manager_respects_embedding_batch_size_10_limit(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
    )
    assert settings.embedding_batch_size == 10
    emb = DeterministicEmbeddingStub()
    idx_mgr = IndexManager(
        session_factory=db_manager.session_factory,
        settings=settings,
        embedding_provider=emb,
    )
    chunks = [(f"章节{i}", f"第 {i} 段财务报表明细内容。", i + 1) for i in range(23)]
    doc_id = await _seed_doc_with_chunks(
        db_manager,
        file_name="batch_23.pdf",
        doc_category="policy",
        status="EXTRACTED",
        chunks=chunks,
    )
    res = await idx_mgr.index_document(doc_id)
    assert res.indexed_chunks == 23
    assert [len(batch) for batch in emb.calls] == [10, 10, 3]
    assert all(len(batch) <= 10 for batch in emb.calls)
