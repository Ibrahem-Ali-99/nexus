-- M6 governance (AC-1, AC-6, TN-8, SECURITY sections 4, 5, 7 and 8; ADR-023).
--
-- * nexus_admin (created by the migration CLI) is the admin API's role: control-plane writes
--   only, no BYPASSRLS. nexus_app loses every control-plane write it held.
-- * Tenant and project lifecycle; per-tenant usage retention.
-- * Scoped admin credentials, looked up through a narrow SECURITY DEFINER function.
-- * Insert-only, hash-chained, content-free audit log.
-- * Budgets per tenant, project and key; reservations record the scopes they charged.

-- Operator context ---------------------------------------------------------------------------
-- Set (transaction-local) by the admin API only for operator actors. It is defence in depth
-- against a missing filter in operator code paths, not a privilege boundary: nexus_admin can
-- set it, nexus_app has no policy that consults it.
CREATE FUNCTION nexus.operator_context() RETURNS boolean
    LANGUAGE sql STABLE
    AS $$ SELECT coalesce(current_setting('nexus.operator', true), '') = 'on' $$;

GRANT USAGE ON SCHEMA nexus TO nexus_admin;
GRANT EXECUTE ON FUNCTION nexus.current_tenant(), nexus.operator_context() TO nexus_admin;

-- Lifecycle ----------------------------------------------------------------------------------
ALTER TABLE nexus.tenant
    ADD COLUMN status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'suspended', 'deleted', 'purged')),
    ADD COLUMN status_changed_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN usage_retention_days integer CHECK (usage_retention_days >= 7);

ALTER TABLE nexus.project
    ADD COLUMN status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    ADD COLUMN archived_at timestamptz,
    ADD CHECK ((status = 'archived') = (archived_at IS NOT NULL));

-- Keys of suspended/deleted tenants and archived projects do not authenticate (fail closed in
-- the lookup itself). The result type is unchanged.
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
        JOIN nexus.tenant AS t ON t.id = k.tenant_id AND t.status = 'active'
        LEFT JOIN nexus.project AS p ON p.tenant_id = k.tenant_id AND p.id = k.project_id
        LEFT JOIN nexus.rate_limit AS tl ON tl.tenant_id = k.tenant_id AND tl.api_key_id IS NULL
        LEFT JOIN nexus.rate_limit AS kl ON kl.tenant_id = k.tenant_id AND kl.api_key_id = k.id
        WHERE k.prefix = key_prefix
          AND (k.project_id IS NULL OR p.status = 'active')
    $$;
REVOKE ALL ON FUNCTION nexus.auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.auth_lookup(text) TO nexus_app;

-- rate_limit rows for a key must belong to the key's tenant (closes an M4 limitation).
ALTER TABLE nexus.api_key ADD CONSTRAINT api_key_tenant_id_id UNIQUE (tenant_id, id);
ALTER TABLE nexus.rate_limit DROP CONSTRAINT rate_limit_api_key_id_fkey;
ALTER TABLE nexus.rate_limit ADD CONSTRAINT rate_limit_key_of_tenant
    FOREIGN KEY (tenant_id, api_key_id) REFERENCES nexus.api_key (tenant_id, id);

-- Admin credentials --------------------------------------------------------------------------
CREATE TABLE nexus.admin_credential (
    id          uuid PRIMARY KEY,
    tenant_id   uuid REFERENCES nexus.tenant (id),   -- NULL = operator (platform-wide)
    role        text NOT NULL CHECK (role IN ('operator', 'tenant_admin', 'viewer')),
    name        text NOT NULL CHECK (length(name) BETWEEN 1 AND 128),
    prefix      text NOT NULL UNIQUE,
    hash        bytea NOT NULL,
    pepper_id   integer NOT NULL,
    created_by  uuid,                                  -- credential id; NULL = static token
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL,
    revoked_at  timestamptz,
    CHECK ((role = 'operator') = (tenant_id IS NULL)),
    CHECK (expires_at <= created_at + interval '90 days')
);
ALTER TABLE nexus.admin_credential ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.admin_credential FORCE ROW LEVEL SECURITY;
CREATE POLICY admin_credential_read ON nexus.admin_credential FOR SELECT TO nexus_admin
    USING (tenant_id = nexus.current_tenant() OR nexus.operator_context());
