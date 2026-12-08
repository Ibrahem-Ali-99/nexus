-- NEXUS first migration (M1.4, TN-1, SECURITY §5).
-- Runs as the schema owner. Every tenant-owned table has tenant_id and FORCED row-level
-- security from this first migration. The request-serving role nexus_app is not the owner,
-- has no BYPASSRLS and sees no tenant rows unless a transaction-local tenant context is set
-- (global registry rows and their prices are readable without one).

CREATE SCHEMA nexus;
REVOKE ALL ON SCHEMA nexus FROM PUBLIC;

CREATE TYPE nexus.privacy_tier AS ENUM ('public', 'zdr', 'restricted');

-- The tenant context is transaction-local (set_config(..., true)); unset or empty means "no
-- tenant", and every policy then evaluates to no rows.
CREATE FUNCTION nexus.current_tenant() RETURNS uuid
    LANGUAGE sql STABLE PARALLEL SAFE
    AS $$ SELECT NULLIF(current_setting('nexus.tenant_id', true), '')::uuid $$;

CREATE TABLE nexus.tenant (
    id                   uuid PRIMARY KEY,
    name                 text NOT NULL UNIQUE,
    classification_floor nexus.privacy_tier NOT NULL DEFAULT 'public',
    allowed_regions      text[] NOT NULL DEFAULT '{}',  -- empty = no region restriction
    created_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE nexus.project (
    id         uuid PRIMARY KEY,
    tenant_id  uuid NOT NULL REFERENCES nexus.tenant (id),
    name       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, name),
    UNIQUE (tenant_id, id)
);

CREATE TABLE nexus.api_key (
    id                   uuid PRIMARY KEY,
    tenant_id            uuid NOT NULL REFERENCES nexus.tenant (id),
    project_id           uuid,
    prefix               text NOT NULL UNIQUE,          -- public lookup handle, not a secret
    hash                 bytea NOT NULL,                -- HMAC-SHA-256(pepper[pepper_id], secret)
    pepper_id            integer NOT NULL,
    classification_floor nexus.privacy_tier NOT NULL DEFAULT 'public',
    allowed_models       text[] NOT NULL DEFAULT '{}',  -- empty = every visible model
    expires_at           timestamptz,
    revoked_at           timestamptz,
    created_at           timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, project_id) REFERENCES nexus.project (tenant_id, id)
);

-- Model registry (PV-5). tenant_id NULL = global, operator-managed; tenant rows are P2 (TN-4).
CREATE TABLE nexus.model_deployment (
    id                    uuid PRIMARY KEY,
    tenant_id             uuid REFERENCES nexus.tenant (id),
    alias                 text NOT NULL,                -- the client-facing model name
    provider              text NOT NULL,                -- adapter: 'openai_compatible'
    upstream_model        text NOT NULL,
    endpoint              text NOT NULL,                -- base URL, e.g. https://api.example/v1
    api_key_env           text,                         -- NAME of the env var holding the key
    privacy_tier          nexus.privacy_tier NOT NULL DEFAULT 'public',
    tier_attested_by      text,
    region                text NOT NULL,
    context_window        integer NOT NULL CHECK (context_window > 0),
    max_output_tokens     integer NOT NULL CHECK (max_output_tokens > 0),
    capabilities          text[] NOT NULL DEFAULT '{}',
    allow_private_network boolean NOT NULL DEFAULT false,  -- operator-only SSRF allowance
    enabled               boolean NOT NULL DEFAULT true,
    created_at            timestamptz NOT NULL DEFAULT now(),
    -- An env var NAME only; NEXUS_* names are the gateway's own secrets and are never usable.
    CHECK (api_key_env ~ '^[A-Z][A-Z0-9_]{0,127}$' AND api_key_env NOT LIKE 'NEXUS\_%'),
    -- Tenant-owned rows (P2) may never reach private networks or name a server secret.
    CHECK (tenant_id IS NULL OR (allow_private_network = false AND api_key_env IS NULL))
);
CREATE UNIQUE INDEX model_deployment_alias
    ON nexus.model_deployment (COALESCE(tenant_id, '00000000-0000-0000-0000-000000000000'), alias);

