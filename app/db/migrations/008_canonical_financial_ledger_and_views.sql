-- 008_canonical_financial_ledger_and_views.sql
-- v1.5.2 增量幂等迁移：
-- 1. financial_metrics_ledger 幂等新增 entity_name_raw / metric_name_raw 保留原文（双轨规范化）；
-- 2. document_chunks 幂等新增 table_group_id VARCHAR(64) 及复合索引（供同表兄弟块检索扩展）；
-- 3. 重构 v_approved_financial_metrics 视图（保持既有 10 列签名确保 005/007/008 连续重复执行严格幂等），
--    reporting_scope 改为排除法兜底：显式 parent / segment 优先，合并标记及核心主表指标默认 consolidated。

ALTER TABLE public.financial_metrics_ledger
    ADD COLUMN IF NOT EXISTS entity_name_raw TEXT,
    ADD COLUMN IF NOT EXISTS metric_name_raw TEXT;

ALTER TABLE public.document_chunks
    ADD COLUMN IF NOT EXISTS table_group_id VARCHAR(64);

CREATE INDEX IF NOT EXISTS idx_document_chunks_doc_table_group
    ON public.document_chunks (doc_id, table_group_id)
    WHERE table_group_id IS NOT NULL;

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
        WHEN entity_name LIKE '%母公司%'
          OR entity_name LIKE '%单体%'
          OR entity_name LIKE '%單體%'
          OR entity_name LIKE '%本行（单体）%'
          OR entity_name LIKE '%公司口径%'
          OR entity_name LIKE '%公司口徑%'
          OR (
              metric_name LIKE '%母公司%'
              AND metric_name NOT LIKE '%归属于母公司%'
              AND metric_name NOT LIKE '%歸屬於母公司%'
          )
          OR metric_name LIKE '%单体%'
          OR metric_name LIKE '%單體%'
          OR metric_name LIKE '%公司口径%'
        THEN 'parent'
        WHEN metric_name LIKE '%分部%'
          OR metric_name LIKE '%抵销%'
          OR metric_name LIKE '%抵銷%'
          OR metric_name LIKE '%-%'
          OR entity_name LIKE '%分部%'
          OR entity_name LIKE '%事业部%'
          OR entity_name LIKE '%事業部%'
          OR entity_name LIKE '%业务分部%'
          OR entity_name LIKE '%地区分部%'
          OR entity_name LIKE '%运营商网络%'
          OR entity_name LIKE '%消費者業務%'
          OR entity_name LIKE '%消费者业务%'
          OR entity_name LIKE '%政企业务%'
          OR entity_name LIKE '%政企業務%'
          OR metric_name LIKE '%业务分部%'
          OR metric_name LIKE '%地区分部%'
          OR metric_name LIKE '%运营商网络%'
          OR metric_name LIKE '%消费者业务%'
          OR metric_name LIKE '%政企业务%'
        THEN 'segment'
        WHEN entity_name LIKE '%合并%'
          OR entity_name LIKE '%合併%'
          OR entity_name LIKE '%本集团%'
          OR entity_name LIKE '%本集團%'
          OR metric_name LIKE '合并%'
          OR metric_name LIKE '合併%'
          OR metric_name LIKE '%归属于本行股东%'
          OR metric_name LIKE '%歸屬於本行股東%'
          OR metric_name LIKE '%归属于母公司%'
          OR metric_name LIKE '%歸屬於母公司%'
          OR metric_name LIKE '%归属于上市公司%'
          OR metric_name LIKE '%歸屬於上市公司%'
          OR metric_name LIKE '%归属于普通股股东%'
          OR metric_name IN (
              '营业收入',
              '营业总收入',
              '营业成本',
              '营业总成本',
              '营业利润',
              '利润总额',
              '净利润',
              '扣非净利润',
              '归母净利润',
              '总资产',
              '资产总计',
              '资产总额',
              '总负债',
              '负债合计',
              '负债总额',
              '净资产',
              '股东权益合计',
              '所有者权益合计',
              '归属于本行股东的净利润',
              '归属于母公司股东的净利润',
              '归属于母公司所有者的净利润',
              '归属于上市公司股东的净利润',
              '归属于上市公司股东的净资产',
              '归属于母公司股东权益',
              '经营活动产生的现金流量净额',
              '经营活动现金流量净额',
              '投资活动产生的现金流量净额',
              '筹资活动产生的现金流量净额',
              '基本每股收益',
              '稀释每股收益',
              '加权平均净资产收益率',
              '研发投入',
              '研发费用',
              '净利息收入',
              '非利息净收入',
              '客户贷款和垫款总额',
              '客户存款总额',
              '不良贷款率',
              '拨备覆盖率'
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
