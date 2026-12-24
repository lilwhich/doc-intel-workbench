-- 003_add_indexing_status.sql
-- 增量迁移：在 documents.status 状态机中补充 INDEXING 中间态（幂等且前向兼容）
-- 用于在建索引阶段标识运行中状态，并在进程崩溃重启时支持启动对账自愈

DO $$
DECLARE
    con_rec RECORD;
    has_indexing BOOLEAN := FALSE;
BEGIN
    SELECT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'documents'
          AND c.contype = 'c'
          AND pg_get_constraintdef(c.oid) ~* '\mstatus\M'
          AND pg_get_constraintdef(c.oid) LIKE '%INDEXING%'
    ) INTO has_indexing;

    IF NOT has_indexing THEN
        FOR con_rec IN
            SELECT c.conname
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'public'
              AND t.relname = 'documents'
              AND c.contype = 'c'
              AND pg_get_constraintdef(c.oid) ~* '\mstatus\M'
        LOOP
            EXECUTE format('ALTER TABLE public.documents DROP CONSTRAINT %I', con_rec.conname);
        END LOOP;

        ALTER TABLE public.documents
            ADD CONSTRAINT ck_documents_status CHECK (status IN (
                'PENDING',
                'PARSING',
                'PARSED',
                'EXTRACTING',
                'NEEDS_REVIEW',
                'EXTRACTED',
                'INDEXING',
                'INDEXED',
                'FAILED'
            ));
    END IF;
END;
$$;
