from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.models import QueryTrace
from app.errors import AppError
from app.schemas.chat import ChatRequest, ChatResponse, CitationsSummary, RefusalLayer, RouteType
from app.schemas.extraction import TokenUsage
from app.services.extraction.extractor import load_prompt_template
from app.services.retrieval.citation_verifier import (
    CitationVerifier,
    is_layer2_unanswerable,
    strip_unanswerable_markers,
    strip_unanswerable_prefix,
)
from app.services.retrieval.clients import ChatGenerationProvider
from app.services.retrieval.hybrid_retriever import HybridRetriever, RetrievedEvidence
from app.services.retrieval.pii_masker import (
    StreamingPIIMasker,
    mask_citations_summary,
    mask_pii,
)

logger = logging.getLogger(__name__)

LAYER1_REFUSAL_MESSAGE = (
    "根据当前已索引的知识库文档，未检索到足以支撑回答该问题的可靠依据，无法提供准确答复。"
)
_UNANSWERABLE_MARKER_UPPER = "[UNANSWERABLE]"
_LEADING_SEP_RE = re.compile(r"^[\s:：\-—]+")


class _UnanswerableStreamFilter:
    """流式输出前缀过滤器：正常回答零延迟透传，仅在首段匹配 [UNANSWERABLE] 时剥离内部标记。"""

    def __init__(self) -> None:
        self._buf = ""
        self._resolved = False
        self.detected_prefix = False

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        if self._resolved:
            return strip_unanswerable_markers(delta)
        self._buf += delta
        lstripped = self._buf.lstrip()
        if not lstripped:
            return ""
        upper = lstripped.upper()
        if len(upper) < len(_UNANSWERABLE_MARKER_UPPER):
            if _UNANSWERABLE_MARKER_UPPER.startswith(upper):
                return ""
            self._resolved = True
            out = self._buf
            self._buf = ""
            return out
        if not upper.startswith(_UNANSWERABLE_MARKER_UPPER):
            self._resolved = True
            out = self._buf
            self._buf = ""
            return out
        self.detected_prefix = True
        remainder = lstripped[len(_UNANSWERABLE_MARKER_UPPER) :]
        cleaned = _LEADING_SEP_RE.sub("", remainder)
        if not cleaned:
            return ""
        self._resolved = True
        self._buf = ""
        return cleaned

    def finish(self) -> str:
        if self._resolved:
            return ""
        self._resolved = True
        if self.detected_prefix or is_layer2_unanswerable(self._buf):
            self.detected_prefix = True
            out = strip_unanswerable_prefix(self._buf)
            self._buf = ""
            return out
        out = self._buf
        self._buf = ""
        return out


