-- M4 hardening (AC-2, AC-3, RL-6; ADR-022 addendum).
--
-- 1. Per-deployment capacity limits (AC-2): maximum concurrent upstream requests and tokens per
--    minute, shared by all tenants through Valkey. NULL = no limit. Operator-managed like every
--    other column of a global deployment.
-- 2. Rate-limit outage policy per tenant: 'degrade' (default; RL-6 local limits = limit divided
--    by replicas while Valkey is down) or 'strict' (refuse with 503 while Valkey is down).
-- 3. Retention of settled budget reservations (the ledger keeps period totals in nexus.budget).

ALTER TABLE nexus.model_deployment
    ADD COLUMN max_concurrency integer CHECK (max_concurrency >= 1),
    ADD COLUMN tokens_per_minute integer CHECK (tokens_per_minute >= 1);

ALTER TABLE nexus.tenant
    ADD COLUMN rate_limit_mode text NOT NULL DEFAULT 'degrade'
        CHECK (rate_limit_mode IN ('degrade', 'strict'));

DROP FUNCTION nexus.auth_lookup(text);
CREATE FUNCTION nexus.auth_lookup(key_prefix text)
    RETURNS TABLE (
        api_key_id uuid, tenant_id uuid, project_id uuid, hash bytea, pepper_id integer,
        key_floor nexus.privacy_tier, tenant_floor nexus.privacy_tier,
        allowed_regions text[], allowed_models text[], expires_at timestamptz,
        revoked_at timestamptz, tenant_allowed_models text[],
        tenant_rpm integer, tenant_tpm integer, tenant_concurrency integer,
        key_rpm integer, key_tpm integer, key_concurrency integer,
        rate_limit_mode text)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
        SELECT k.id, k.tenant_id, k.project_id, k.hash, k.pepper_id, k.classification_floor,
               t.classification_floor, t.allowed_regions, k.allowed_models, k.expires_at,
               k.revoked_at, t.allowed_models,
               tl.requests_per_minute, tl.tokens_per_minute, tl.max_concurrency,
               kl.requests_per_minute, kl.tokens_per_minute, kl.max_concurrency,
               t.rate_limit_mode
        FROM nexus.api_key AS k
        JOIN nexus.tenant AS t ON t.id = k.tenant_id
        LEFT JOIN nexus.rate_limit AS tl ON tl.tenant_id = k.tenant_id AND tl.api_key_id IS NULL
        LEFT JOIN nexus.rate_limit AS kl ON kl.tenant_id = k.tenant_id AND kl.api_key_id = k.id
        WHERE k.prefix = key_prefix
    $$;
REVOKE ALL ON FUNCTION nexus.auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.auth_lookup(text) TO nexus_app;

-- Deletes settled reservations whose budget period ended more than `retention_days` days ago.
-- Open ('reserved') rows and rows of the current period are never deleted, so neither the
-- sweeper nor an in-flight settlement can lose its row. Run by the schema owner through
-- `python -m nexus.store.maintain`; nexus_app cannot execute it (and holds no DELETE grant).
CREATE FUNCTION nexus.purge_settled_reservations(retention_days integer, max_rows integer)
    RETURNS bigint
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    removed bigint;
BEGIN
    IF retention_days IS NULL OR retention_days < 35 THEN
        RAISE EXCEPTION 'retention_days must be at least 35 (one full budget period)';
    END IF;
    IF max_rows IS NULL OR max_rows < 1 THEN
        RAISE EXCEPTION 'max_rows must be positive';
    END IF;
    WITH doomed AS (
        SELECT tenant_id, request_id, attempt FROM nexus.budget_reservation
        WHERE state = 'settled'
          AND (period_start + interval '1 month') < (now() - make_interval(days => retention_days))
        LIMIT max_rows
    )
    DELETE FROM nexus.budget_reservation AS r USING doomed AS d
    WHERE r.tenant_id = d.tenant_id AND r.request_id = d.request_id AND r.attempt = d.attempt;
    GET DIAGNOSTICS removed = ROW_COUNT;
    RETURN removed;
END
$$;
REVOKE ALL ON FUNCTION nexus.purge_settled_reservations(integer, integer) FROM PUBLIC;
