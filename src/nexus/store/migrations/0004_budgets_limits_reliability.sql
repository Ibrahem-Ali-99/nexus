-- M4: budgets, per-attempt reservations, rate/concurrency limits and attempt records
-- (AC-2, AC-3, AC-4, RL-1..RL-6; ADR-017 as revised by ADR-022). Every new tenant-owned table
-- has tenant_id and FORCED row-level security.

-- Budgets. One row per tenant and calendar-month period (UTC). Postgres is the ledger of
-- record: `reserved` is the sum of open reservations and `spent` the sum of settled ones, and
-- both change only together with a reservation row in the same transaction, so the hard check
-- `spent + reserved + amount <= limit_usd` is atomic across every gateway replica.
CREATE TABLE nexus.budget (
    tenant_id    uuid NOT NULL REFERENCES nexus.tenant (id),
    period_start date NOT NULL,
    limit_usd    numeric(18, 9) NOT NULL CHECK (limit_usd >= 0),
    mode         text NOT NULL CHECK (mode IN ('hard', 'soft')),
    soft_alert_ratio numeric(5, 4) NOT NULL DEFAULT 0.8 CHECK (soft_alert_ratio BETWEEN 0 AND 1),
    reserved     numeric(18, 9) NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    spent        numeric(18, 9) NOT NULL DEFAULT 0 CHECK (spent >= 0),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, period_start)
);

-- One row per upstream attempt, written before the upstream call. `state` moves once from
-- 'reserved' to 'settled' (idempotent settlement: a second settle matches no row).
CREATE TABLE nexus.budget_reservation (
    tenant_id      uuid NOT NULL REFERENCES nexus.tenant (id),
    request_id     uuid NOT NULL,
    attempt        integer NOT NULL CHECK (attempt >= 1),
    period_start   date NOT NULL,
    deployment_id  uuid NOT NULL,
    amount         numeric(18, 9) NOT NULL CHECK (amount >= 0),
    state          text NOT NULL DEFAULT 'reserved' CHECK (state IN ('reserved', 'settled')),
    settled_amount numeric(18, 9) CHECK (settled_amount >= 0),
    settled_by     text CHECK (settled_by IN ('request', 'sweeper')),
    lease_expires_at timestamptz NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    settled_at     timestamptz,
    PRIMARY KEY (tenant_id, request_id, attempt),
    FOREIGN KEY (tenant_id, period_start) REFERENCES nexus.budget (tenant_id, period_start),
    CHECK ((state = 'reserved') = (settled_amount IS NULL))
);
CREATE INDEX budget_reservation_open ON nexus.budget_reservation (lease_expires_at)
    WHERE state = 'reserved';

-- Rate and concurrency limits per tenant (api_key_id NULL) and per key. NULL limit = none.
CREATE TABLE nexus.rate_limit (
    tenant_id       uuid NOT NULL REFERENCES nexus.tenant (id),
    api_key_id      uuid REFERENCES nexus.api_key (id),
    requests_per_minute integer CHECK (requests_per_minute >= 1),
    tokens_per_minute   integer CHECK (tokens_per_minute >= 1),
    max_concurrency     integer CHECK (max_concurrency >= 1),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX rate_limit_scope ON nexus.rate_limit
    (tenant_id, coalesce(api_key_id, '00000000-0000-0000-0000-000000000000'::uuid));

ALTER TABLE nexus.budget ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.budget FORCE ROW LEVEL SECURITY;
CREATE POLICY budget_all ON nexus.budget FOR ALL
    USING (tenant_id = nexus.current_tenant())
    WITH CHECK (tenant_id = nexus.current_tenant());

ALTER TABLE nexus.budget_reservation ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.budget_reservation FORCE ROW LEVEL SECURITY;
CREATE POLICY budget_reservation_all ON nexus.budget_reservation FOR ALL
    USING (tenant_id = nexus.current_tenant())
    WITH CHECK (tenant_id = nexus.current_tenant());

ALTER TABLE nexus.rate_limit ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.rate_limit FORCE ROW LEVEL SECURITY;
CREATE POLICY rate_limit_all ON nexus.rate_limit FOR ALL
    USING (tenant_id = nexus.current_tenant())
    WITH CHECK (tenant_id = nexus.current_tenant());

-- Reservations are never deleted by the app role (audit trail of every attempt).
GRANT SELECT, INSERT, UPDATE ON nexus.budget TO nexus_app;
GRANT SELECT, INSERT, UPDATE (state, settled_amount, settled_by, settled_at)
    ON nexus.budget_reservation TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON nexus.rate_limit TO nexus_app;

-- The lease sweeper must find expired reservations of every tenant, but may then act on each
-- only inside that tenant's context. This function returns tenant ids only (no amounts).
CREATE FUNCTION nexus.tenants_with_expired_leases(max_tenants integer)
    RETURNS TABLE (tenant_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
        SELECT DISTINCT r.tenant_id FROM nexus.budget_reservation AS r
        WHERE r.state = 'reserved' AND r.lease_expires_at < now()
        LIMIT max_tenants
    $$;
REVOKE ALL ON FUNCTION nexus.tenants_with_expired_leases(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.tenants_with_expired_leases(integer) TO nexus_app;

-- auth_lookup also returns the tenant's and the key's rate limits (one row each, optional).
DROP FUNCTION nexus.auth_lookup(text);
CREATE FUNCTION nexus.auth_lookup(key_prefix text)
    RETURNS TABLE (
        api_key_id uuid, tenant_id uuid, project_id uuid, hash bytea, pepper_id integer,
        key_floor nexus.privacy_tier, tenant_floor nexus.privacy_tier,
        allowed_regions text[], allowed_models text[], expires_at timestamptz,
        revoked_at timestamptz, tenant_allowed_models text[],
        tenant_rpm integer, tenant_tpm integer, tenant_concurrency integer,
        key_rpm integer, key_tpm integer, key_concurrency integer)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
        SELECT k.id, k.tenant_id, k.project_id, k.hash, k.pepper_id, k.classification_floor,
               t.classification_floor, t.allowed_regions, k.allowed_models, k.expires_at,
               k.revoked_at, t.allowed_models,
               tl.requests_per_minute, tl.tokens_per_minute, tl.max_concurrency,
               kl.requests_per_minute, kl.tokens_per_minute, kl.max_concurrency
        FROM nexus.api_key AS k
        JOIN nexus.tenant AS t ON t.id = k.tenant_id
        LEFT JOIN nexus.rate_limit AS tl ON tl.tenant_id = k.tenant_id AND tl.api_key_id IS NULL
        LEFT JOIN nexus.rate_limit AS kl ON kl.tenant_id = k.tenant_id AND kl.api_key_id = k.id
        WHERE k.prefix = key_prefix
    $$;
REVOKE ALL ON FUNCTION nexus.auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.auth_lookup(text) TO nexus_app;

-- Every upstream attempt of a request (model, outcome, status, reason), content-free.
ALTER TABLE nexus.routing_decision ADD COLUMN attempts jsonb NOT NULL DEFAULT '[]';
