-- 002_add_extracted_status.sql
-- 增量迁移：在 documents.status 状态机中补充 EXTRACTED 状态（幂等可重复执行）
-- 确保文档仅完成结构化抽取而未写入向量索引时，绝不虚假标记为 INDEXED

DO $$
DECLARE
    con_rec RECORD;
BEGIN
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
END;
$$;
