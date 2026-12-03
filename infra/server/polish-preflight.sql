-- Run with psql and ON_ERROR_STOP against an explicitly chosen PostgreSQL 0012/0013.
-- Output contains only aggregate counts, sizes and the schema revision.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '10s';

SELECT version_num FROM public.alembic_version;

SELECT count(*) AS duplicate_active_material_hash_groups
FROM (
    SELECT sha256 FROM public.knowledge_items
    WHERE archived_at IS NULL
    GROUP BY sha256 HAVING count(*) > 1
) AS duplicates;

SELECT count(*) AS multiple_active_interview_groups
FROM (
    SELECT persona_id FROM public.persona_interview_sessions
    WHERE status = 'active'
    GROUP BY persona_id HAVING count(*) > 1
) AS duplicates;

SELECT
    count(*) FILTER (WHERE revoked_at IS NOT NULL) AS revoked,
    count(*) FILTER (WHERE revoked_at IS NULL AND expires_at <= now()) AS expired,
    count(*) FILTER (WHERE revoked_at IS NULL AND expires_at > now()) AS active
FROM public.user_sessions;

SELECT
    count(*) AS paid_attempts,
    count(*) FILTER (
        WHERE state IN ('possibly_sent', 'unknown') OR reconcile_required
    ) AS requiring_review
FROM public.queue_paid_attempts;

SELECT relname AS table_name, n_live_tup AS estimated_rows,
    pg_total_relation_size(relid) AS total_bytes
FROM pg_stat_user_tables
WHERE schemaname = 'public'
  AND relname IN ('audit_events', 'user_sessions', 'stored_files', 'ai_runs',
      'queue_paid_artifacts', 'queue_paid_attempts', 'queue_paid_receipts', 'background_jobs')
ORDER BY relname;

ROLLBACK;
