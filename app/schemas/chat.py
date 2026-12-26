from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.documents import DocCategory
from app.schemas.extraction import TokenUsage
from app.schemas.parsing import BBox

ChatMode = Literal["rag", "agent"]
RequestMode = Literal["rag", "agent", "auto"]
RouteType = Literal["RAG_ONLY", "SQL_ONLY", "HYBRID_AGENT", "REFUSED"]
RefusalLayer = Literal["LAYER1_RERANK_GATE", "LAYER2_LLM_ABSTAIN"]


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    mode: RequestMode = "rag"
    doc_ids: list[uuid.UUID] | None = None
    doc_category: DocCategory | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)

    @field_validator("question")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("问题不能为空或全空白")
        return cleaned


class CitationItem(BaseModel):
    cite_key: str
    chunk_id: uuid.UUID | None = None
    doc_id: uuid.UUID | None = None
    file_name: str | None = None
    page_num: int | None = None
    section_title: str | None = None
    bbox: list[BBox] = Field(default_factory=list)
    quote: str = ""
    verified: bool
    fuzzy_score: float | None = None
    drop_reason: str | None = None


class CitationsSummary(BaseModel):
    citations: list[CitationItem] = Field(default_factory=list)
    is_refused: bool = False
    refusal_layer: RefusalLayer | None = None
    verified_count: int = 0
    dropped_count: int = 0
    uncited_answer: bool = False
    sentence_verified_count: int = 0
    sentence_dropped_count: int = 0


class ToolCallTraceItem(BaseModel):
    step: int = Field(ge=1)
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: str  # SUCCESS | BLOCKED | ERROR
    latency_ms: int = Field(default=0, ge=0)
    summary: str = ""
    sql_preview: str | None = None
    row_count: int | None = None
    blocked_by_guard: bool = False


class SQLResultSnapshot(BaseModel):
    intent: str = ""
    sql: str
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = Field(default=0, ge=0)
    truncated: bool = False
    semantic_warnings: list[dict[str, Any]] = Field(default_factory=list)


class ChatResponse(BaseModel):
    trace_id: uuid.UUID
    answer: str
    mode: ChatMode = "rag"
    route_type: RouteType
    is_refused: bool
    refusal_layer: RefusalLayer | None = None
    citations: list[CitationItem] = Field(default_factory=list)
    verified_count: int = 0
    dropped_count: int = 0
    uncited_answer: bool = False
    tool_calls: list[ToolCallTraceItem] = Field(default_factory=list)
    sql_results: list[SQLResultSnapshot] = Field(default_factory=list)
    steps_used: int = Field(default=0, ge=0)
    fuse_triggered: str | None = None
    latency_ms: int = Field(ge=0)
    ttft_ms: int = Field(ge=0)
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    router_decision: dict[str, Any] | None = None


class DocumentIndexResponse(BaseModel):
    doc_id: uuid.UUID
    status: str
    indexed_chunks: int = Field(ge=0)
    has_structured_summary: bool = False
    vector_synced_audits: int = Field(default=0, ge=0)


class DocumentDeleteResponse(BaseModel):
    doc_id: uuid.UUID
    deleted: bool = True
    removed_chunks: int = Field(default=0, ge=0)


class QueryTraceItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    trace_id: uuid.UUID
    question: str
    route_type: str
    retrieval_debug: dict[str, Any] = Field(default_factory=dict)
    sql_debug: dict[str, Any] = Field(default_factory=dict)
    citation_debug: dict[str, Any] = Field(default_factory=dict)
    latency_ms: int
    token_usage: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class QueryTraceListResponse(BaseModel):
    items: list[QueryTraceItem]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)
