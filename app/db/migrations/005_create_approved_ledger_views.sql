-- 005_create_approved_ledger_views.sql
-- 增量迁移：创建仅包含已核准业务记录的只读台账视图，防止 Text-to-SQL 统计混入 PENDING_REVIEW 未复核数据，
-- 并在财务指标视图派生 reporting_scope 口径列（consolidated / parent / segment / other）防跨口径错账；
-- 同时幂等授予最小权限只读角色 doc_intel_sql_ro 对两张视图的 SELECT 权限。

CREATE OR REPLACE VIEW public.v_approved_contracts AS
SELECT
    id,
    source_doc_id,
    contract_no,
    contract_name,
    party_a,
    party_b,
    contract_amount,
    currency,
    tax_rate,
    start_date,
    end_date,
    payment_terms,
    review_status,
    created_at,
    updated_at
FROM public.contract_ledger
WHERE review_status IN ('AUTO_APPROVED', 'MANUALLY_APPROVED');

CREATE OR REPLACE VIEW public.v_approved_financial_metrics AS
SELECT
    id,
    source_doc_id,
    entity_name,
    fiscal_period,
    metric_name,
    metric_value,
    metric_unit,
    review_status,
    CASE
        WHEN metric_name LIKE '%分部%'
          OR metric_name LIKE '%抵销%'
          OR metric_name LIKE '%-%'
          OR entity_name LIKE '%分部%'
          OR entity_name LIKE '%事业部%'
        THEN 'segment'
        WHEN entity_name LIKE '%母公司%'
          OR (metric_name LIKE '母公司%' AND metric_name NOT LIKE '%归属于母公司%')
        THEN 'parent'
        WHEN entity_name LIKE '%合并%'
          OR metric_name LIKE '合并%'
          OR metric_name LIKE '%归属于母公司%'
          OR metric_name LIKE '%归属于上市公司股东%'
        THEN 'consolidated'
        ELSE 'other'
    END AS reporting_scope,
    created_at
FROM public.financial_metrics_ledger
WHERE review_status IN ('AUTO_APPROVED', 'MANUALLY_APPROVED');

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'doc_intel_sql_ro') THEN
        BEGIN
            GRANT SELECT ON
                public.v_approved_contracts,
                public.v_approved_financial_metrics
            TO doc_intel_sql_ro;
        EXCEPTION
            WHEN insufficient_privilege THEN
                RAISE NOTICE 'Insufficient privilege to grant view permissions on doc_intel_sql_ro; skipping.';
        END;
    END IF;
END;
$$;
