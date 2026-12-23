-- 001_init.sql
-- PostgreSQL 16 核心表初始化迁移脚本（幂等可重复执行）
-- 严格遵守 docs/00-project-rules.md 与 docs/01-m1-ingestion-pipeline.md

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 统一校验 bbox JSONB 数组不变量：
-- 1. 必须是 JSON 数组（允许空数组 []）
-- 2. 每个元素必须是包含 page(int>=1), x0, y0, x1, y1 的对象
-- 3. 坐标归一化在 [0.0, 1.0]，且满足 x0 < x1, y0 < y1
CREATE OR REPLACE FUNCTION is_valid_bbox_jsonb(data JSONB)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
    elem JSONB;
    v_page NUMERIC;
    v_x0 DOUBLE PRECISION;
    v_y0 DOUBLE PRECISION;
    v_x1 DOUBLE PRECISION;
    v_y1 DOUBLE PRECISION;
BEGIN
    IF data IS NULL OR jsonb_typeof(data) <> 'array' THEN
        RETURN FALSE;
    END IF;

    FOR elem IN SELECT * FROM jsonb_array_elements(data)
    LOOP
        IF jsonb_typeof(elem) <> 'object' THEN
            RETURN FALSE;
        END IF;

        IF NOT (
            elem ? 'page'
            AND elem ? 'x0'
            AND elem ? 'y0'
            AND elem ? 'x1'
            AND elem ? 'y1'
        ) THEN
            RETURN FALSE;
        END IF;

        IF jsonb_typeof(elem->'page') <> 'number'
            OR jsonb_typeof(elem->'x0') <> 'number'
            OR jsonb_typeof(elem->'y0') <> 'number'
            OR jsonb_typeof(elem->'x1') <> 'number'
            OR jsonb_typeof(elem->'y1') <> 'number'
        THEN
            RETURN FALSE;
        END IF;

        v_page := (elem->>'page')::NUMERIC;
        IF v_page < 1 OR v_page <> trunc(v_page) THEN
            RETURN FALSE;
        END IF;

        v_x0 := (elem->>'x0')::DOUBLE PRECISION;
        v_y0 := (elem->>'y0')::DOUBLE PRECISION;
        v_x1 := (elem->>'x1')::DOUBLE PRECISION;
        v_y1 := (elem->>'y1')::DOUBLE PRECISION;

        IF v_x0 < 0.0 OR v_x0 > 1.0
            OR v_y0 < 0.0 OR v_y0 > 1.0
            OR v_x1 < 0.0 OR v_x1 > 1.0
            OR v_y1 < 0.0 OR v_y1 > 1.0
            OR NOT (v_x0 < v_x1)
            OR NOT (v_y0 < v_y1)
        THEN
            RETURN FALSE;
        END IF;
    END LOOP;

    RETURN TRUE;
END;
$$;

-- 1. 文档主表、去重与异步状态机
CREATE TABLE IF NOT EXISTS documents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    file_name TEXT NOT NULL CHECK (length(btrim(file_name)) > 0),
    file_type VARCHAR(16) NOT NULL CHECK (file_type IN ('pdf', 'docx', 'xlsx')),
    file_hash CHAR(64) NOT NULL,
    doc_category VARCHAR(32) NOT NULL DEFAULT 'other'
        CHECK (doc_category IN ('contract', 'policy', 'financial_report', 'other')),
    file_size_bytes BIGINT NOT NULL CHECK (file_size_bytes > 0),
    page_count INTEGER NOT NULL DEFAULT 0 CHECK (page_count >= 0),
    is_scanned BOOLEAN NOT NULL DEFAULT FALSE,
    status VARCHAR(32) NOT NULL DEFAULT 'PENDING'
        CHECK (status IN (
            'PENDING',
            'PARSING',
            'PARSED',
            'EXTRACTING',
            'NEEDS_REVIEW',
            'INDEXED',
            'FAILED'
        )),
    error_message TEXT,
    storage_path TEXT NOT NULL CHECK (length(btrim(storage_path)) > 0),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_documents_file_hash UNIQUE (file_hash),
    CONSTRAINT ck_documents_file_hash_hex CHECK (file_hash ~ '^[0-9a-f]{64}$')
);

