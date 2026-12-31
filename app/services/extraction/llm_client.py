from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.errors import LLMClientError
from app.schemas.extraction import LLMCallResult, TokenUsage
from app.services.llm_retry import compute_retry_delay_seconds

T = TypeVar("T", bound=BaseModel)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


class StructuredLLMClient(Protocol):
    async def generate_structured(
        self,
        *,
        prompt: str,
        response_model: type[T],
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> LLMCallResult[T]: ...


def _resolve_gemini_schema(
    node: dict[str, Any],
    defs: dict[str, Any],
) -> dict[str, Any]:
    """将 Pydantic v2 JSON Schema 裁剪为 Gemini responseSchema 兼容子集。"""
    if "$ref" in node:
        ref_path = str(node["$ref"])
        ref_name = ref_path.rsplit("/", 1)[-1]
        if ref_name in defs:
            return _resolve_gemini_schema(defs[ref_name], defs)

    if "anyOf" in node:
        variants = [v for v in node["anyOf"] if v.get("type") != "null"]
        if variants:
            resolved = _resolve_gemini_schema(variants[0], defs)
            if len(variants) < len(node["anyOf"]):
                resolved["nullable"] = True
            return resolved

    schema_type = node.get("type")
    result: dict[str, Any] = {}
    if schema_type == "object":
        result["type"] = "OBJECT"
        raw_props = node.get("properties") or {}
        result["properties"] = {
            k: _resolve_gemini_schema(v, defs) for k, v in raw_props.items()
        }
        if "required" in node:
            result["required"] = list(node["required"])
    elif schema_type == "array":
        result["type"] = "ARRAY"
        items = node.get("items") or {}
        result["items"] = _resolve_gemini_schema(items, defs)
    elif schema_type == "string":
        result["type"] = "STRING"
        if "enum" in node:
            result["enum"] = list(node["enum"])
    elif schema_type == "integer":
        result["type"] = "INTEGER"
    elif schema_type == "number":
        result["type"] = "NUMBER"
    elif schema_type == "boolean":
        result["type"] = "BOOLEAN"
    else:
        result["type"] = "STRING"

    if "description" in node and isinstance(node["description"], str):
        result["description"] = node["description"]

    return result


def build_gemini_response_schema(response_model: type[BaseModel]) -> dict[str, Any]:
    raw_schema = response_model.model_json_schema()
    defs = raw_schema.get("$defs") or {}
    return _resolve_gemini_schema(raw_schema, defs)


class GeminiLLMClient:
    """
    基于原生 httpx.AsyncClient 调用 Gemini REST API 的轻量结构化输出客户端。
    集中控制超时、指数退避重试、Pydantic v2 强契约校验、Token 统计与耗时记录。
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
    ) -> GeminiLLMClient:
        return cls(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            base_url=settings.gemini_base_url,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            retry_base_delay_seconds=settings.llm_retry_base_delay_seconds,
            transport=transport,
        )

    async def generate_structured(
        self,
        *,
        prompt: str,
        response_model: type[T],
        temperature: float = 0.0,
        system_instruction: str | None = None,
    ) -> LLMCallResult[T]:
        if not self._api_key.strip():
            raise LLMClientError("未配置 GEMINI_API_KEY，无法调用 Gemini 结构化抽取 API")

        url = f"{self._base_url}/v1beta/models/{self._model}:generateContent"
        response_schema = build_gemini_response_schema(response_model)
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": prompt}],
                }
            ],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
                "responseSchema": response_schema,
            },
        }
        if system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": system_instruction}],
            }

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

        start_ts = time.perf_counter()
        last_error: Exception | None = None

        async with httpx.AsyncClient(
            timeout=self._timeout_seconds,
            transport=self._transport,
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
                            f"Gemini API 请求在重试后仍失败（HTTP {resp.status_code}）"
                        ) from last_error

                    resp.raise_for_status()
                    raw_body = resp.json()
                    raw_text = self._extract_candidate_text(raw_body)
                    parsed_obj = self._parse_and_validate(raw_text, response_model)
                    usage = self._extract_token_usage(raw_body)
                    latency_ms = max(0, int((time.perf_counter() - start_ts) * 1000))
                    return LLMCallResult(
                        data=parsed_obj,
                        token_usage=usage,
                        latency_ms=latency_ms,
                    )
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        await self._backoff(attempt)
                        continue
                    raise LLMClientError("Gemini API 请求超时或网络异常") from exc
                except LLMClientError:
                    raise
                except httpx.HTTPStatusError as exc:
                    raise LLMClientError(
                        f"Gemini API 请求被拒绝（HTTP {exc.response.status_code}）"
                    ) from exc
                except ValueError as exc:
                    raise LLMClientError(f"Gemini API 响应非合法 JSON：{exc}") from exc

        raise LLMClientError("Gemini API 调用失败") from last_error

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
    def _extract_candidate_text(payload: dict[str, Any]) -> str:
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise LLMClientError("Gemini API 响应缺少 candidates 内容")
        first = candidates[0] if isinstance(candidates[0], dict) else {}
        content = first.get("content") if isinstance(first.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        texts = [
            part["text"].strip()
            for part in parts
            if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip()
        ]
        if not texts:
            raise LLMClientError("Gemini API 响应文本为空")
        return "\n".join(texts).strip()

    @staticmethod
    def _parse_and_validate(raw_text: str, response_model: type[T]) -> T:
        cleaned = raw_text.strip()
        fence_match = _CODE_FENCE_RE.match(cleaned)
        if fence_match:
            cleaned = fence_match.group(1).strip()
        try:
            decoded = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise LLMClientError(f"LLM 返回内容不是合法 JSON：{exc.msg}") from exc
        try:
            return response_model.model_validate(decoded)
        except ValidationError as exc:
            raise LLMClientError(
                f"LLM 返回 JSON 不符合强契约 Schema：{exc.error_count()} 处校验错误"
            ) from exc

    @staticmethod
    def _extract_token_usage(payload: dict[str, Any]) -> TokenUsage:
        meta = payload.get("usageMetadata")
        if not isinstance(meta, dict):
            return TokenUsage()
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0)
        total_tokens = int(meta.get("totalTokenCount") or (prompt_tokens + completion_tokens))
        return TokenUsage(
            prompt_tokens=max(0, prompt_tokens),
            completion_tokens=max(0, completion_tokens),
            total_tokens=max(0, total_tokens),
        )