def format_sse_event(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"


def _build_evidence_prompt_block(evidences: list[RetrievedEvidence]) -> str:
    blocks: list[str] = []
    for ev in evidences:
        header = (
            f"[{ev.cite_key}] 文件: {ev.file_name} | 章节: {ev.section_title or '正文'} "
            f"| 页码: P{ev.page_num}"
        )
        blocks.append(f"{header}\n{ev.content}")
    return "\n\n".join(blocks)


def _build_citation_debug(
    summary: CitationsSummary,
    *,
    pii_redacted_count: int = 0,
    pii_redacted_by_type: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "is_refused": summary.is_refused,
        "refusal_layer": summary.refusal_layer,
        "verified_count": summary.verified_count,
        "dropped_count": summary.dropped_count,
        "sentence_verified_count": summary.sentence_verified_count,
        "sentence_dropped_count": summary.sentence_dropped_count,
        "sentence_total_count": summary.sentence_verified_count + summary.sentence_dropped_count,
        "uncited_answer": summary.uncited_answer,
        "pii_redacted_count": pii_redacted_count,
        "pii_redacted_by_type": dict(pii_redacted_by_type or {}),
        "citations": [c.model_dump(mode="json") for c in summary.citations],
    }


def _router_sql_debug(router_decision: dict[str, Any] | None) -> dict[str, Any]:
    return {"router_decision": router_decision} if router_decision else {}


class RAGService:
    """
    M2 问答编排服务：
    - 同步 JSON（answer）与分阶段 SSE（stream_answer）共用同一检索、拒答与核验管道；
    - Layer 1 拒答时生成 LLM 调用次数严格为 0；
    - 每次请求（含拒答与异常）必落盘 1 条 query_traces。
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        retriever: HybridRetriever,
        chat_client: ChatGenerationProvider,
        settings: Settings | None = None,
        citation_verifier: CitationVerifier | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._retriever = retriever
        self._chat_client = chat_client
        self._settings = settings or get_settings()
        self._verifier = citation_verifier or CitationVerifier(
            min_fuzzy_score=self._settings.rag_min_citation_fuzzy
        )

    def _build_prompt(self, question: str, evidences: list[RetrievedEvidence]) -> str:
        template = load_prompt_template(
            self._settings.prompts_dir,
            self._settings.rag_answer_prompt_file,
        )
        evidence_text = _build_evidence_prompt_block(evidences)
        return template.format(evidence_text=evidence_text, question=question)

    async def answer(
        self,
        request: ChatRequest,
        *,
        enable_bm25: bool = True,
        enable_rerank: bool = True,
        enable_layer1_refusal: bool = True,
        enable_citation_verify: bool = True,
        router_decision: dict[str, Any] | None = None,
    ) -> ChatResponse:
        """同步 JSON 问答入口（供评测脚本与集成测试调用，支持消融开关且默认全开）。"""
        trace_id = uuid.uuid4()
        start_ts = time.perf_counter()
        token_usage = TokenUsage()
        retrieval_debug: dict[str, Any] = {}

        try:
            retrieval = await self._retriever.retrieve(
                request.question,
                doc_ids=request.doc_ids,
                doc_category=request.doc_category,
                top_k=request.top_k,
                enable_bm25=enable_bm25,
                enable_rerank=enable_rerank,
                enable_layer1_refusal=enable_layer1_refusal,
            )
            retrieval_debug = dict(retrieval.retrieval_debug)

            if retrieval.layer1_refused:
                answer_text = LAYER1_REFUSAL_MESSAGE
                is_refused = True
                refusal_layer: RefusalLayer | None = "LAYER1_RERANK_GATE"
                route_type: RouteType = "REFUSED"
                summary = self._verifier.verify(
                    answer_text=answer_text,
                    evidences=[],
                    is_refused=True,
                    refusal_layer=refusal_layer,
                )
                latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                ttft_ms = latency_ms
            else:
                prompt = self._build_prompt(request.question, retrieval.evidences)
                gen_res = await self._chat_client.generate_text(prompt=prompt, temperature=0.0)
                answer_text = gen_res.text.strip()
                token_usage = gen_res.token_usage
                ttft_ms = max(0, int((time.perf_counter() - start_ts) * 1000))

                if is_layer2_unanswerable(answer_text):
                    is_refused = True
                    refusal_layer = "LAYER2_LLM_ABSTAIN"
                    route_type = "REFUSED"
                    answer_text = strip_unanswerable_prefix(answer_text)
                else:
                    is_refused = False
                    refusal_layer = None
                    route_type = "RAG_ONLY"
                    answer_text = strip_unanswerable_markers(answer_text)

                if enable_citation_verify:
                    summary = self._verifier.verify(
                        answer_text=answer_text,
                        evidences=retrieval.evidences,
                        is_refused=is_refused,
                        refusal_layer=refusal_layer,
                    )
                else:
                    summary = CitationsSummary(
                        citations=[],
                        is_refused=is_refused,
                        refusal_layer=refusal_layer,
                        verified_count=0,
                        dropped_count=0,
                        uncited_answer=not is_refused,
                        sentence_verified_count=0,
                        sentence_dropped_count=0,
                    )
                latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))

            # 严格置于 CitationVerifier 核验之后执行输出层 PII 脱敏（保留原文与核验准确率）
            pii_res = mask_pii(answer_text, enabled=self._settings.pii_masking_enabled)
            answer_text = pii_res.text
            summary = mask_citations_summary(
                summary, enabled=self._settings.pii_masking_enabled
            )

            await self._persist_trace(
                trace_id=trace_id,
                question=request.question,
                route_type=route_type,
                retrieval_debug=retrieval_debug,
                citation_debug=_build_citation_debug(
                    summary,
                    pii_redacted_count=pii_res.redacted_count,
                    pii_redacted_by_type=pii_res.counts_by_type,
                ),
                latency_ms=latency_ms,
                token_usage=token_usage,
                sql_debug=_router_sql_debug(router_decision),
            )

            return ChatResponse(
                trace_id=trace_id,
                answer=answer_text,
                route_type=route_type,
                is_refused=summary.is_refused,
                refusal_layer=summary.refusal_layer,
                citations=summary.citations,
                verified_count=summary.verified_count,
                dropped_count=summary.dropped_count,
                uncited_answer=summary.uncited_answer,
                latency_ms=latency_ms,
                ttft_ms=ttft_ms,
                token_usage=token_usage,
                router_decision=router_decision,
            )
        except Exception as exc:
            latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
            await self._persist_trace_safe(
                trace_id=trace_id,
                question=request.question,
                route_type="REFUSED",
                retrieval_debug={
                    **retrieval_debug,
                    "error": self._sanitize_error(exc),
                },
                citation_debug={"error": self._sanitize_error(exc)},
                latency_ms=latency_ms,
                token_usage=token_usage,
                sql_debug=_router_sql_debug(router_decision),
            )
            raise

    async def stream_answer(
        self,
        request: ChatRequest,
        *,
        router_decision: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """
        分阶段 SSE 流式问答：
        正常序列：stage(retrieving) -> stage(reranking) -> stage(generating) -> delta* ->
                 stage(verifying) -> citations -> trace -> done
        Layer 1 拒答：stage(retrieving) -> [stage(reranking)] -> delta(拒答文案) ->
                 citations -> trace -> done（生成 LLM 调用严格为 0）
        异常路径：持久化 trace -> error(无堆栈) -> 干净关闭连接
        """
        trace_id = uuid.uuid4()
        start_ts = time.perf_counter()
        token_usage = TokenUsage()
        retrieval_debug: dict[str, Any] = {}
        emitted_stages: list[str] = []

        async def _collect_stage(stage_name: str) -> None:
            emitted_stages.append(stage_name)

        try:
            yield format_sse_event("stage", {"stage": "retrieving"})
            retrieval = await self._retriever.retrieve(
                request.question,
                doc_ids=request.doc_ids,
                doc_category=request.doc_category,
                top_k=request.top_k,
                stage_callback=_collect_stage,
            )
            retrieval_debug = dict(retrieval.retrieval_debug)
            if "reranking" in emitted_stages:
                yield format_sse_event("stage", {"stage": "reranking"})

            if retrieval.layer1_refused:
                answer_text = LAYER1_REFUSAL_MESSAGE
                ttft_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                yield format_sse_event("delta", {"content": answer_text})

                summary = self._verifier.verify(
                    answer_text=answer_text,
                    evidences=[],
                    is_refused=True,
                    refusal_layer="LAYER1_RERANK_GATE",
                )
                latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))

                await self._persist_trace(
                    trace_id=trace_id,
                    question=request.question,
                    route_type="REFUSED",
                    retrieval_debug=retrieval_debug,
                    citation_debug=_build_citation_debug(summary),
                    latency_ms=latency_ms,
                    token_usage=token_usage,
                    sql_debug=_router_sql_debug(router_decision),
                )

                yield format_sse_event("citations", summary.model_dump(mode="json"))
                yield format_sse_event(
                    "trace",
                    {
                        "trace_id": str(trace_id),
                        "router_decision": router_decision,
                        "route_type": "REFUSED",
                        "latency_ms": latency_ms,
                        "ttft_ms": ttft_ms,
                        "token_usage": token_usage.model_dump(),
                    },
                )
                yield format_sse_event("done", {"trace_id": str(trace_id)})
                return

            yield format_sse_event("stage", {"stage": "generating"})
            prompt = self._build_prompt(request.question, retrieval.evidences)

            chunks_text: list[str] = []
            ttft_ms: int | None = None
            prefix_filter = _UnanswerableStreamFilter()
            pii_stream_filter = StreamingPIIMasker(
                enabled=self._settings.pii_masking_enabled
            )
            async for event in self._chat_client.stream_text(prompt=prompt, temperature=0.0):
                if event.token_usage is not None:
                    token_usage = event.token_usage
                if event.delta:
                    chunks_text.append(event.delta)
                    visible_delta = prefix_filter.feed(event.delta)
                    if visible_delta:
                        safe_delta = pii_stream_filter.feed(visible_delta)
                        if safe_delta:
                            if ttft_ms is None:
                                ttft_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                            yield format_sse_event("delta", {"content": safe_delta})

            trailing_delta = prefix_filter.finish()
            if trailing_delta:
                safe_delta = pii_stream_filter.feed(trailing_delta)
                if safe_delta:
                    if ttft_ms is None:
                        ttft_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                    yield format_sse_event("delta", {"content": safe_delta})

            final_pii_tail = pii_stream_filter.finish()
            if final_pii_tail:
                if ttft_ms is None:
                    ttft_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                yield format_sse_event("delta", {"content": final_pii_tail})

            raw_answer_text = "".join(chunks_text).strip()
            if ttft_ms is None:
                ttft_ms = max(0, int((time.perf_counter() - start_ts) * 1000))

            yield format_sse_event("stage", {"stage": "verifying"})
            if prefix_filter.detected_prefix or is_layer2_unanswerable(raw_answer_text):
                is_refused = True
                refusal_layer: RefusalLayer | None = "LAYER2_LLM_ABSTAIN"
                route_type: RouteType = "REFUSED"
                answer_text = strip_unanswerable_prefix(raw_answer_text)
            else:
                is_refused = False
                refusal_layer = None
                route_type = "RAG_ONLY"
                answer_text = strip_unanswerable_markers(raw_answer_text)

            summary = self._verifier.verify(
                answer_text=answer_text,
                evidences=retrieval.evidences,
                is_refused=is_refused,
                refusal_layer=refusal_layer,
            )
            summary = mask_citations_summary(
                summary, enabled=self._settings.pii_masking_enabled
            )
            latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))

            await self._persist_trace(
                trace_id=trace_id,
                question=request.question,
                route_type=route_type,
                retrieval_debug=retrieval_debug,
                citation_debug=_build_citation_debug(
                    summary,
                    pii_redacted_count=pii_stream_filter.redacted_count,
                    pii_redacted_by_type=pii_stream_filter.counts_by_type,
                ),
                latency_ms=latency_ms,
                token_usage=token_usage,
                sql_debug=_router_sql_debug(router_decision),
            )

            yield format_sse_event("citations", summary.model_dump(mode="json"))
            yield format_sse_event(
                "trace",
                {
                    "trace_id": str(trace_id),
                    "router_decision": router_decision,
                    "route_type": route_type,
                    "latency_ms": latency_ms,
                    "ttft_ms": ttft_ms,
                    "token_usage": token_usage.model_dump(),
                },
            )
            yield format_sse_event("done", {"trace_id": str(trace_id)})
        except Exception as exc:
            safe_msg = self._sanitize_error(exc)
            err_code = exc.code if isinstance(exc, AppError) else "CHAT_STREAM_ERROR"
            latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
            await self._persist_trace_safe(
                trace_id=trace_id,
                question=request.question,
                route_type="REFUSED",
                retrieval_debug={**retrieval_debug, "error": safe_msg},
                citation_debug={"error": safe_msg},
                latency_ms=latency_ms,
                token_usage=token_usage,
                sql_debug=_router_sql_debug(router_decision),
            )
            yield format_sse_event(
                "error",
                {
                    "trace_id": str(trace_id),
                    "code": err_code,
                    "message": safe_msg,
                },
            )

    async def _persist_trace(
        self,
        *,
        trace_id: uuid.UUID,
        question: str,
        route_type: str,
        retrieval_debug: dict[str, Any],
        citation_debug: dict[str, Any],
        latency_ms: int,
        token_usage: TokenUsage,
        sql_debug: dict[str, Any] | None = None,
    ) -> None:
        async with self._session_factory() as session, session.begin():
            session.add(
                QueryTrace(
                    trace_id=trace_id,
                    question=question,
                    route_type=route_type,
                    retrieval_debug=retrieval_debug,
                    sql_debug=sql_debug or {},
                    citation_debug=citation_debug,
                    latency_ms=latency_ms,
                    token_usage=token_usage.model_dump(),
                )
            )

    async def _persist_trace_safe(
        self,
        *,
        trace_id: uuid.UUID,
        question: str,
        route_type: str,
        retrieval_debug: dict[str, Any],
        citation_debug: dict[str, Any],
        latency_ms: int,
        token_usage: TokenUsage,
        sql_debug: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self._persist_trace(
                trace_id=trace_id,
                question=question,
                route_type=route_type,
                retrieval_debug=retrieval_debug,
                citation_debug=citation_debug,
                latency_ms=latency_ms,
                token_usage=token_usage,
                sql_debug=sql_debug,
            )
        except Exception:
            logger.exception("Failed to persist error trace %s", trace_id)

    @staticmethod
    def _sanitize_error(exc: Exception) -> str:
        if isinstance(exc, AppError):
            return exc.message
        return "问答服务处理失败，请稍后重试"