CREATE INDEX IF NOT EXISTS idx_documents_status ON documents (status);
CREATE INDEX IF NOT EXISTS idx_documents_doc_category ON documents (doc_category);

-- 2. 切分块元数据与原页高亮坐标
CREATE TABLE IF NOT EXISTS document_chunks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_id UUID NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL CHECK (chunk_index >= 0),
    section_title TEXT NOT NULL DEFAULT '',
    chunk_type VARCHAR(32) NOT NULL
        CHECK (chunk_type IN ('text', 'table', 'ocr_block', 'structured_summary')),
    context_prefix TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL CHECK (length(btrim(content)) > 0),
    page_num INTEGER NOT NULL CHECK (page_num >= 1),
    bbox JSONB NOT NULL DEFAULT '[]'::jsonb,
    ocr_confidence NUMERIC(4, 3)
        CHECK (ocr_confidence IS NULL OR (ocr_confidence >= 0 AND ocr_confidence <= 1)),
    chroma_id VARCHAR(128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_document_chunks_doc_chunk_index UNIQUE (doc_id, chunk_index),
    CONSTRAINT uq_document_chunks_chroma_id UNIQUE (chroma_id),
    CONSTRAINT ck_document_chunks_bbox_valid CHECK (is_valid_bbox_jsonb(bbox))
);

CREATE INDEX IF NOT EXISTS idx_document_chunks_doc_id ON document_chunks (doc_id);
CREATE INDEX IF NOT EXISTS idx_document_chunks_chunk_type ON document_chunks (chunk_type);

-- 3. 合同业务结构化台账
CREATE TABLE IF NOT EXISTS contract_ledger (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source_doc_id UUID NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    contract_no VARCHAR(128),
    contract_name TEXT,
    party_a TEXT,
    party_b TEXT,
    contract_amount NUMERIC(18, 2),
    currency VARCHAR(16),
    tax_rate NUMERIC(5, 4) CHECK (tax_rate IS NULL OR (tax_rate >= 0 AND tax_rate <= 1)),
    start_date DATE,
    end_date DATE,
    payment_terms TEXT,
    review_status VARCHAR(32) NOT NULL DEFAULT 'PENDING_REVIEW'
        CHECK (review_status IN ('AUTO_APPROVED', 'PENDING_REVIEW', 'MANUALLY_APPROVED')),
    field_evidence JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(field_evidence) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_contract_ledger_source_doc_id UNIQUE (source_doc_id),
    CONSTRAINT ck_contract_ledger_date_order
        CHECK (start_date IS NULL OR end_date IS NULL OR end_date >= start_date)
);

CREATE INDEX IF NOT EXISTS idx_contract_ledger_review_status ON contract_ledger (review_status);
CREATE INDEX IF NOT EXISTS idx_contract_ledger_contract_amount ON contract_ledger (contract_amount);
CREATE INDEX IF NOT EXISTS idx_contract_ledger_dates ON contract_ledger (start_date, end_date);

-- 4. 报表/经营指标结构化台账
CREATE TABLE IF NOT EXISTS financial_metrics_ledger (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source_doc_id UUID NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    entity_name TEXT NOT NULL CHECK (length(btrim(entity_name)) > 0),
    fiscal_period VARCHAR(64) NOT NULL CHECK (length(btrim(fiscal_period)) > 0),
    metric_name TEXT NOT NULL CHECK (length(btrim(metric_name)) > 0),
    metric_value NUMERIC(20, 4) NOT NULL,
    metric_unit VARCHAR(32),
    review_status VARCHAR(32) NOT NULL DEFAULT 'PENDING_REVIEW'
        CHECK (review_status IN ('AUTO_APPROVED', 'PENDING_REVIEW', 'MANUALLY_APPROVED')),
    field_evidence JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(field_evidence) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_financial_metrics_unique
        UNIQUE (source_doc_id, entity_name, fiscal_period, metric_name)
);

