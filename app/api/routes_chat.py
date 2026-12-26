from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.schemas.chat import ChatRequest, ChatResponse
from app.services.agent.runner import AgentRunner
from app.services.chat_dispatch import dispatch_answer, dispatch_stream
from app.services.demo_guard import enforce_chat_limits
from app.services.retrieval.rag_service import RAGService

router = APIRouter(prefix="/chat", tags=["chat"], dependencies=[Depends(enforce_chat_limits)])


def _get_rag_service(request: Request) -> RAGService:
    return request.app.state.rag_service


def _get_agent_runner(request: Request) -> AgentRunner:
    return request.app.state.agent_runner


@router.post("", response_model=ChatResponse)
async def chat_sync(
    payload: ChatRequest,
    request: Request,
) -> ChatResponse:
    return await dispatch_answer(
        payload,
        rag=_get_rag_service(request),
        agent=_get_agent_runner(request),
        settings=getattr(request.app.state, "settings", None),
    )


@router.post("/stream")
async def chat_stream(
    payload: ChatRequest,
    request: Request,
) -> StreamingResponse:
    stream = dispatch_stream(
        payload,
        rag=_get_rag_service(request),
        agent=_get_agent_runner(request),
        settings=getattr(request.app.state, "settings", None),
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