CREATE TABLE nexus.price (
    deployment_id         uuid NOT NULL REFERENCES nexus.model_deployment (id),
    effective_from        timestamptz NOT NULL,
    input_per_mtok        numeric(18, 9) NOT NULL CHECK (input_per_mtok >= 0),
    output_per_mtok       numeric(18, 9) NOT NULL CHECK (output_per_mtok >= 0),
    cached_input_per_mtok numeric(18, 9) CHECK (cached_input_per_mtok >= 0),
    reasoning_per_mtok    numeric(18, 9) CHECK (reasoning_per_mtok >= 0),
    PRIMARY KEY (deployment_id, effective_from)
);

-- Usage ledger and request log (M1.6). Range-partitioned by month; policies on the parent.
CREATE TABLE nexus.request_log (
    id               uuid NOT NULL,
    ts               timestamptz NOT NULL,
    tenant_id        uuid NOT NULL,
    project_id       uuid,
    api_key_id       uuid NOT NULL,
    model_alias      text NOT NULL,
    deployment_id    uuid,
    stream           boolean NOT NULL,
    status           text NOT NULL
        CHECK (status IN ('ok', 'client_error', 'upstream_error', 'cancelled', 'rejected')),
    http_status      integer NOT NULL CHECK (http_status BETWEEN 100 AND 599),
    error_code       text,
    in_tokens        integer NOT NULL DEFAULT 0 CHECK (in_tokens >= 0),
    out_tokens       integer NOT NULL DEFAULT 0 CHECK (out_tokens >= 0),
    reasoning_tokens integer CHECK (reasoning_tokens >= 0),
    usage_estimated  boolean NOT NULL DEFAULT false,
    cost_usd         numeric(18, 9) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    ttft_ms          double precision,
    latency_ms       double precision NOT NULL,
    upstream_ms      double precision,
    trace_id         text,
    PRIMARY KEY (id, ts)
) PARTITION BY RANGE (ts);

-- Compact routing decision record for every request (RT-4). Linked to request_log by
-- (request_id, ts) without a DB-level FK (batched asynchronous writes).
CREATE TABLE nexus.routing_decision (
    request_id            uuid NOT NULL,
    ts                    timestamptz NOT NULL,
    tenant_id             uuid NOT NULL,
    strategy              text NOT NULL,
    policy_version        text NOT NULL,
    chosen                text,
    reason_code           text NOT NULL,
    classification_inputs jsonb NOT NULL,
    top_candidates        jsonb NOT NULL,
    PRIMARY KEY (request_id, ts)
) PARTITION BY RANGE (ts);

-- Monthly UTC partitions, created ahead of time. There is deliberately NO default partition:
-- a default partition holding rows for a future month blocks creating that month later.
-- A row for a month without a partition fails to insert; the ledger keeps it spilled on
-- disk and replays it once the partition exists. A scheduled partition/retention job is a
-- required operational follow-up (documented in the roadmap).
CREATE FUNCTION nexus.ensure_month_partitions(first_month date, months integer) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    m date;
    t text;
BEGIN
    FOR i IN 0 .. months - 1 LOOP
        m := (date_trunc('month', first_month) + make_interval(months => i))::date;
        FOREACH t IN ARRAY ARRAY['request_log', 'routing_decision'] LOOP
            EXECUTE format(
                'CREATE TABLE IF NOT EXISTS nexus.%I PARTITION OF nexus.%I FOR VALUES FROM (%L) TO (%L)',
                t || '_' || to_char(m, 'YYYYMM'), t,
                m::timestamp AT TIME ZONE 'UTC',
                (m + interval '1 month')::timestamp AT TIME ZONE 'UTC');
        END LOOP;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION nexus.ensure_month_partitions(date, integer) FROM PUBLIC;
-- One month back covers clock skew and replay of recently spilled rows.
SELECT nexus.ensure_month_partitions(((now() AT TIME ZONE 'UTC') - interval '1 month')::date, 14);

CREATE INDEX request_log_tenant_ts ON nexus.request_log (tenant_id, ts);
CREATE INDEX routing_decision_tenant_ts ON nexus.routing_decision (tenant_id, ts);
CREATE INDEX api_key_tenant ON nexus.api_key (tenant_id);

-- Row-level security --------------------------------------------------------------------
ALTER TABLE nexus.tenant ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.tenant FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_read ON nexus.tenant FOR SELECT USING (id = nexus.current_tenant());

ALTER TABLE nexus.project ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.project FORCE ROW LEVEL SECURITY;
CREATE POLICY project_read ON nexus.project FOR SELECT USING (tenant_id = nexus.current_tenant());