CREATE POLICY admin_credential_insert ON nexus.admin_credential FOR INSERT TO nexus_admin
    WITH CHECK (tenant_id = nexus.current_tenant()
                OR (tenant_id IS NULL AND nexus.operator_context()));
-- Revocation is one-way.
CREATE POLICY admin_credential_revoke ON nexus.admin_credential FOR UPDATE TO nexus_admin
    USING (tenant_id = nexus.current_tenant() OR nexus.operator_context())
    WITH CHECK (revoked_at IS NOT NULL
                AND (tenant_id = nexus.current_tenant() OR nexus.operator_context()));
GRANT SELECT (id, tenant_id, role, name, prefix, created_by, created_at, expires_at, revoked_at),
    INSERT ON nexus.admin_credential TO nexus_admin;
GRANT UPDATE (revoked_at) ON nexus.admin_credential TO nexus_admin;

-- Credential verification before the actor is known. Credentials of non-active tenants are
-- not returned (fail closed).
CREATE FUNCTION nexus.admin_auth_lookup(credential_prefix text)
    RETURNS TABLE (id uuid, tenant_id uuid, role text, hash bytea, pepper_id integer,
                   expires_at timestamptz, revoked_at timestamptz)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
        SELECT c.id, c.tenant_id, c.role, c.hash, c.pepper_id, c.expires_at, c.revoked_at
        FROM nexus.admin_credential AS c
        LEFT JOIN nexus.tenant AS t ON t.id = c.tenant_id
        WHERE c.prefix = credential_prefix
          AND (c.tenant_id IS NULL OR t.status = 'active')
    $$;
REVOKE ALL ON FUNCTION nexus.admin_auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.admin_auth_lookup(text) TO nexus_admin;

-- Audit log ----------------------------------------------------------------------------------
-- Content-free. Appended only through audit_append (serialised by an advisory lock), each row
-- hashing the previous row's hash and its own canonical text. UPDATE and DELETE are rejected
-- by a trigger, for every role, except inside purge_audit.
CREATE TABLE nexus.audit_log (
    seq          bigint PRIMARY KEY,
    at           timestamptz NOT NULL,
    actor_kind   text NOT NULL CHECK (actor_kind IN ('static', 'bootstrap', 'credential',
                                                     'anonymous', 'system')),
    actor_id     uuid,
    actor_role   text,
    tenant_id    uuid,
    action       text NOT NULL CHECK (action ~ '^[a-z_.]{1,64}$'),
    target_type  text CHECK (target_type ~ '^[a-z_]{1,32}$'),
    target_id    text CHECK (length(target_id) <= 200),
    outcome      text NOT NULL CHECK (outcome IN ('ok', 'denied', 'error')),
    details      jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(details) = 'object'
                                                     AND length(details::text) <= 4096),
    prev_hash    bytea NOT NULL,
    hash         bytea NOT NULL UNIQUE
);
CREATE INDEX audit_log_tenant_seq ON nexus.audit_log (tenant_id, seq);

