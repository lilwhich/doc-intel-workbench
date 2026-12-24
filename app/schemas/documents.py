from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.parsing import BBox

DocCategory = Literal["contract", "policy", "financial_report", "other"]
DocStatus = Literal[
    "PENDING",
    "PARSING",
    "PARSED",
    "EXTRACTING",
    "NEEDS_REVIEW",
    "EXTRACTED",
    "INDEXING",
    "INDEXED",
    "FAILED",
]
FileType = Literal["pdf", "docx", "xlsx"]


class DocumentUploadResponse(BaseModel):
    doc_id: uuid.UUID
    file_name: str
    file_type: FileType
    file_hash: str
    doc_category: DocCategory
    status: DocStatus
    deduplicated: bool = False


class DocumentSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    file_name: str
    file_type: FileType
    file_hash: str
    doc_category: DocCategory
    file_size_bytes: int
    page_count: int
    is_scanned: bool
    status: DocStatus
    error_message: str | None = None
    version: int
    chunk_count: int = 0
    created_at: datetime
    updated_at: datetime


class DocumentListResponse(BaseModel):
    items: list[DocumentSummary]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class DocumentChunkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    doc_id: uuid.UUID
    chunk_index: int
    section_title: str
    chunk_type: str
    context_prefix: str
    content: str
    page_num: int
    bbox: list[BBox]
    ocr_confidence: Decimal | None = None
    chroma_id: str | None = None
    created_at: datetime


class DocumentChunksListResponse(BaseModel):
    doc_id: uuid.UUID
    total: int = Field(ge=0)
    items: list[DocumentChunkResponse]


class DocumentRetryResponse(BaseModel):
    doc_id: uuid.UUID
    status: DocStatus
    version: int
