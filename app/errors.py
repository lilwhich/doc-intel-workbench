from __future__ import annotations

from typing import Any

from fastapi import status


class AppError(Exception):
    """应用领域异常基类，统一映射到结构化 HTTP 响应。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "APP_ERROR",
        status_code: int = status.HTTP_400_BAD_REQUEST,
        details: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details


class ValidationFailedError(AppError):
    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="VALIDATION_FAILED",
            status_code=status.HTTP_400_BAD_REQUEST,
            details=details,
        )


class UnsupportedMediaTypeError(AppError):
    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="UNSUPPORTED_MEDIA_TYPE",
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            details=details,
        )


class FileTooLargeError(AppError):
    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="FILE_TOO_LARGE",
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            details=details,
        )


class NotFoundError(AppError):
    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="NOT_FOUND",
            status_code=status.HTTP_404_NOT_FOUND,
            details=details,
        )


class ConflictError(AppError):
    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="CONFLICT",
            status_code=status.HTTP_409_CONFLICT,
            details=details,
        )


class DocumentParseError(AppError):
    """文档格式损坏、加密、空文件或解析失败领域异常。"""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="DOCUMENT_PARSE_ERROR",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details=details,
        )


class OCRProviderError(DocumentParseError):
    """OCR 调用失败异常。"""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(message, details=details)
        self.code = "OCR_PROVIDER_ERROR"


class UnprocessableEntityError(AppError):
    """业务语义或清洗校验不通过（422）。"""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="UNPROCESSABLE_ENTITY",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details=details,
        )


class LLMClientError(AppError):
    """LLM 外部 API 调用、超时或结构化响应解析异常。"""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="LLM_CLIENT_ERROR",
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=details,
        )


class ExtractionError(AppError):
    """结构化抽取领域异常。"""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="EXTRACTION_ERROR",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details=details,
        )


class RetrievalError(AppError):
    """Embedding、Rerank 或检索索引领域异常。"""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message,
            code="RETRIEVAL_ERROR",
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=details,
        )
