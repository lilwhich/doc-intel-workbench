from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from app.config import Settings
from app.errors import LLMClientError, RetrievalError
from app.schemas.extraction import TokenUsage
from app.services.llm_retry import compute_retry_delay_seconds

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class EmbeddingResult(BaseModel):
    vectors: list[list[float]]
    latency_ms: int = Field(default=0, ge=0)
    model: str = ""


class RerankScoreItem(BaseModel):
    index: int = Field(ge=0)
    relevance_score: float


class RerankResult(BaseModel):
    items: list[RerankScoreItem] = Field(default_factory=list)
    latency_ms: int = Field(default=0, ge=0)
    model: str = ""


class ChatGenerationResult(BaseModel):
    text: str
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: int = Field(default=0, ge=0)


class ChatStreamEvent(BaseModel):
    delta: str = ""
    token_usage: TokenUsage | None = None


class EmbeddingProvider(Protocol):
    async def embed_texts(self, texts: list[str]) -> EmbeddingResult: ...


class RerankProvider(Protocol):
    async def rerank(
        self,
        *,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> RerankResult: ...


class ChatGenerationProvider(Protocol):
    async def generate_text(
        self,
        *,
        prompt: str,
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> ChatGenerationResult: ...

    def stream_text(
        self,
        *,
        prompt: str,
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> AsyncIterator[ChatStreamEvent]: ...


_RERANK_FULL_ENDPOINT_SUFFIXES: tuple[str, ...] = (
    "/reranks",
    "/rerank",
    "/text-rerank",
)


def _resolve_endpoint(base_url: str, suffix: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.lower().endswith(suffix.lower()):
        return cleaned
    return f"{cleaned}{suffix}"


def _resolve_rerank_endpoint(base_url: str) -> str:
    """
    解析 Rerank 目标端点：
    若 RERANK_BASE_URL 已以 /reranks、/rerank 或 /text-rerank 结尾（如百炼
    /compatible-api/v1/reranks），直接作为完整端点发起 POST，避免重复拼接 /rerank。
    """
    cleaned = base_url.strip().rstrip("/")
    lowered = cleaned.lower()
    if any(lowered.endswith(sfx) for sfx in _RERANK_FULL_ENDPOINT_SUFFIXES):
        return cleaned
    return f"{cleaned}/rerank"


class OpenAIEmbeddingClient:
    """
    基于原生 httpx.AsyncClient 的 OpenAI 兼容 /embeddings 客户端（默认 BAAI/bge-m3）。
    支持 trust_env=True、显式超时、最多 2 次指数退避重试与延迟统计。
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "BAAI/bge-m3",
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        retry_base_delay_seconds: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url
        self._api_key = api_key
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._retry_base_delay_seconds = retry_base_delay_seconds
        self._transport = transport

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> OpenAIEmbeddingClient:
        return cls(
            base_url=settings.embedding_api_base_url,
            api_key=settings.embedding_api_key,
            model=settings.embedding_model,
            timeout_seconds=settings.embedding_timeout_seconds,
            max_retries=settings.retrieval_max_retries,
            retry_base_delay_seconds=settings.retrieval_retry_base_delay_seconds,
            transport=transport,
        )

    async def embed_texts(self, texts: list[str]) -> EmbeddingResult:
        if not texts:
            return EmbeddingResult(vectors=[], latency_ms=0, model=self._model)
        if not self._base_url.strip() or not self._api_key.strip():
            raise RetrievalError("未配置 Embedding API 地址或密钥（EMBEDDING_BASE_URL / KEY）")

        url = _resolve_endpoint(self._base_url, "/embeddings")
        payload = {"model": self._model, "input": texts}
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }

        start_ts = time.perf_counter()
        last_error: Exception | None = None

        async with httpx.AsyncClient(
            timeout=self._timeout_seconds,
            transport=self._transport,
            trust_env=True,
        ) as client:
            for attempt in range(self._max_retries + 1):
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code in _RETRYABLE_STATUS_CODES:
                        last_error = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                        if attempt < self._max_retries:
                            await self._backoff(
                                attempt,
                                status_code=resp.status_code,
                                retry_after=resp.headers.get("Retry-After"),
                            )
                            continue
                        raise RetrievalError(
                            f"Embedding API 重试后仍失败（HTTP {resp.status_code}）"
                        ) from last_error

                    resp.raise_for_status()
                    data = resp.json()
                    vectors = self._parse_vectors(data, expected_count=len(texts))
                    latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                    return EmbeddingResult(
                        vectors=vectors,
                        latency_ms=latency_ms,
                        model=self._model,
                    )
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        await self._backoff(attempt)
                        continue
                    raise RetrievalError("Embedding API 请求超时或网络异常") from exc
                except RetrievalError:
                    raise
                except httpx.HTTPStatusError as exc:
                    raise RetrievalError(
                        f"Embedding API 请求失败（HTTP {exc.response.status_code}）"
                    ) from exc
                except ValueError as exc:
                    raise RetrievalError(f"Embedding API 响应非合法 JSON：{exc}") from exc

        raise RetrievalError("Embedding API 调用失败") from last_error

    async def _backoff(
        self,
        attempt: int,
        *,
        status_code: int | None = None,
        retry_after: str | None = None,
    ) -> None:
        delay = compute_retry_delay_seconds(
            attempt,
            base_delay_seconds=self._retry_base_delay_seconds,
            status_code=status_code,
            retry_after_header=retry_after,
        )
        if delay > 0:
            await asyncio.sleep(delay)

    @staticmethod
    def _parse_vectors(payload: dict[str, Any], *, expected_count: int) -> list[list[float]]:
        items = payload.get("data")
        if not isinstance(items, list) or len(items) != expected_count:
            raise RetrievalError("Embedding API 响应向量数量与输入条数不一致")
        sorted_items = sorted(items, key=lambda item: int(item.get("index", 0)))
        vectors: list[list[float]] = []
        for item in sorted_items:
            emb = item.get("embedding")
            if not isinstance(emb, list) or not emb:
                raise RetrievalError("Embedding API 响应缺少有效向量数组")
            vectors.append([float(x) for x in emb])
        return vectors


class HTTPRerankClient:
    """
    基于原生 httpx.AsyncClient 的重排 API 客户端（默认 BAAI/bge-reranker-v2-m3）。
    通过响应适配器兼容 SiliconFlow / Jina / DashScope 等主流 /rerank 字段格式。
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "BAAI/bge-reranker-v2-m3",
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        retry_base_delay_seconds: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url
        self._api_key = api_key
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._retry_base_delay_seconds = retry_base_delay_seconds
        self._transport = transport

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> HTTPRerankClient:
        return cls(
            base_url=settings.rerank_api_base_url,
            api_key=settings.rerank_api_key,
            model=settings.rerank_model,
            timeout_seconds=settings.rerank_timeout_seconds,
            max_retries=settings.retrieval_max_retries,
            retry_base_delay_seconds=settings.retrieval_retry_base_delay_seconds,
            transport=transport,
        )

    async def rerank(
        self,
        *,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> RerankResult:
        if not query.strip() or not documents or top_n <= 0:
            return RerankResult(items=[], latency_ms=0, model=self._model)
        if not self._base_url.strip() or not self._api_key.strip():
            raise RetrievalError("未配置 Rerank API 地址或密钥（RERANK_BASE_URL / KEY）")

        url = _resolve_rerank_endpoint(self._base_url)
        payload = {
            "model": self._model,
            "query": query,
            "documents": documents,
            "top_n": min(top_n, len(documents)),
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }

        start_ts = time.perf_counter()
        last_error: Exception | None = None

        async with httpx.AsyncClient(
            timeout=self._timeout_seconds,
            transport=self._transport,
            trust_env=True,
        ) as client:
            for attempt in range(self._max_retries + 1):
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code in _RETRYABLE_STATUS_CODES:
                        last_error = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                        if attempt < self._max_retries:
                            await self._backoff(
                                attempt,
                                status_code=resp.status_code,
                                retry_after=resp.headers.get("Retry-After"),
                            )
                            continue
                        raise RetrievalError(
                            f"Rerank API 重试后仍失败（HTTP {resp.status_code}）"
                        ) from last_error

                    resp.raise_for_status()
                    data = resp.json()
                    parsed_items = self._parse_results(data, doc_count=len(documents))
                    latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                    return RerankResult(
                        items=parsed_items[: min(top_n, len(parsed_items))],
                        latency_ms=latency_ms,
                        model=self._model,
                    )
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        await self._backoff(attempt)
                        continue
                    raise RetrievalError("Rerank API 请求超时或网络异常") from exc
                except RetrievalError:
                    raise
                except httpx.HTTPStatusError as exc:
                    raise RetrievalError(
                        f"Rerank API 请求失败（HTTP {exc.response.status_code}）"
                    ) from exc
                except ValueError as exc:
                    raise RetrievalError(f"Rerank API 响应非合法 JSON：{exc}") from exc

        raise RetrievalError("Rerank API 调用失败") from last_error

    async def _backoff(
        self,
        attempt: int,
        *,
        status_code: int | None = None,
        retry_after: str | None = None,
    ) -> None:
        delay = compute_retry_delay_seconds(
            attempt,
            base_delay_seconds=self._retry_base_delay_seconds,
            status_code=status_code,
            retry_after_header=retry_after,
        )
        if delay > 0:
            await asyncio.sleep(delay)

    @staticmethod
    def _parse_results(payload: dict[str, Any], *, doc_count: int) -> list[RerankScoreItem]:
        # 兼容 SiliconFlow / Jina (results)、DashScope (output.results)、generic (data)
        raw_list = payload.get("results")
        if raw_list is None and isinstance(payload.get("output"), dict):
            raw_list = payload["output"].get("results")
        if raw_list is None:
            raw_list = payload.get("data")

        if not isinstance(raw_list, list):
            raise RetrievalError("Rerank API 响应缺少 results 字段")

        items: list[RerankScoreItem] = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            idx = entry.get("index")
            score = entry.get("relevance_score")
            if score is None:
                score = entry.get("score")
            if idx is None or score is None:
                continue
            int_idx = int(idx)
            if 0 <= int_idx < doc_count:
                items.append(RerankScoreItem(index=int_idx, relevance_score=float(score)))

        items.sort(key=lambda x: x.relevance_score, reverse=True)
        return items


class GeminiChatClient:
    """
    基于原生 httpx.AsyncClient 的 Gemini 文本生成与 SSE 流式生成客户端。
    支持 trust_env=True、显式超时、重试与 Token 统计。
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://generativelanguage.googleapis.com",
        timeout_seconds: float = 60.0,
        max_retries: int = 2,
        retry_base_delay_seconds: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._retry_base_delay_seconds = retry_base_delay_seconds
        self._transport = transport

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> GeminiChatClient:
        return cls(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            base_url=settings.gemini_base_url,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            retry_base_delay_seconds=settings.llm_retry_base_delay_seconds,
            transport=transport,
        )

    def _build_payload(
        self,
        *,
        prompt: str,
        temperature: float,
        system_instruction: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature},
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        return payload

    async def generate_text(
        self,
        *,
        prompt: str,
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> ChatGenerationResult:
        if not self._api_key.strip():
            raise LLMClientError("未配置 GEMINI_API_KEY，无法调用问答生成 API")

        url = f"{self._base_url}/v1beta/models/{self._model}:generateContent"
        payload = self._build_payload(
            prompt=prompt,
            temperature=temperature,
            system_instruction=system_instruction,
        )
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

        start_ts = time.perf_counter()
        last_error: Exception | None = None

        async with httpx.AsyncClient(
            timeout=self._timeout_seconds,
            transport=self._transport,
            trust_env=True,
        ) as client:
            for attempt in range(self._max_retries + 1):
                try:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code in _RETRYABLE_STATUS_CODES:
                        last_error = httpx.HTTPStatusError(
                            f"HTTP {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                        if attempt < self._max_retries:
                            await self._backoff(
                                attempt,
                                status_code=resp.status_code,
                                retry_after=resp.headers.get("Retry-After"),
                            )
                            continue
                        raise LLMClientError(
                            f"Gemini 生成请求重试后仍失败（HTTP {resp.status_code}）"
                        ) from last_error

                    resp.raise_for_status()
                    data = resp.json()
                    text = self._extract_text(data)
                    usage = self._extract_usage(data)
                    latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                    return ChatGenerationResult(
                        text=text,
                        token_usage=usage,
                        latency_ms=latency_ms,
                    )
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        await self._backoff(attempt)
                        continue
                    raise LLMClientError("Gemini 生成请求超时或网络异常") from exc
                except LLMClientError:
                    raise
                except httpx.HTTPStatusError as exc:
                    raise LLMClientError(
                        f"Gemini 生成请求失败（HTTP {exc.response.status_code}）"
                    ) from exc
                except ValueError as exc:
                    raise LLMClientError(f"Gemini 生成响应非合法 JSON：{exc}") from exc

        raise LLMClientError("Gemini 生成调用失败") from last_error

    async def stream_text(
        self,
        *,
        prompt: str,
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> AsyncIterator[ChatStreamEvent]:
        if not self._api_key.strip():
            raise LLMClientError("未配置 GEMINI_API_KEY，无法调用流式问答生成 API")

        url = f"{self._base_url}/v1beta/models/{self._model}:streamGenerateContent?alt=sse"
        payload = self._build_payload(
            prompt=prompt,
            temperature=temperature,
            system_instruction=system_instruction,
        )
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

        async with httpx.AsyncClient(
            timeout=self._timeout_seconds,
            transport=self._transport,
            trust_env=True,
        ) as client:
            for attempt in range(self._max_retries + 1):
                emitted_any = False
                try:
                    async with client.stream("POST", url, json=payload, headers=headers) as resp:
                        if resp.status_code in _RETRYABLE_STATUS_CODES:
                            if attempt < self._max_retries:
                                await self._backoff(
                                    attempt,
                                    status_code=resp.status_code,
                                    retry_after=resp.headers.get("Retry-After"),
                                )
                                continue
                            raise LLMClientError(
                                f"Gemini 流式请求重试后仍失败（HTTP {resp.status_code}）"
                            )
                        resp.raise_for_status()

                        async for line in resp.aiter_lines():
                            stripped = line.strip()
                            if not stripped or not stripped.startswith("data:"):
                                continue
                            data_str = stripped[5:].strip()
                            if not data_str or data_str == "[DONE]":
                                continue
                            try:
                                chunk_json = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            delta = self._extract_text(chunk_json, allow_empty=True)
                            usage = self._extract_usage_optional(chunk_json)
                            if delta or usage is not None:
                                emitted_any = True
                                yield ChatStreamEvent(delta=delta, token_usage=usage)
                        return
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    if not emitted_any and attempt < self._max_retries:
                        await self._backoff(attempt)
                        continue
                    raise LLMClientError("Gemini 流式生成超时或网络异常") from exc
                except LLMClientError:
                    raise
                except httpx.HTTPStatusError as exc:
                    raise LLMClientError(
                        f"Gemini 流式请求失败（HTTP {exc.response.status_code}）"
                    ) from exc

    async def _backoff(
        self,
        attempt: int,
        *,
        status_code: int | None = None,
        retry_after: str | None = None,
    ) -> None:
        delay = compute_retry_delay_seconds(
            attempt,
            base_delay_seconds=self._retry_base_delay_seconds,
            status_code=status_code,
            retry_after_header=retry_after,
        )
        if delay > 0:
            await asyncio.sleep(delay)

    @staticmethod
    def _extract_text(payload: dict[str, Any], *, allow_empty: bool = False) -> str:
        candidates = payload.get("candidates") or []
        parts_text: list[str] = []
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts_text.append(part["text"])
        joined = "".join(parts_text)
        if not joined and not allow_empty:
            raise LLMClientError("Gemini 生成响应内容为空")
        return joined

    @staticmethod
    def _extract_usage_optional(payload: dict[str, Any]) -> TokenUsage | None:
        meta = payload.get("usageMetadata")
        if not isinstance(meta, dict):
            return None
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0)
        total_tokens = int(meta.get("totalTokenCount") or (prompt_tokens + completion_tokens))
        return TokenUsage(
            prompt_tokens=max(0, prompt_tokens),
            completion_tokens=max(0, completion_tokens),
            total_tokens=max(0, total_tokens),
        )

    @classmethod
    def _extract_usage(cls, payload: dict[str, Any]) -> TokenUsage:
        return cls._extract_usage_optional(payload) or TokenUsage()