-- The chain's starting point (after a purge, the hash the first remaining row links to).
CREATE TABLE nexus.audit_anchor (
    id         boolean PRIMARY KEY DEFAULT true CHECK (id),
    first_seq  bigint NOT NULL,
    prev_hash  bytea NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO nexus.audit_anchor (first_seq, prev_hash) VALUES (1, '\x'::bytea);

ALTER TABLE nexus.audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.audit_log FORCE ROW LEVEL SECURITY;
CREATE POLICY audit_log_read ON nexus.audit_log FOR SELECT TO nexus_admin
    USING (tenant_id = nexus.current_tenant() OR nexus.operator_context());
GRANT SELECT ON nexus.audit_log, nexus.audit_anchor TO nexus_admin;
ALTER TABLE nexus.audit_anchor ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.audit_anchor FORCE ROW LEVEL SECURITY;
CREATE POLICY audit_anchor_read ON nexus.audit_anchor FOR SELECT TO nexus_admin
    USING (nexus.operator_context());

-- The canonical text is also computed by nexus.governance.audit (verification); both must
-- stay identical: fields joined by U+001F, NULL as the empty string, timestamps as epoch
-- microseconds, details as jsonb text (which normalises key order and spacing).
CREATE FUNCTION nexus.audit_canonical(
    seq bigint, at timestamptz, actor_kind text, actor_id uuid, actor_role text,
    tenant_id uuid, action text, target_type text, target_id text, outcome text, details jsonb
) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog, pg_temp
    AS $$
        SELECT concat_ws(chr(31), seq::text,
            (extract(epoch FROM at) * 1000000)::bigint::text,
            actor_kind, coalesce(actor_id::text, ''), coalesce(actor_role, ''),
            coalesce(tenant_id::text, ''), action, coalesce(target_type, ''),
            coalesce(target_id, ''), outcome, details::text)
    $$;

CREATE FUNCTION nexus.audit_append(
    p_actor_kind text, p_actor_id uuid, p_actor_role text, p_tenant_id uuid, p_action text,
    p_target_type text, p_target_id text, p_outcome text, p_details jsonb
) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    last_seq bigint;
    last_hash bytea;
    new_seq bigint;
    now_at timestamptz := date_trunc('milliseconds', clock_timestamp());
    canonical text;
BEGIN
    -- One chain, one writer at a time; a stuck holder fails other admin writes fast (503).
    SET LOCAL lock_timeout = '2s';
    PERFORM pg_advisory_xact_lock(7302026120801);
    SELECT seq, hash INTO last_seq, last_hash FROM nexus.audit_log ORDER BY seq DESC LIMIT 1;
    IF last_seq IS NULL THEN
        SELECT first_seq - 1, prev_hash INTO last_seq, last_hash FROM nexus.audit_anchor;
    END IF;
    new_seq := last_seq + 1;
    canonical := nexus.audit_canonical(new_seq, now_at, p_actor_kind, p_actor_id, p_actor_role,
        p_tenant_id, p_action, p_target_type, p_target_id, p_outcome,
        coalesce(p_details, '{}'::jsonb));
    INSERT INTO nexus.audit_log (seq, at, actor_kind, actor_id, actor_role, tenant_id, action,
        target_type, target_id, outcome, details, prev_hash, hash)
    VALUES (new_seq, now_at, p_actor_kind, p_actor_id, p_actor_role, p_tenant_id, p_action,
        p_target_type, p_target_id, p_outcome, coalesce(p_details, '{}'::jsonb), last_hash,
        sha256(last_hash || convert_to(canonical, 'UTF8')));
    RETURN new_seq;
END
$$;
REVOKE ALL ON FUNCTION nexus.audit_append(text, uuid, text, uuid, text, text, text, text, jsonb)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.audit_append(text, uuid, text, uuid, text, text, text, text, jsonb)
    TO nexus_admin;  -- never nexus_app: a compromised data plane must not write the trail

CREATE FUNCTION nexus.audit_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
BEGIN
    IF TG_OP = 'DELETE' AND coalesce(current_setting('nexus.audit_purge', true), '') = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit_log is append-only';
END
$$;
CREATE TRIGGER audit_log_immutable BEFORE UPDATE OR DELETE ON nexus.audit_log
    FOR EACH ROW EXECUTE FUNCTION nexus.audit_immutable();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON nexus.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION nexus.audit_immutable();

-- Removes audit rows older than retention_days (at least one year), oldest first, and moves
-- the anchor so the remaining chain still verifies. Owner only (maintenance job).
CREATE FUNCTION nexus.purge_audit(retention_days integer) RETURNS bigint
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    cut bigint;
    removed bigint;
BEGIN
    IF retention_days IS NULL OR retention_days < 365 THEN
        RAISE EXCEPTION 'audit retention must be at least 365 days';
    END IF;
    PERFORM pg_advisory_xact_lock(7302026120801);
    SELECT max(seq) INTO cut FROM nexus.audit_log
        WHERE at < now() - make_interval(days => retention_days);
    IF cut IS NULL THEN
        RETURN 0;
    END IF;
    UPDATE nexus.audit_anchor SET first_seq = cut + 1,
        prev_hash = (SELECT hash FROM nexus.audit_log WHERE seq = cut), updated_at = now();
    PERFORM set_config('nexus.audit_purge', 'on', true);
    DELETE FROM nexus.audit_log WHERE seq <= cut;
    GET DIAGNOSTICS removed = ROW_COUNT;
    PERFORM set_config('nexus.audit_purge', '', true);
    RETURN removed;
END
$$;
REVOKE ALL ON FUNCTION nexus.purge_audit(integer) FROM PUBLIC;

-- Budgets per scope --------------------------------------------------------------------------
ALTER TABLE nexus.budget_reservation DROP CONSTRAINT budget_reservation_tenant_id_period_start_fkey;
ALTER TABLE nexus.budget
    ADD COLUMN scope text NOT NULL DEFAULT 'tenant' CHECK (scope IN ('tenant', 'project', 'key')),
    ADD COLUMN scope_id uuid;
UPDATE nexus.budget SET scope_id = tenant_id;
ALTER TABLE nexus.budget ALTER COLUMN scope_id SET NOT NULL;
ALTER TABLE nexus.budget ALTER COLUMN scope DROP DEFAULT;
ALTER TABLE nexus.budget DROP CONSTRAINT budget_pkey;
ALTER TABLE nexus.budget ADD PRIMARY KEY (tenant_id, period_start, scope, scope_id);
ALTER TABLE nexus.budget ADD CHECK (scope <> 'tenant' OR scope_id = tenant_id);

ALTER TABLE nexus.budget_reservation
    ADD COLUMN charged_scopes text[],
    ADD COLUMN charged_ids uuid[];
UPDATE nexus.budget_reservation SET charged_scopes = '{tenant}', charged_ids = ARRAY[tenant_id];
ALTER TABLE nexus.budget_reservation
    ALTER COLUMN charged_scopes SET NOT NULL,
    ALTER COLUMN charged_ids SET NOT NULL,
    ADD CHECK (cardinality(charged_scopes) = cardinality(charged_ids)
               AND cardinality(charged_scopes) BETWEEN 1 AND 3);

-- Opens the period for every scope of the caller's tenant from its latest earlier row (same
-- limit and mode, nothing spent), so no scope is left un-rolled. Callable by both roles, only
-- for the tenant in context; returns the number of budget rows of the period afterwards.
CREATE FUNCTION nexus.budget_roll_over(p_tenant uuid, p_period date) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    present integer;
BEGIN
    IF p_tenant IS NULL OR p_tenant IS DISTINCT FROM nexus.current_tenant() THEN
        RAISE EXCEPTION 'budget_roll_over: tenant context mismatch';
    END IF;
    INSERT INTO nexus.budget (tenant_id, period_start, scope, scope_id, limit_usd, mode,
                              soft_alert_ratio)
    SELECT DISTINCT ON (scope, scope_id) tenant_id, p_period, scope, scope_id, limit_usd, mode,
           soft_alert_ratio
    FROM nexus.budget WHERE tenant_id = p_tenant AND period_start < p_period
    ORDER BY scope, scope_id, period_start DESC
    ON CONFLICT DO NOTHING;
    SELECT count(*) INTO present FROM nexus.budget
        WHERE tenant_id = p_tenant AND period_start = p_period;
    RETURN present;
