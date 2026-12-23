from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.schemas.chat import ChatRequest, ChatResponse
from app.services.agent.runner import AgentRunner
from app.services.retrieval.rag_service import RAGService

router = APIRouter(prefix="/chat", tags=["chat"])


def _get_rag_service(request: Request) -> RAGService:
    return request.app.state.rag_service


def _get_agent_runner(request: Request) -> AgentRunner:
    return request.app.state.agent_runner


@router.post("", response_model=ChatResponse)
async def chat_sync(
    payload: ChatRequest,
    request: Request,
) -> ChatResponse:
    if payload.mode == "agent":
        return await _get_agent_runner(request).answer(payload)
    return await _get_rag_service(request).answer(payload)


@router.post("/stream")
async def chat_stream(
    payload: ChatRequest,
    request: Request,
) -> StreamingResponse:
    stream = (
        _get_agent_runner(request).stream_answer(payload)
        if payload.mode == "agent"
        else _get_rag_service(request).stream_answer(payload)
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
