"""Chat 请求分发：rag / agent / auto（快慢双路）。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from app.schemas.chat import ChatRequest, ChatResponse
from app.services.agent.intent_router import decide_route
from app.services.agent.runner import AgentRunner
from app.services.retrieval.rag_service import RAGService


def resolve_path(request: ChatRequest) -> tuple[str, dict[str, Any] | None]:
    """返回 (实际执行路径 'rag'|'agent', router_decision|None)。仅 auto 模式产生决策。"""
    if request.mode == "agent":
        return "agent", None
    if request.mode == "rag":
        return "rag", None
    decision = decide_route(request.question)
    return ("agent" if decision["path"] == "slow" else "rag"), decision


async def dispatch_answer(
    request: ChatRequest, *, rag: RAGService, agent: AgentRunner
) -> ChatResponse:
    path, decision = resolve_path(request)
    if path == "agent":
        return await agent.answer(request, router_decision=decision)
    return await rag.answer(request, router_decision=decision)


def dispatch_stream(
    request: ChatRequest, *, rag: RAGService, agent: AgentRunner
) -> AsyncIterator[str]:
    path, decision = resolve_path(request)
    if path == "agent":
        return agent.stream_answer(request, router_decision=decision)
    return rag.stream_answer(request, router_decision=decision)
