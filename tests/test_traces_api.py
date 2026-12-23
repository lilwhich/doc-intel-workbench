from __future__ import annotations

import uuid
from pathlib import Path

import httpx
import pytest

from app.db.session import DatabaseManager
from tests.test_refusal_and_sse import StubChatClient, _build_test_app, _seed_indexed_report


@pytest.mark.asyncio
async def test_traces_list_get_and_404(
    tmp_path: Path, pg_test_db_url: str, db_manager: DatabaseManager
) -> None:
    chat_stub = StubChatClient(chunks=["食品业营业收入为 1,793,140,500.79 元 [C1]。"])
    app = _build_test_app(
        tmp_path, pg_test_db_url, db_manager, rerank_score=0.90, chat_client=chat_stub
    )
    await _seed_indexed_report(app, db_manager, "食品业营业收入 1,793,140,500.79 元。")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. 正常回答生成 RAG_ONLY trace
        r1 = await client.post("/api/v1/chat", json={"question": "食品业营业收入是多少？"})
        assert r1.status_code == 200
        t1_id = r1.json()["trace_id"]

        trace1 = await client.get(f"/api/v1/traces/{t1_id}")
        assert trace1.status_code == 200
        t1 = trace1.json()
        assert t1["route_type"] == "RAG_ONLY"
        assert t1["sql_debug"] == {}
        assert t1["retrieval_debug"]["top_rerank_score"] == 0.9
        assert t1["citation_debug"]["verified_count"] == 1
        assert t1["token_usage"]["total_tokens"] == 245

        # 2. 按 route_type 列表查询
        list_resp = await client.get("/api/v1/traces", params={"route_type": "RAG_ONLY"})
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 1

        # 3. 不存在的 trace_id 返回 404
        missing = await client.get(f"/api/v1/traces/{uuid.uuid4()}")
        assert missing.status_code == 404
