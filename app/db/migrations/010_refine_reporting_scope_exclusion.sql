-- 010_refine_reporting_scope_exclusion.sql
-- v1.5.5 增量幂等迁移（修复 T7-05）：
-- 重构 v_approved_financial_metrics.reporting_scope，改用排除法弃用硬编码科目白名单：
--   1) 显式母公司/单体口径关键词 -> 'parent'；
--   2) 显式分部/业务线/抵销关键词 -> 'segment'；
--   3) 其余所有货币型财务主指标（含 CNY/HKD/USD 等货币单位，自动覆盖港股/IFRS/A股全部主表科目，
--      如总收入、毛利、期内盈利、权益总额等）或显式合并口径核心指标 -> 'consolidated'；
--   4) 仅非货币/比率杂项且无明确合并口径时归入 'other'。
-- 严格保持既有 10 列签名与 doc_intel_sql_ro 只读角色权限。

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
          OR metric_name LIKE '%权益持有人应占%'
          OR metric_name LIKE '%權益持有人應佔%'
          OR UPPER(btrim(COALESCE(metric_unit, ''))) IN (
              'CNY', 'RMB', 'HKD', 'USD', 'EUR', 'GBP', 'JPY',
              '元', '千元', '万元', '百万元', '亿元',
              '人民币', '人民币元', '人民幣', '港元', '港币', '美元', '欧元'
          )
          OR regexp_replace(
              btrim(metric_name),
              '[（(]\s*(?:人民币|港元|美元|CNY|RMB|HKD|USD)?\s*(?:亿元|百万元|万元|千元|元/股|元／股|元|%)\s*[）)]$',
              ''
          ) IN (
              '基本每股收益',
              '稀释每股收益',
              '每股基本盈利',
              '每股摊薄盈利',
              '加权平均净资产收益率',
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
