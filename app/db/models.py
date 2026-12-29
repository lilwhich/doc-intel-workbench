from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("file_hash", name="uq_documents_file_hash"),
        CheckConstraint("length(btrim(file_name)) > 0", name="ck_documents_file_name_nonempty"),
        CheckConstraint("file_type IN ('pdf', 'docx', 'xlsx')", name="ck_documents_file_type"),
        CheckConstraint("file_hash ~ '^[0-9a-f]{64}$'", name="ck_documents_file_hash_hex"),
        CheckConstraint(
            "doc_category IN ('contract', 'policy', 'financial_report', 'other')",
            name="ck_documents_doc_category",
        ),
        CheckConstraint("file_size_bytes > 0", name="ck_documents_file_size_positive"),
        CheckConstraint("page_count >= 0", name="ck_documents_page_count_nonneg"),
        CheckConstraint(
            "status IN ('PENDING', 'PARSING', 'PARSED', 'EXTRACTING', "
            "'NEEDS_REVIEW', 'EXTRACTED', 'INDEXING', 'INDEXED', 'FAILED')",
            name="ck_documents_status",
        ),
        CheckConstraint("length(btrim(storage_path)) > 0", name="ck_documents_storage_path"),
        CheckConstraint("version >= 1", name="ck_documents_version_positive"),
        Index("idx_documents_status", "status"),
        Index("idx_documents_doc_category", "doc_category"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    file_name: Mapped[str] = mapped_column(Text, nullable=False)
    file_type: Mapped[str] = mapped_column(String(16), nullable=False)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    doc_category: Mapped[str] = mapped_column(
        String(32), nullable=False, default="other", server_default=text("'other'")
    )
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    page_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    is_scanned: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    storage_path: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    chunks: Mapped[list[DocumentChunk]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("doc_id", "chunk_index", name="uq_document_chunks_doc_chunk_index"),
        UniqueConstraint("chroma_id", name="uq_document_chunks_chroma_id"),
        CheckConstraint("chunk_index >= 0", name="ck_document_chunks_chunk_index"),
        CheckConstraint(
            "chunk_type IN ('text', 'table', 'ocr_block', 'structured_summary')",
            name="ck_document_chunks_chunk_type",
        ),
        CheckConstraint("length(btrim(content)) > 0", name="ck_document_chunks_content"),
        CheckConstraint("page_num >= 1", name="ck_document_chunks_page_num"),
        CheckConstraint("is_valid_bbox_jsonb(bbox)", name="ck_document_chunks_bbox_valid"),
        CheckConstraint(
            "ocr_confidence IS NULL OR (ocr_confidence >= 0 AND ocr_confidence <= 1)",
            name="ck_document_chunks_ocr_confidence",
        ),
        Index("idx_document_chunks_doc_id", "doc_id"),
        Index("idx_document_chunks_chunk_type", "chunk_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    section_title: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    chunk_type: Mapped[str] = mapped_column(String(32), nullable=False)
    context_prefix: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    page_num: Mapped[int] = mapped_column(Integer, nullable=False)
    bbox: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    ocr_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    chroma_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    table_group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    document: Mapped[Document] = relationship(back_populates="chunks")


class ContractLedger(Base):
    __tablename__ = "contract_ledger"
    __table_args__ = (
        UniqueConstraint("source_doc_id", name="uq_contract_ledger_source_doc_id"),
        CheckConstraint(
            "tax_rate IS NULL OR (tax_rate >= 0 AND tax_rate <= 1)",
            name="ck_contract_ledger_tax_rate",
        ),
        CheckConstraint(
            "review_status IN ('AUTO_APPROVED', 'PENDING_REVIEW', 'MANUALLY_APPROVED', 'REJECTED')",
            name="ck_contract_ledger_review_status",
        ),
        CheckConstraint(
            "start_date IS NULL OR end_date IS NULL OR end_date >= start_date",
            name="ck_contract_ledger_date_order",
        ),
        Index("idx_contract_ledger_review_status", "review_status"),
        Index("idx_contract_ledger_contract_amount", "contract_amount"),
        Index("idx_contract_ledger_dates", "start_date", "end_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    source_doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    contract_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    contract_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    party_a: Mapped[str | None] = mapped_column(Text, nullable=True)
    party_b: Mapped[str | None] = mapped_column(Text, nullable=True)
    contract_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tax_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    payment_terms: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="PENDING_REVIEW",
        server_default=text("'PENDING_REVIEW'"),
    )
    field_evidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class FinancialMetricsLedger(Base):
    __tablename__ = "financial_metrics_ledger"
    __table_args__ = (
        UniqueConstraint(
            "source_doc_id",
            "entity_name",
            "fiscal_period",
            "metric_name",
            name="uq_financial_metrics_unique",
        ),
        CheckConstraint(
            "review_status IN ('AUTO_APPROVED', 'PENDING_REVIEW', 'MANUALLY_APPROVED', 'REJECTED')",
            name="ck_financial_metrics_review_status",
        ),
        Index(
            "idx_financial_metrics_entity_period_metric",
            "entity_name",
            "fiscal_period",
            "metric_name",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    source_doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    entity_name: Mapped[str] = mapped_column(Text, nullable=False)
    entity_name_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    fiscal_period: Mapped[str] = mapped_column(String(64), nullable=False)
    metric_name: Mapped[str] = mapped_column(Text, nullable=False)
    metric_name_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    metric_value: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    metric_unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    review_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="PENDING_REVIEW",
        server_default=text("'PENDING_REVIEW'"),
    )
    field_evidence: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CleaningLineageLog(Base):
    __tablename__ = "cleaning_lineage_logs"
    __table_args__ = (
        CheckConstraint("status IN ('SUCCESS', 'WARNING', 'FAILED')", name="ck_lineage_status"),
        Index("idx_cleaning_lineage_doc_record", "doc_id", "record_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_table: Mapped[str] = mapped_column(String(64), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    field_name: Mapped[str] = mapped_column(String(128), nullable=False)
    raw_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    cleaned_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied_rules: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ReviewQueueItem(Base):
    __tablename__ = "review_queue"
    __table_args__ = (
        CheckConstraint(
            "trigger_tier IN ('TIER1_RULE', 'TIER2_GROUNDING', 'TIER3_OCR_OR_CONSISTENCY')",
            name="ck_review_queue_trigger_tier",
        ),
        CheckConstraint(
            "status IN ('OPEN', 'RESOLVED', 'REJECTED')",
            name="ck_review_queue_status",
        ),
        CheckConstraint(
            "is_valid_bbox_jsonb(evidence_bbox)",
            name="ck_review_queue_evidence_bbox_valid",
        ),
        Index("idx_review_queue_status_created_at", "status", text("created_at DESC")),
        Index("idx_review_queue_doc_id", "doc_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_table: Mapped[str] = mapped_column(String(64), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    field_name: Mapped[str] = mapped_column(String(128), nullable=False)
    extracted_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_bbox: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    trigger_tier: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_reason: Mapped[str] = mapped_column(Text, nullable=False)
    fuzzy_score: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    ocr_score: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="OPEN", server_default=text("'OPEN'")
    )
    resolved_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("idx_audit_logs_doc_created_at", "doc_id", text("created_at DESC")),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    review_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_queue.id", ondelete="CASCADE"),
        nullable=False,
    )
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_table: Mapped[str] = mapped_column(String(64), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    field_name: Mapped[str] = mapped_column(String(128), nullable=False)
    before_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    operator: Mapped[str] = mapped_column(String(128), nullable=False)
    vector_synced: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class QueryTrace(Base):
    __tablename__ = "query_traces"
    __table_args__ = (
        CheckConstraint("latency_ms >= 0", name="ck_query_traces_latency"),
        Index("idx_query_traces_created_at", text("created_at DESC")),
    )

    trace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    route_type: Mapped[str] = mapped_column(String(64), nullable=False)
    retrieval_debug: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    sql_debug: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    citation_debug: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    token_usage: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
