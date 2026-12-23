from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.schemas.chat import ChatRequest, ChatResponse
from app.services.retrieval.rag_service import RAGService

router = APIRouter(prefix="/chat", tags=["chat"])


def _get_rag_service(request: Request) -> RAGService:
    return request.app.state.rag_service


@router.post("", response_model=ChatResponse)
async def chat_sync(
    payload: ChatRequest,
    request: Request,
) -> ChatResponse:
    service = _get_rag_service(request)
    return await service.answer(payload)


@router.post("/stream")
async def chat_stream(
    payload: ChatRequest,
    request: Request,
) -> StreamingResponse:
    service = _get_rag_service(request)
    return StreamingResponse(
        service.stream_answer(payload),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
