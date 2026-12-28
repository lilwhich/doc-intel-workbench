-- 006_add_rejected_ledger_review_status.sql
-- 增量迁移：为 contract_ledger 与 financial_metrics_ledger 的 review_status 增加 'REJECTED' 状态，
-- 确保经人工 /reviews/{id}/reject 驳回的台账记录（如空白合同模板或无效抽取行）不再被误推进为
-- MANUALLY_APPROVED 进而污染 v_approved_contracts / v_approved_financial_metrics 与台账摘要。

DO $$
DECLARE
    c_name TEXT;
BEGIN
    FOR c_name IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.contract_ledger'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%review_status%'
    LOOP
        EXECUTE format('ALTER TABLE public.contract_ledger DROP CONSTRAINT IF EXISTS %I', c_name);
    END LOOP;

    ALTER TABLE public.contract_ledger
        ADD CONSTRAINT ck_contract_ledger_review_status
        CHECK (review_status IN ('AUTO_APPROVED', 'PENDING_REVIEW', 'MANUALLY_APPROVED', 'REJECTED'));

    FOR c_name IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.financial_metrics_ledger'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%review_status%'
    LOOP
        EXECUTE format('ALTER TABLE public.financial_metrics_ledger DROP CONSTRAINT IF EXISTS %I', c_name);
    END LOOP;

    ALTER TABLE public.financial_metrics_ledger
        ADD CONSTRAINT ck_financial_metrics_review_status
        CHECK (review_status IN ('AUTO_APPROVED', 'PENDING_REVIEW', 'MANUALLY_APPROVED', 'REJECTED'));
END;
$$;
