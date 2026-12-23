from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.documents import DocStatus
from app.schemas.parsing import BBox

ReviewStatus = Literal["OPEN", "RESOLVED", "REJECTED"]
TriggerTier = Literal["TIER1_RULE", "TIER2_GROUNDING", "TIER3_OCR_OR_CONSISTENCY"]
LineageStatus = Literal["SUCCESS", "WARNING", "FAILED"]


class LineageLogItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    doc_id: uuid.UUID
    target_table: str
    record_id: uuid.UUID
    field_name: str
    raw_key: str | None = None
    raw_value: str | None = None
    cleaned_value: str | None = None
    applied_rules: list[str] = Field(default_factory=list)
    status: LineageStatus
    error_reason: str | None = None
    created_at: datetime


class AuditLogItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    review_id: uuid.UUID
    doc_id: uuid.UUID
    target_table: str
    record_id: uuid.UUID
    field_name: str
    before_value: str | None = None
    after_value: str | None = None
    operator: str
    vector_synced: bool = False
    created_at: datetime


class ReviewQueueSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    doc_id: uuid.UUID
    target_table: str
    record_id: uuid.UUID
    field_name: str
    extracted_value: str | None = None
    raw_value: str | None = None
    evidence_quote: str | None = None
    evidence_bbox: list[BBox] = Field(default_factory=list)
    trigger_tier: TriggerTier
    trigger_reason: str
    fuzzy_score: Decimal | None = None
    ocr_score: Decimal | None = None
    status: ReviewStatus
    resolved_value: str | None = None
    reviewer_note: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class ReviewQueueListResponse(BaseModel):
    items: list[ReviewQueueSummary]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class ReviewQueueDetailResponse(BaseModel):
    review: ReviewQueueSummary
    ledger_snapshot: dict[str, Any] | None = None
    lineage_logs: list[LineageLogItem] = Field(default_factory=list)


class ReviewResolveRequest(BaseModel):
    resolved_value: str = Field(min_length=1)
    reviewer_note: str | None = None
    operator: str = Field(min_length=1, max_length=128)


class ReviewRejectRequest(BaseModel):
    reviewer_note: str | None = None
    operator: str = Field(min_length=1, max_length=128)


class ReviewActionResponse(BaseModel):
    review: ReviewQueueSummary
    audit_log: AuditLogItem
    ledger_review_status: str | None = None
    document_status: DocStatus
    remaining_open_reviews: int = Field(ge=0)


class DocumentLineageResponse(BaseModel):
    doc_id: uuid.UUID
    total: int = Field(ge=0)
    items: list[LineageLogItem] = Field(default_factory=list)


class DocumentAuditsResponse(BaseModel):
    doc_id: uuid.UUID
    total: int = Field(ge=0)
    items: list[AuditLogItem] = Field(default_factory=list)