ALTER TABLE nexus.api_key ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.api_key FORCE ROW LEVEL SECURITY;
CREATE POLICY api_key_read ON nexus.api_key FOR SELECT USING (tenant_id = nexus.current_tenant());
CREATE POLICY api_key_insert ON nexus.api_key FOR INSERT WITH CHECK (tenant_id = nexus.current_tenant());
-- Revocation is one-way: the app role may set revoked_at, never clear it.
CREATE POLICY api_key_update ON nexus.api_key FOR UPDATE
    USING (tenant_id = nexus.current_tenant())
    WITH CHECK (tenant_id = nexus.current_tenant() AND revoked_at IS NOT NULL);

ALTER TABLE nexus.model_deployment ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.model_deployment FORCE ROW LEVEL SECURITY;
-- Global rows are readable by every tenant; tenant rows only by their tenant. No write policy:
-- the app role cannot write the registry (global rows are operator-only, SECURITY §4).
CREATE POLICY model_deployment_read ON nexus.model_deployment FOR SELECT
    USING (tenant_id IS NULL OR tenant_id = nexus.current_tenant());

-- Prices inherit the visibility of their deployment (the subquery runs under the caller's
-- model_deployment policy), so a tenant-owned deployment's prices are visible only to it.
ALTER TABLE nexus.price ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.price FORCE ROW LEVEL SECURITY;
CREATE POLICY price_read ON nexus.price FOR SELECT
    USING (EXISTS (SELECT 1 FROM nexus.model_deployment AS d WHERE d.id = deployment_id));

ALTER TABLE nexus.request_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.request_log FORCE ROW LEVEL SECURITY;
CREATE POLICY request_log_read ON nexus.request_log FOR SELECT USING (tenant_id = nexus.current_tenant());
CREATE POLICY request_log_insert ON nexus.request_log FOR INSERT WITH CHECK (tenant_id = nexus.current_tenant());

ALTER TABLE nexus.routing_decision ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.routing_decision FORCE ROW LEVEL SECURITY;
CREATE POLICY routing_decision_read ON nexus.routing_decision FOR SELECT
    USING (tenant_id = nexus.current_tenant());
CREATE POLICY routing_decision_insert ON nexus.routing_decision FOR INSERT
    WITH CHECK (tenant_id = nexus.current_tenant());

-- Authentication bootstrap: the tenant is unknown before the key is verified, so a narrow
-- SECURITY DEFINER function returns only the principal fields for one key prefix. The caller
-- compares the HMAC in constant time. It runs as the schema owner, which must bypass RLS
-- (superuser or BYPASSRLS; the migration CLI refuses to run otherwise).
CREATE FUNCTION nexus.auth_lookup(key_prefix text)
    RETURNS TABLE (
        api_key_id uuid, tenant_id uuid, project_id uuid, hash bytea, pepper_id integer,
        key_floor nexus.privacy_tier, tenant_floor nexus.privacy_tier,
        allowed_regions text[], allowed_models text[], expires_at timestamptz,
        revoked_at timestamptz)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
        SELECT k.id, k.tenant_id, k.project_id, k.hash, k.pepper_id, k.classification_floor,
               t.classification_floor, t.allowed_regions, k.allowed_models, k.expires_at,
               k.revoked_at
        FROM nexus.api_key AS k JOIN nexus.tenant AS t ON t.id = k.tenant_id
        WHERE k.prefix = key_prefix
    $$;
REVOKE ALL ON FUNCTION nexus.auth_lookup(text) FROM PUBLIC;

-- Grants for the request-serving role (created by the migration runner) ---------------------
GRANT USAGE ON SCHEMA nexus TO nexus_app;
GRANT EXECUTE ON FUNCTION nexus.current_tenant() TO nexus_app;
GRANT EXECUTE ON FUNCTION nexus.auth_lookup(text) TO nexus_app;
GRANT SELECT ON nexus.tenant, nexus.project, nexus.model_deployment, nexus.price TO nexus_app;
GRANT SELECT, INSERT ON nexus.api_key TO nexus_app;
GRANT UPDATE (revoked_at) ON nexus.api_key TO nexus_app;
GRANT SELECT, INSERT ON nexus.request_log, nexus.routing_decision TO nexus_app;
-- No grants on individual partitions: access goes through the parents and their policies.
