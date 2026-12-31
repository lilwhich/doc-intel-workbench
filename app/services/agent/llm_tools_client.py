from __future__ import annotations

import asyncio
import time
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from app.config import Settings
from app.errors import LLMClientError
from app.schemas.extraction import TokenUsage
from app.services.llm_retry import compute_retry_delay_seconds

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class ToolCallRequest(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)


class AgentTurnResponse(BaseModel):
    text: str = ""
    function_calls: list[ToolCallRequest] = Field(default_factory=list)
    raw_model_content: dict[str, Any] = Field(default_factory=dict)
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: int = Field(default=0, ge=0)


class ToolCallingProvider(Protocol):
    async def generate_turn(
        self,
        *,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
        temperature: float = 0.0,
    ) -> AgentTurnResponse: ...


class GeminiToolCallingClient:
    """
    基于原生 httpx.AsyncClient 的 Gemini Function Calling 多轮工具对话客户端。
    - 原生支持 tools.functionDeclarations / functionCall / functionResponse；
    - 完整保留模型返回的 raw_model_content（含 Gemini 3.x 可能的 thoughtSignature）；
    - 显式超时、最多 2 次指数退避重试与跨步 Token 统计，零黑盒编排框架。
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
    ) -> GeminiToolCallingClient:
        return cls(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            base_url=settings.gemini_base_url,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            retry_base_delay_seconds=settings.llm_retry_base_delay_seconds,
            transport=transport,
        )

    async def generate_turn(
        self,
        *,
        contents: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_instruction: str | None = None,
        temperature: float = 0.0,
    ) -> AgentTurnResponse:
        if not self._api_key.strip():
            raise LLMClientError("未配置 GEMINI_API_KEY，无法调用 Agent 工具对话 API")

        url = f"{self._base_url}/v1beta/models/{self._model}:generateContent"
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if tools:
            payload["tools"] = [{"functionDeclarations": tools}]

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
                            f"Gemini 工具调用请求重试后仍失败（HTTP {resp.status_code}）"
                        ) from last_error

                    resp.raise_for_status()
                    data = resp.json()
                    latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                    return self._parse_response(data, latency_ms=latency_ms)
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        await self._backoff(attempt)
                        continue
                    raise LLMClientError("Gemini 工具调用请求超时或网络异常") from exc
                except LLMClientError:
                    raise
                except httpx.HTTPStatusError as exc:
                    raise LLMClientError(
                        f"Gemini 工具调用请求失败（HTTP {exc.response.status_code}）"
                    ) from exc
                except ValueError as exc:
                    raise LLMClientError(f"Gemini 工具调用响应非合法 JSON：{exc}") from exc

        raise LLMClientError("Gemini 工具调用失败") from last_error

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
    def _parse_response(payload: dict[str, Any], *, latency_ms: int) -> AgentTurnResponse:
        candidates = payload.get("candidates") or []
        if not candidates or not isinstance(candidates[0], dict):
            raise LLMClientError("Gemini 工具调用响应缺少有效 candidates")

        content = candidates[0].get("content")
        if not isinstance(content, dict):
            content = {"role": "model", "parts": []}
        parts = content.get("parts")
        if not isinstance(parts, list):
            parts = []

        text_parts: list[str] = []
        function_calls: list[ToolCallRequest] = []

        for part in parts:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str) and part["text"]:
                text_parts.append(part["text"])
            fc = part.get("functionCall")
            if isinstance(fc, dict) and isinstance(fc.get("name"), str):
                raw_args = fc.get("args")
                args_dict = raw_args if isinstance(raw_args, dict) else {}
                function_calls.append(ToolCallRequest(name=fc["name"], args=args_dict))

        meta = payload.get("usageMetadata") or {}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0)
        total_tokens = int(meta.get("totalTokenCount") or (prompt_tokens + completion_tokens))

        raw_model_content = {
            "role": content.get("role") or "model",
            "parts": parts,
        }

        return AgentTurnResponse(
            text="".join(text_parts),
            function_calls=function_calls,
            raw_model_content=raw_model_content,
            token_usage=TokenUsage(
                prompt_tokens=max(0, prompt_tokens),
                completion_tokens=max(0, completion_tokens),
                total_tokens=max(0, total_tokens),
            ),
            latency_ms=latency_ms,
        )
