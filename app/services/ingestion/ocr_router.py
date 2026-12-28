from __future__ import annotations

import asyncio
import base64
import io
import logging
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

import httpx
from PIL import Image
from pydantic import BaseModel, Field

from app.config import Settings
from app.errors import OCRProviderError
from app.schemas.parsing import BBox, full_page_bbox, normalize_bbox

logger = logging.getLogger(__name__)


class OCRBlockResult(BaseModel):
    text: str
    bbox: list[BBox] = Field(default_factory=list)
    confidence: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("1"))


class OCRProvider(Protocol):
    async def recognize_page(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]: ...


class StubOCRProvider:
    """确定性 OCR 替身：用于本地离线开发与单元测试，严禁虚构随机置信度。"""

    def __init__(
        self,
        *,
        page_texts: dict[int, str] | None = None,
        responder: Callable[[bytes, int], list[OCRBlockResult]] | None = None,
    ) -> None:
        self._page_texts = page_texts or {}
        self._responder = responder
        self.called_pages: list[int] = []

    async def recognize_page(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]:
        self.called_pages.append(page_num)
        if self._responder is not None:
            return self._responder(image_bytes, page_num)
        text = self._page_texts.get(page_num, f"[OCR 占位文本 - 第 {page_num} 页]")
        if not text.strip():
            return []
        return [
            OCRBlockResult(
                text=text,
                bbox=[full_page_bbox(page_num)],
                confidence=None,
            )
        ]


class GeminiOCRProvider:
    """基于异步 httpx 调用 Gemini 多模态 API 进行扫描页 OCR。"""

    _PROMPT = (
        "请准确识别图像中的全部中文、英文、数字与表格内容。"
        "若存在表格请使用标准 Markdown 表格输出，"
        "请准确区分合同中的甲/乙/丙方、形近字与勾选框（□/☑），"
        "不要编造未出现的文字，直接输出正文内容。"
    )

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def _get_client(self) -> httpx.AsyncClient:
        """懒加载复用连接池，避免多页扫描件逐页新建 TLS/代理连接引发 ConnectError。"""
        loop = asyncio.get_running_loop()
        if self._client is not None and not self._client.is_closed and self._client_loop is loop:
            return self._client
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)
        self._client = httpx.AsyncClient(
            timeout=self._timeout_seconds,
            transport=self._transport,
            limits=limits,
        )
        self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        self._client_loop = None

    async def recognize_page(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]:
        if not self._api_key:
            raise OCRProviderError("未配置 GEMINI_API_KEY，无法调用 Gemini 多模态 OCR")

        url = f"{self._base_url}/v1beta/models/{self._model}:generateContent"
        encoded = base64.b64encode(image_bytes).decode("ascii")
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": self._PROMPT},
                        {
                            "inline_data": {
                                "mime_type": "image/png",
                                "data": encoded,
                            }
                        },
                    ]
                }
            ]
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

        last_error: Exception | None = None
        client = self._get_client()
        for attempt in range(self._max_retries + 1):
            try:
                resp = await client.post(url, json=payload, headers=headers)
                retryable = resp.status_code in {429, 500, 502, 503, 504}
                if retryable and attempt < self._max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                resp.raise_for_status()
                data = resp.json()
                text = self._extract_text(data)
                if not text:
                    return []
                return [
                    OCRBlockResult(
                        text=text,
                        bbox=[full_page_bbox(page_num)],
                        confidence=None,
                    )
                ]
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
            except httpx.HTTPStatusError as exc:
                raise OCRProviderError(
                    f"Gemini OCR 请求失败（HTTP {exc.response.status_code}）"
                ) from exc
            except Exception as exc:
                raise OCRProviderError("Gemini OCR 响应解析失败") from exc

        raise OCRProviderError("Gemini OCR 请求超时或网络异常") from last_error

    @staticmethod
    def _extract_text(payload: dict) -> str:
        candidates = payload.get("candidates") or []
        parts_text: list[str] = []
        for candidate in candidates:
            content = candidate.get("content") or {}
            for part in content.get("parts") or []:
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    parts_text.append(text.strip())
        return "\n".join(parts_text).strip()


class RapidOCRProvider:
    """可选轻量 RapidOCR 适配器，仅在显式配置时延迟加载。"""

    def __init__(self) -> None:
        self._engine = None

    def _get_engine(self):
        if self._engine is None:
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
            except ImportError as exc:
                raise OCRProviderError(
                    "未安装可选依赖 rapidocr-onnxruntime，请安装 [ocr] 扩展或切换 OCR_PROVIDER"
                ) from exc
            self._engine = RapidOCR()
        return self._engine

    async def recognize_page(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]:
        return await asyncio.to_thread(self._recognize_sync, image_bytes, page_num)

    def _recognize_sync(self, image_bytes: bytes, page_num: int) -> list[OCRBlockResult]:
        engine = self._get_engine()
        with Image.open(io.BytesIO(image_bytes)) as img:
            width, height = img.size

        result, _ = engine(image_bytes)
        if not result:
            return []

        blocks: list[OCRBlockResult] = []
        for item in result:
            box_points, text, score = item[0], item[1], item[2]
            cleaned = str(text).strip()
            if not cleaned:
                continue
            xs = [float(p[0]) for p in box_points]
            ys = [float(p[1]) for p in box_points]
            bbox = normalize_bbox(page_num, min(xs), min(ys), max(xs), max(ys), width, height)
            conf: Decimal | None = None
            if score is not None:
                clamped = max(0.0, min(1.0, float(score)))
                conf = Decimal(str(clamped)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            blocks.append(
                OCRBlockResult(
                    text=cleaned,
                    bbox=[bbox] if bbox is not None else [full_page_bbox(page_num)],
                    confidence=conf,
                )
            )
        return blocks


def create_ocr_provider(settings: Settings) -> OCRProvider:
    provider_name = settings.ocr_provider.strip().lower()
    if provider_name == "gemini":
        return GeminiOCRProvider(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            base_url=settings.gemini_base_url,
            timeout_seconds=settings.ocr_timeout_seconds,
            max_retries=settings.ocr_max_retries,
        )
    if provider_name == "rapidocr":
        return RapidOCRProvider()
    if settings.gemini_api_key.strip():
        logger.warning(
            "GEMINI_API_KEY is configured while OCR_PROVIDER=%r; falling back to "
            "StubOCRProvider (scanned PDF pages will produce placeholder text). "
            "Set OCR_PROVIDER=gemini or rapidocr for real OCR.",
            settings.ocr_provider,
        )
    return StubOCRProvider()
