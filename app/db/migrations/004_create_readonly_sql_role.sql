-- 004_create_readonly_sql_role.sql
-- 增量迁移：创建最小权限只读 SQL 角色（NOLOGIN），仅授予 3 张业务白名单表的 SELECT 权限
-- 在 SafeSQLTool 的只读事务中配合 SET LOCAL ROLE 形成数据库内核级最小权限纵深防御
-- 幂等执行，并在受限非超级用户环境下优雅降级不中断迁移

DO $$
DECLARE
    role_exists BOOLEAN := FALSE;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'doc_intel_sql_ro'
    ) INTO role_exists;

    IF NOT role_exists THEN
        BEGIN
            CREATE ROLE doc_intel_sql_ro NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
        EXCEPTION
            WHEN duplicate_object THEN
                NULL;
            WHEN insufficient_privilege THEN
                RAISE NOTICE 'Insufficient privilege to create role doc_intel_sql_ro; skipping.';
                RETURN;
        END;
    END IF;

    BEGIN
        REVOKE ALL ON SCHEMA public FROM doc_intel_sql_ro;
        REVOKE ALL ON ALL TABLES IN SCHEMA public FROM doc_intel_sql_ro;
        REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM doc_intel_sql_ro;

        GRANT USAGE ON SCHEMA public TO doc_intel_sql_ro;
        GRANT SELECT ON TABLE
            public.documents,
            public.contract_ledger,
            public.financial_metrics_ledger
        TO doc_intel_sql_ro;

        IF CURRENT_USER <> 'doc_intel_sql_ro' THEN
            EXECUTE format('GRANT doc_intel_sql_ro TO %I', CURRENT_USER);
        END IF;
    EXCEPTION
        WHEN insufficient_privilege THEN
            RAISE NOTICE 'Insufficient privilege to grant permissions on doc_intel_sql_ro; skipping.';
    END;
END;
$$;
