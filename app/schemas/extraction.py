from __future__ import annotations

from decimal import Decimal
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T", bound=BaseModel)


class TokenUsage(BaseModel):
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)

    def add(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )


class LLMCallResult(BaseModel, Generic[T]):
    data: T
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: int = Field(default=0, ge=0)


class LLMExtractedField(BaseModel):
    """
    LLM 结构化抽取强契约：
    严禁出现 bbox 或 confidence 字段，坐标与置信度完全由后端确定性计算。
    """

    model_config = ConfigDict(extra="forbid")

    raw_key: str = Field(min_length=1)
    raw_value: str
    evidence_quote: str = ""
    source_chunk_index: int


class LLMContractExtractionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[LLMExtractedField] = Field(default_factory=list)


class LLMFinancialMetricRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[LLMExtractedField] = Field(default_factory=list)


class LLMReportExtractionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metrics: list[LLMFinancialMetricRecord] = Field(default_factory=list)


class ChunkSourceRef(BaseModel):
    """后端从 document_chunks 加载的切片只读引用，用于 Prompt 构造与坐标反查。"""

    chunk_index: int = Field(ge=0)
    chunk_type: str
    section_title: str = ""
    content: str
    page_num: int = Field(ge=1)
    bbox: list[dict[str, Any]] = Field(default_factory=list)
    ocr_confidence: Decimal | None = None


class AnchoredFieldExtraction(BaseModel):
    """后端完成 chunk_index -> bbox / ocr_confidence 确定性反查后的字段抽取结果。"""

    raw_key: str
    raw_value: str
    evidence_quote: str = ""
    source_chunk_index: int
    source_chunk_valid: bool = True
    source_chunk_type: str | None = None
    source_section_title: str = ""
    source_chunk_content: str | None = None
    evidence_bbox: list[dict[str, Any]] = Field(default_factory=list)
    ocr_confidence: Decimal | None = None
    second_sample_value: str | None = None
    dual_sampled: bool = False


class ExtractedRecordBundle(BaseModel):
    fields: list[AnchoredFieldExtraction] = Field(default_factory=list)


class DocumentExtractionResult(BaseModel):
    doc_category: str
    records: list[ExtractedRecordBundle] = Field(default_factory=list)
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: int = Field(default=0, ge=0)
    dual_sample_triggered: bool = False