CREATE INDEX IF NOT EXISTS idx_financial_metrics_entity_period_metric
    ON financial_metrics_ledger (entity_name, fiscal_period, metric_name);

-- 5. 字段清洗血缘（raw -> cleaned -> 规则）
CREATE TABLE IF NOT EXISTS cleaning_lineage_logs (
    id BIGSERIAL PRIMARY KEY,
    doc_id UUID NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    target_table VARCHAR(64) NOT NULL CHECK (length(btrim(target_table)) > 0),
    record_id UUID NOT NULL,
    field_name VARCHAR(128) NOT NULL CHECK (length(btrim(field_name)) > 0),
    raw_key TEXT,
    raw_value TEXT,
    cleaned_value TEXT,
    applied_rules JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(applied_rules) = 'array'),
    status VARCHAR(16) NOT NULL CHECK (status IN ('SUCCESS', 'WARNING', 'FAILED')),
    error_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_cleaning_lineage_doc_record
    ON cleaning_lineage_logs (doc_id, record_id);

-- 6. 人工复核队列
CREATE TABLE IF NOT EXISTS review_queue (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_id UUID NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    target_table VARCHAR(64) NOT NULL CHECK (length(btrim(target_table)) > 0),
    record_id UUID NOT NULL,
    field_name VARCHAR(128) NOT NULL CHECK (length(btrim(field_name)) > 0),
    extracted_value TEXT,
    raw_value TEXT,
    evidence_quote TEXT,
    evidence_bbox JSONB NOT NULL DEFAULT '[]'::jsonb,
    trigger_tier VARCHAR(32) NOT NULL
        CHECK (trigger_tier IN ('TIER1_RULE', 'TIER2_GROUNDING', 'TIER3_OCR_OR_CONSISTENCY')),
    trigger_reason TEXT NOT NULL CHECK (length(btrim(trigger_reason)) > 0),
    fuzzy_score NUMERIC(4, 3)
        CHECK (fuzzy_score IS NULL OR (fuzzy_score >= 0 AND fuzzy_score <= 1)),
    ocr_score NUMERIC(4, 3)
        CHECK (ocr_score IS NULL OR (ocr_score >= 0 AND ocr_score <= 1)),
    status VARCHAR(16) NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'RESOLVED', 'REJECTED')),
    resolved_value TEXT,
    reviewer_note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at TIMESTAMPTZ,
    CONSTRAINT ck_review_queue_evidence_bbox_valid CHECK (is_valid_bbox_jsonb(evidence_bbox))
);

CREATE INDEX IF NOT EXISTS idx_review_queue_status_created_at
    ON review_queue (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_review_queue_doc_id
    ON review_queue (doc_id);

-- 7. 只追加复核审计记录
CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGSERIAL PRIMARY KEY,
    review_id UUID NOT NULL REFERENCES review_queue (id) ON DELETE CASCADE,
    doc_id UUID NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    target_table VARCHAR(64) NOT NULL CHECK (length(btrim(target_table)) > 0),
    record_id UUID NOT NULL,
    field_name VARCHAR(128) NOT NULL CHECK (length(btrim(field_name)) > 0),
    before_value TEXT,
    after_value TEXT,
    operator VARCHAR(128) NOT NULL CHECK (length(btrim(operator)) > 0),
    vector_synced BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_doc_created_at
    ON audit_logs (doc_id, created_at DESC);

-- 8. 问答与 Agent 调试追踪表
CREATE TABLE IF NOT EXISTS query_traces (
    trace_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    question TEXT NOT NULL CHECK (length(btrim(question)) > 0),
    route_type VARCHAR(64) NOT NULL CHECK (length(btrim(route_type)) > 0),
    retrieval_debug JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(retrieval_debug) = 'object'),
    sql_debug JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(sql_debug) = 'object'),
    citation_debug JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(citation_debug) = 'object'),
    latency_ms INTEGER NOT NULL CHECK (latency_ms >= 0),
    token_usage JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(token_usage) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_query_traces_created_at
    ON query_traces (created_at DESC);
