from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db.models import Document, DocumentChunk, QueryTrace
from app.db.session import DatabaseManager
from app.errors import LLMClientError
from app.main import create_app
from app.schemas.extraction import TokenUsage
from app.services.ingestion.ocr_router import StubOCRProvider
from app.services.retrieval.clients import ChatGenerationResult, ChatStreamEvent
from tests.test_hybrid_retriever import DeterministicEmbeddingStub, KeywordRerankStub


class StubChatClient:
    def __init__(
        self,
        *,
        chunks: list[str] | None = None,
        fail: bool = False,
    ) -> None:
        self.chunks = chunks or ["食品业营业收入为 1,793,140,500.79 元 [C1]。"]
        self.fail = fail
        self.generate_calls = 0
        self.stream_calls = 0

    async def generate_text(
        self,
        *,
        prompt: str,
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> ChatGenerationResult:
        self.generate_calls += 1
        if self.fail:
            raise LLMClientError("模拟生成模型超时")
        return ChatGenerationResult(
            text="".join(self.chunks),
            token_usage=TokenUsage(prompt_tokens=200, completion_tokens=45, total_tokens=245),
            latency_ms=15,
        )

    async def stream_text(
        self,
        *,
        prompt: str,
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> AsyncIterator[ChatStreamEvent]:
        self.stream_calls += 1
        if self.fail:
            raise LLMClientError("模拟流式生成超时")
        for piece in self.chunks:
            yield ChatStreamEvent(delta=piece)
        yield ChatStreamEvent(
            delta="",
            token_usage=TokenUsage(prompt_tokens=200, completion_tokens=45, total_tokens=245),
        )


def _parse_sse_stream(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_line = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_line = line[5:].strip()
        if event_name and data_line:
            events.append((event_name, json.loads(data_line)))
    return events


async def _seed_indexed_report(
    app,
    db_manager: DatabaseManager,
    content: str,
) -> uuid.UUID:
    doc_id = uuid.uuid4()
    fhash = hashlib.sha256(f"annual-{doc_id}".encode()).hexdigest()
    async with db_manager.session_factory() as session, session.begin():
        session.add(
            Document(
                id=doc_id,
                file_name="annual_2024.pdf",
                file_type="pdf",
                file_hash=fhash,
                doc_category="financial_report",
                file_size_bytes=2048,
                page_count=1,
                status="EXTRACTED",
                storage_path=f"/tmp/{doc_id}.pdf",
            )
        )
        await session.flush()
        session.add(
            DocumentChunk(
                doc_id=doc_id,
                chunk_index=0,
                section_title="分部信息",
                chunk_type="table",
                context_prefix="[文件: annual_2024.pdf | 章节: 分部信息 | 页码: P127]",
                content=content,
                page_num=127,
                bbox=[{"page": 127, "x0": 0.08, "y0": 0.15, "x1": 0.92, "y1": 0.55}],
            )
        )
    await app.state.index_manager.index_document(doc_id)
    return doc_id


def _build_test_app(
    tmp_path: Path,
    pg_test_db_url: str,
    db_manager: DatabaseManager,
    *,
    rerank_score: float | None = 0.88,
    chat_client: StubChatClient,
):
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url,
        chroma_persist_dir=tmp_path / "chroma",
        upload_dir=tmp_path / "uploads",
        rag_min_rerank_score=0.35,
        rag_min_citation_fuzzy=0.55,
    )
    return create_app(
        settings=settings,
        db_manager=db_manager,
        ocr_provider=StubOCRProvider(),
        embedding_provider=DeterministicEmbeddingStub(),
        rerank_provider=KeywordRerankStub(fixed_score=rerank_score),
        chat_client=chat_client,
        enable_extraction=False,
        enable_indexing=True,
    )


# ---------------- 正向用例 ----------------


@pytest.mark.asyncio
async def test_sync_chat_and_sse_stream_strict_event_sequence(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    chat_stub = StubChatClient(
        chunks=[
            "2024年食品业营业收入为 ",
            "1,793,140,500.79 元，",
            "电商业营业收入为 699,379,566.36 元 [C1]。",
        ]
    )
    app = _build_test_app(tmp_path, pg_test_db_url, db_manager, chat_client=chat_stub)
    await _seed_indexed_report(
        app,
        db_manager,
        (
            "| 项目 | 食品业 | 电商业 |\n"
            "| --- | --- | --- |\n"
            "| 营业收入 | 1,793,140,500.79 | 699,379,566.36 |"
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. 同步 JSON 接口
        sync_resp = await client.post(
            "/api/v1/chat",
            json={"question": "2024 年食品业和电商业的营业收入分别是多少？"},
        )
        assert sync_resp.status_code == 200
        body = sync_resp.json()
        assert body["route_type"] == "RAG_ONLY"
        assert body["is_refused"] is False
        assert body["verified_count"] == 1
        assert body["citations"][0]["page_num"] == 127
        assert len(body["citations"][0]["bbox"]) == 1

        # 2. SSE 流式接口：严格校验 stage -> delta -> stage(verifying) -> citations -> trace -> done
        stream_resp = await client.post(
            "/api/v1/chat/stream",
            json={"question": "2024 年食品业和电商业的营业收入分别是多少？"},
        )
        assert stream_resp.status_code == 200
        assert stream_resp.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse_stream(stream_resp.text)
        names = [e[0] for e in events]
        assert names == [
            "stage",
            "stage",
            "stage",
            "delta",
            "delta",
            "delta",
            "stage",
            "citations",
            "trace",
            "done",
        ]
        stages = [e[1]["stage"] for e in events if e[0] == "stage"]
        assert stages == ["retrieving", "reranking", "generating", "verifying"]

        cit_payload = next(e[1] for e in events if e[0] == "citations")
        assert cit_payload["verified_count"] == 1
        assert cit_payload["is_refused"] is False

        trace_payload = next(e[1] for e in events if e[0] == "trace")
        assert trace_payload["route_type"] == "RAG_ONLY"
        assert trace_payload["ttft_ms"] >= 0
        assert trace_payload["latency_ms"] >= trace_payload["ttft_ms"]
        assert trace_payload["token_usage"]["total_tokens"] == 245


# ---------------- 负面与边界用例（占比 >= 50%） ----------------


@pytest.mark.asyncio
async def test_layer1_refusal_calls_llm_strictly_zero_times(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    chat_stub = StubChatClient()
    # Rerank 分 0.12 < 0.35 触发 Layer 1 短路拒答
    app = _build_test_app(
        tmp_path, pg_test_db_url, db_manager, rerank_score=0.12, chat_client=chat_stub
    )
    await _seed_indexed_report(app, db_manager, "食品业营业收入 1,793,140,500.79 元。")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r_sync = await client.post(
            "/api/v1/chat",
            json={"question": "公司员工去一线城市出差的住宿报销标准是多少？"},
        )
        assert r_sync.status_code == 200
        b = r_sync.json()
        assert b["route_type"] == "REFUSED"
        assert b["is_refused"] is True
        assert b["refusal_layer"] == "LAYER1_RERANK_GATE"
        assert b["citations"] == []

        r_sse = await client.post(
            "/api/v1/chat/stream",
            json={"question": "公司员工去一线城市出差的住宿报销标准是多少？"},
        )
        events = _parse_sse_stream(r_sse.text)
        names = [e[0] for e in events]
        assert (
            "delta" in names
            and "citations" in names
            and "trace" in names
            and names[-1] == "done"
        )
        cit_ev = next(e[1] for e in events if e[0] == "citations")
        assert cit_ev["refusal_layer"] == "LAYER1_RERANK_GATE"

    # 硬红线：Layer 1 拒答时生成 LLM 调用次数严格为 0
    assert chat_stub.generate_calls == 0
    assert chat_stub.stream_calls == 0


@pytest.mark.asyncio
async def test_layer2_llm_abstain_sets_refused_and_clears_citations(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    chat_stub = StubChatClient(
        chunks=["[UNANSWERABLE] 年报仅披露广西区内与广西区外营业收入，未单独披露广东省数据。"]
    )
    app = _build_test_app(tmp_path, pg_test_db_url, db_manager, chat_client=chat_stub)
    await _seed_indexed_report(
        app, db_manager, "广西区内营业收入 800,000,000.00 元，广西区外 1,664,511,024.69 元。"
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            "/api/v1/chat",
            json={"question": "南方黑芝麻 2024 年在广东省的营业收入具体是多少？"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["route_type"] == "REFUSED"
        assert body["is_refused"] is True
        assert body["refusal_layer"] == "LAYER2_LLM_ABSTAIN"
        assert body["citations"] == []


@pytest.mark.asyncio
async def test_sse_stream_timeout_emits_clean_error_event_without_hanging(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    chat_stub = StubChatClient(fail=True)
    app = _build_test_app(tmp_path, pg_test_db_url, db_manager, chat_client=chat_stub)
    await _seed_indexed_report(app, db_manager, "食品业营业收入 1,793,140,500.79 元。")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post(
            "/api/v1/chat/stream",
            json={"question": "食品业营业收入是多少？"},
        )
        assert resp.status_code == 200
        events = _parse_sse_stream(resp.text)
        assert events[-1][0] == "error"
        err_payload = events[-1][1]
        assert err_payload["code"] == "LLM_CLIENT_ERROR"
        assert "Traceback" not in err_payload["message"]

    # 异常路径仍须落盘 query_traces
    async with db_manager.session_factory() as session:
        traces = (await session.execute(select(QueryTrace))).scalars().all()
        assert len(traces) == 1
        assert traces[0].route_type == "REFUSED"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_question", ["", "   \n\t  "])
async def test_blank_question_returns_422(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager, bad_question: str
) -> None:
    app = _build_test_app(tmp_path, pg_test_db_url, db_manager, chat_client=StubChatClient())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r1 = await client.post("/api/v1/chat", json={"question": bad_question})
        r2 = await client.post("/api/v1/chat/stream", json={"question": bad_question})
        assert r1.status_code == 422
        assert r2.status_code == 422
