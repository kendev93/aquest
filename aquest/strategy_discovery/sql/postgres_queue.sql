-- Queue transactions operate on one task row at a time.
CREATE FUNCTION public.aquest_claim_strategy_job(
    owner_id text, allowed_operations text[], now_epoch double precision
) RETURNS text
LANGUAGE sql
AS $$
    WITH selected AS (
        SELECT job_id
        FROM public.strategy_jobs
        WHERE status = 'queued'
          AND (cardinality(allowed_operations) = 0 OR operation = ANY(allowed_operations))
        ORDER BY created_at, job_id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    UPDATE public.strategy_jobs AS job
    SET status = 'running',
        worker_id = owner_id,
        heartbeat_at = now_epoch,
        updated_at = now_epoch,
        state_json = (job.state_json::jsonb || jsonb_build_object(
            'status', 'running',
            'phase', 'running',
            'started_at', coalesce(nullif(job.state_json::jsonb->'started_at', 'null'::jsonb),
                                   to_jsonb(now_epoch)),
            'claimed_at', now_epoch,
            'renewed_at', NULL,
            'heartbeat_at', now_epoch
        ))::text
    FROM selected
    WHERE job.job_id = selected.job_id
    RETURNING job.job_id;
$$;

CREATE FUNCTION public.aquest_update_strategy_progress(
    target_job_id text, owner_id text, changes jsonb, now_epoch double precision
) RETURNS TABLE (state_json text, cancel_requested boolean)
LANGUAGE plpgsql
AS $$
BEGIN
    IF jsonb_typeof(changes) IS DISTINCT FROM 'object'
        OR (changes - ARRAY[
            'phase', 'progress', 'total_candidates', 'total_scanned',
            'total_signals', 'errors', 'skipped', 'metadata'
        ]) <> '{}'::jsonb
        OR (changes ? 'metadata' AND jsonb_typeof(changes->'metadata') <> 'object')
    THEN
        RAISE EXCEPTION 'Invalid strategy progress fields' USING ERRCODE = '22023';
    END IF;

    RETURN QUERY
    UPDATE public.strategy_jobs AS job
    SET state_json = (
        job.state_json::jsonb
        || (changes - 'metadata')
        || CASE WHEN changes ? 'metadata' THEN jsonb_build_object(
            'metadata',
            CASE WHEN jsonb_typeof(job.state_json::jsonb->'metadata') = 'object'
                 THEN job.state_json::jsonb->'metadata' ELSE '{}'::jsonb END
            || (changes->'metadata')
        ) ELSE '{}'::jsonb END
        || jsonb_build_object(
            'status', 'running',
            'heartbeat_at', now_epoch,
            'renewed_at', now_epoch,
            'cancel_requested', job.cancel_requested
        )
    )::text,
        heartbeat_at = now_epoch,
        updated_at = now_epoch
    WHERE job.job_id = target_job_id
      AND job.worker_id = owner_id
      AND job.status = 'running'
    RETURNING job.state_json, job.cancel_requested;
END;
$$;