END
$$;
REVOKE ALL ON FUNCTION nexus.budget_roll_over(uuid, date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.budget_roll_over(uuid, date) TO nexus_app, nexus_admin;

-- Retention and deletion ---------------------------------------------------------------------
-- Per-tenant usage retention shorter than the platform's partition retention (owner job).
CREATE FUNCTION nexus.apply_tenant_retention(max_rows integer) RETURNS bigint
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    t record;
    removed bigint := 0;
    n bigint;
BEGIN
    FOR t IN SELECT id, usage_retention_days FROM nexus.tenant
             WHERE usage_retention_days IS NOT NULL LOOP
        WITH doomed AS (
            SELECT id, ts FROM nexus.request_log WHERE tenant_id = t.id
              AND ts < now() - make_interval(days => t.usage_retention_days) LIMIT max_rows)
        DELETE FROM nexus.request_log AS l USING doomed AS d WHERE l.id = d.id AND l.ts = d.ts;
        GET DIAGNOSTICS n = ROW_COUNT;
        removed := removed + n;
        WITH doomed AS (
            SELECT request_id, ts FROM nexus.routing_decision WHERE tenant_id = t.id
              AND ts < now() - make_interval(days => t.usage_retention_days) LIMIT max_rows)
        DELETE FROM nexus.routing_decision AS r USING doomed AS d
            WHERE r.request_id = d.request_id AND r.ts = d.ts;
        GET DIAGNOSTICS n = ROW_COUNT;
        removed := removed + n;
    END LOOP;
    RETURN removed;
END
$$;
REVOKE ALL ON FUNCTION nexus.apply_tenant_retention(integer) FROM PUBLIC;

-- Hard-deletes the data of tenants deleted more than grace_days ago (at least 1) and marks them
-- 'purged'. The tenant row stays as a tombstone (its name keeps being reserved) and the audit
-- trail is kept under its own retention. Owner only (maintenance job).
CREATE FUNCTION nexus.purge_deleted_tenants(grace_days integer)
    RETURNS TABLE (tenant_id uuid)
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    t uuid;
BEGIN
    IF grace_days IS NULL OR grace_days < 1 THEN
        RAISE EXCEPTION 'grace_days must be at least 1';
    END IF;
    FOR t IN SELECT id FROM nexus.tenant WHERE status = 'deleted'
             AND status_changed_at < now() - make_interval(days => grace_days) LOOP
        DELETE FROM nexus.budget_reservation WHERE budget_reservation.tenant_id = t;
        DELETE FROM nexus.budget WHERE budget.tenant_id = t;
        DELETE FROM nexus.rate_limit WHERE rate_limit.tenant_id = t;
        DELETE FROM nexus.routing_decision WHERE routing_decision.tenant_id = t;
        DELETE FROM nexus.request_log WHERE request_log.tenant_id = t;
        DELETE FROM nexus.route_active WHERE route_active.tenant_id = t;
        DELETE FROM nexus.route WHERE route.tenant_id = t;
        DELETE FROM nexus.admin_credential WHERE admin_credential.tenant_id = t;
        DELETE FROM nexus.api_key WHERE api_key.tenant_id = t;
        DELETE FROM nexus.price WHERE deployment_id IN
            (SELECT id FROM nexus.model_deployment WHERE model_deployment.tenant_id = t);
        DELETE FROM nexus.model_deployment WHERE model_deployment.tenant_id = t;
        DELETE FROM nexus.project WHERE project.tenant_id = t;
        UPDATE nexus.tenant SET status = 'purged', status_changed_at = now(),
            allowed_models = '{}', allowed_regions = '{}' WHERE id = t;
        tenant_id := t;
        RETURN NEXT;
    END LOOP;
END
$$;
REVOKE ALL ON FUNCTION nexus.purge_deleted_tenants(integer) FROM PUBLIC;

-- Least privilege: nexus_app keeps only what serving needs ------------------------------------
REVOKE INSERT ON nexus.api_key FROM nexus_app;
REVOKE UPDATE (revoked_at) ON nexus.api_key FROM nexus_app;
REVOKE UPDATE (allowed_models) ON nexus.tenant FROM nexus_app;
REVOKE INSERT ON nexus.route FROM nexus_app;
REVOKE INSERT, UPDATE, DELETE ON nexus.route_active FROM nexus_app;
REVOKE INSERT, UPDATE ON nexus.budget FROM nexus_app;
GRANT UPDATE (reserved, spent, updated_at) ON nexus.budget TO nexus_app;
REVOKE INSERT, UPDATE, DELETE ON nexus.rate_limit FROM nexus_app;

-- One-way transitions, for every role: a revoked key stays revoked, a key's expiry can only be
-- brought forward (rotation), and deleted/purged tenants never come back.
CREATE FUNCTION nexus.api_key_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
BEGIN
    IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
        RAISE EXCEPTION 'a revoked key cannot be changed';
    END IF;
    IF NEW.expires_at IS DISTINCT FROM OLD.expires_at AND (NEW.expires_at IS NULL
            OR (OLD.expires_at IS NOT NULL AND NEW.expires_at > OLD.expires_at)) THEN
        RAISE EXCEPTION 'a key''s expiry can only be brought forward';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER api_key_guard BEFORE UPDATE ON nexus.api_key
    FOR EACH ROW EXECUTE FUNCTION nexus.api_key_guard();

CREATE FUNCTION nexus.tenant_status_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status AND (
           OLD.status = 'purged'
        OR (OLD.status = 'deleted' AND NEW.status <> 'purged')
        OR (NEW.status = 'purged' AND OLD.status <> 'deleted')) THEN
        RAISE EXCEPTION 'tenant status % cannot become %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER tenant_status_guard BEFORE UPDATE ON nexus.tenant
    FOR EACH ROW EXECUTE FUNCTION nexus.tenant_status_guard();

CREATE FUNCTION nexus.project_status_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
BEGIN
    IF OLD.status = 'archived' AND NEW.status IS DISTINCT FROM OLD.status THEN
        RAISE EXCEPTION 'an archived project cannot be reactivated';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER project_status_guard BEFORE UPDATE ON nexus.project
    FOR EACH ROW EXECUTE FUNCTION nexus.project_status_guard();

-- nexus_admin: control-plane reads and writes, under the same forced RLS --------------------
CREATE POLICY tenant_admin_read ON nexus.tenant FOR SELECT TO nexus_admin
    USING (nexus.operator_context());
CREATE POLICY tenant_admin_insert ON nexus.tenant FOR INSERT TO nexus_admin
    WITH CHECK (nexus.operator_context());
CREATE POLICY tenant_admin_update ON nexus.tenant FOR UPDATE TO nexus_admin
    USING (id = nexus.current_tenant()) WITH CHECK (id = nexus.current_tenant());
CREATE POLICY project_admin_write ON nexus.project FOR INSERT TO nexus_admin
    WITH CHECK (tenant_id = nexus.current_tenant());
CREATE POLICY project_admin_update ON nexus.project FOR UPDATE TO nexus_admin
    USING (tenant_id = nexus.current_tenant()) WITH CHECK (tenant_id = nexus.current_tenant());
-- api_key_update (0001) requires revoked_at IS NOT NULL; rotation also shortens expires_at.
CREATE POLICY api_key_admin_expire ON nexus.api_key FOR UPDATE TO nexus_admin
    USING (tenant_id = nexus.current_tenant())
    WITH CHECK (tenant_id = nexus.current_tenant() AND expires_at IS NOT NULL);
CREATE POLICY model_deployment_admin_update ON nexus.model_deployment FOR UPDATE TO nexus_admin
    USING (tenant_id IS NULL AND nexus.operator_context())
    WITH CHECK (tenant_id IS NULL AND nexus.operator_context());

GRANT SELECT ON nexus.tenant, nexus.project, nexus.model_deployment, nexus.price,
    nexus.route, nexus.route_active, nexus.budget, nexus.rate_limit, nexus.request_log,
    nexus.routing_decision TO nexus_admin;
GRANT SELECT (id, tenant_id, project_id, prefix, pepper_id, classification_floor,
    allowed_models, expires_at, revoked_at, created_at) ON nexus.api_key TO nexus_admin;
GRANT INSERT ON nexus.tenant, nexus.project, nexus.api_key, nexus.route, nexus.budget
    TO nexus_admin;
GRANT UPDATE (status, status_changed_at, classification_floor, allowed_regions, allowed_models,
    usage_retention_days, rate_limit_mode) ON nexus.tenant TO nexus_admin;
GRANT UPDATE (status, archived_at) ON nexus.project TO nexus_admin;
GRANT UPDATE (revoked_at, expires_at) ON nexus.api_key TO nexus_admin;
GRANT INSERT, UPDATE, DELETE ON nexus.route_active, nexus.rate_limit TO nexus_admin;
GRANT UPDATE (limit_usd, mode, soft_alert_ratio, updated_at) ON nexus.budget TO nexus_admin;
GRANT UPDATE (max_concurrency, tokens_per_minute, enabled) ON nexus.model_deployment
    TO nexus_admin;
