-- 007_refine_reporting_scope_view.sql
-- 增量迁移：优化 v_approved_financial_metrics 的 reporting_scope 派生口径，
-- 将上市公司/企业集团合并主表标准指标（如 营业收入、总资产、经营活动产生的现金流量净额 等）
-- 正确归类为 consolidated，避免仅因实体名未带“（合并）”后缀被误标为 other。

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
          OR (
              (
                  entity_name LIKE '%股份有限公司%'
                  OR entity_name LIKE '%集团%'
                  OR entity_name LIKE '%有限公司%'
              )
              AND metric_name IN (
                  '营业收入',
                  '营业总收入',
                  '营业成本',
                  '营业总成本',
                  '营业利润',
                  '利润总额',
                  '净利润',
                  '扣非净利润',
                  '总资产',
                  '资产总计',
                  '总负债',
                  '负债合计',
                  '净资产',
                  '股东权益合计',
                  '所有者权益合计',
                  '经营活动产生的现金流量净额',
                  '投资活动产生的现金流量净额',
                  '筹资活动产生的现金流量净额',
                  '基本每股收益',
                  '稀释每股收益',
                  '加权平均净资产收益率',
                  '研发投入',
                  '研发费用'
              )
          )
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
            GRANT SELECT ON public.v_approved_financial_metrics TO doc_intel_sql_ro;
        EXCEPTION
            WHEN insufficient_privilege THEN
                RAISE NOTICE 'Insufficient privilege to grant view permissions on doc_intel_sql_ro; skipping.';
        END;
    END IF;
END;
$$;
