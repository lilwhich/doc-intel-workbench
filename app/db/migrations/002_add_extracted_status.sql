-- 002_add_extracted_status.sql
-- 增量迁移：在 documents.status 状态机中补充 EXTRACTED 状态（幂等且前向兼容，不降级更高版本约束）
-- 确保文档仅完成结构化抽取而未写入向量索引时，绝不虚假标记为 INDEXED

DO $$
DECLARE
    con_rec RECORD;
    has_extracted BOOLEAN := FALSE;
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
          AND pg_get_constraintdef(c.oid) LIKE '%EXTRACTED%'
    ) INTO has_extracted;

    IF NOT has_extracted THEN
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
                'INDEXED',
                'FAILED'
            ));
    END IF;
END;
$$;
