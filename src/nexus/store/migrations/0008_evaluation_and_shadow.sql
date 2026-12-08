-- 0008: evaluation history and shadow routing policies (M7, ADR-024; EV-4, RT-4, TN-6).
--
-- Shadow policies are tenant-owned candidate routes evaluated beside a live route on a sample
-- of its requests. The shadow decision never calls a provider and never changes the response;
-- it is recorded in the request's routing_decision row (column shadow), so it inherits the
-- decision record's forced RLS, retention and purge. Shadow policies are explicit (created
-- disabled-or-enabled by an admin), bounded (sample rate, decision cap) and expire within 30
-- days. The strategy CHECK keeps learned strategies (gate G1 failed) out, as for routes.

ALTER TABLE nexus.routing_decision ADD COLUMN shadow jsonb
    CHECK (shadow IS NULL OR jsonb_typeof(shadow) = 'object');

-- Shadow reports filter on the policy name inside the tenant's window.
CREATE INDEX routing_decision_shadow ON nexus.routing_decision
    (tenant_id, (shadow ->> 'name'), ts) WHERE shadow IS NOT NULL;

CREATE TABLE nexus.shadow_policy (
    tenant_id          uuid NOT NULL REFERENCES nexus.tenant (id),
    name               text NOT NULL CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$'),
    target_route       text NOT NULL
        CHECK (target_route ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$'),
    definition         jsonb NOT NULL
        CHECK (jsonb_typeof(definition) = 'object'
               AND coalesce(definition ->> 'strategy', '') IN ('static', 'cheapest', 'rule')),
    sample_rate        double precision NOT NULL CHECK (sample_rate > 0 AND sample_rate <= 1),
    max_decisions      integer NOT NULL CHECK (max_decisions BETWEEN 1 AND 10000000),
    decisions_recorded bigint NOT NULL DEFAULT 0 CHECK (decisions_recorded >= 0),
    enabled            boolean NOT NULL DEFAULT true,
    created_at         timestamptz NOT NULL DEFAULT now(),
    expires_at         timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, name),
    CHECK (expires_at > created_at AND expires_at <= created_at + interval '30 days')
);
-- One enabled shadow per live route keeps the per-request work and the reports unambiguous.
CREATE UNIQUE INDEX shadow_policy_one_enabled_per_route
    ON nexus.shadow_policy (tenant_id, target_route) WHERE enabled;

ALTER TABLE nexus.shadow_policy ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.shadow_policy FORCE ROW LEVEL SECURITY;
CREATE POLICY shadow_policy_read ON nexus.shadow_policy FOR SELECT TO nexus_app, nexus_admin
    USING (tenant_id = nexus.current_tenant());
-- The gateway only advances the decision counter (the cap); everything else is the admin's.
CREATE POLICY shadow_policy_count ON nexus.shadow_policy FOR UPDATE TO nexus_app
    USING (tenant_id = nexus.current_tenant()) WITH CHECK (tenant_id = nexus.current_tenant());
CREATE POLICY shadow_policy_admin_insert ON nexus.shadow_policy FOR INSERT TO nexus_admin
    WITH CHECK (tenant_id = nexus.current_tenant());
CREATE POLICY shadow_policy_admin_update ON nexus.shadow_policy FOR UPDATE TO nexus_admin
    USING (tenant_id = nexus.current_tenant()) WITH CHECK (tenant_id = nexus.current_tenant());
CREATE POLICY shadow_policy_admin_delete ON nexus.shadow_policy FOR DELETE TO nexus_admin
    USING (tenant_id = nexus.current_tenant());

REVOKE ALL ON nexus.shadow_policy FROM PUBLIC;
GRANT SELECT, UPDATE (decisions_recorded) ON nexus.shadow_policy TO nexus_app;
GRANT SELECT, INSERT, DELETE, UPDATE (enabled, expires_at) ON nexus.shadow_policy TO nexus_admin;

-- Evaluation run history (platform-level, operator only). Reports are content-free summaries
-- of offline runs whose artefacts live under benchmarks/results/<run_id>/.
CREATE TABLE nexus.eval_run (
    run_id              text PRIMARY KEY CHECK (run_id ~ '^eval-[a-z0-9-]{1,160}$'),
    experiment          text NOT NULL CHECK (length(experiment) BETWEEN 1 AND 128),
    dataset             text NOT NULL CHECK (length(dataset) BETWEEN 3 AND 130),
    dataset_fingerprint text NOT NULL CHECK (dataset_fingerprint ~ '^[0-9a-f]{64}$'),
    git_sha             text NOT NULL CHECK (git_sha ~ '^[0-9a-f]{40}$'),
    regression          boolean NOT NULL,
    report              jsonb NOT NULL
        CHECK (jsonb_typeof(report) = 'object' AND pg_column_size(report) <= 1048576),
    registered_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX eval_run_experiment ON nexus.eval_run (experiment, registered_at DESC);

ALTER TABLE nexus.eval_run ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.eval_run FORCE ROW LEVEL SECURITY;
CREATE POLICY eval_run_read ON nexus.eval_run FOR SELECT TO nexus_admin
    USING (nexus.operator_context());
CREATE POLICY eval_run_insert ON nexus.eval_run FOR INSERT TO nexus_admin
    WITH CHECK (nexus.operator_context());
REVOKE ALL ON nexus.eval_run FROM PUBLIC;
GRANT SELECT, INSERT ON nexus.eval_run TO nexus_admin;

-- Purge also removes the tenant's shadow policies (same body as 0006 plus that line).
CREATE OR REPLACE FUNCTION nexus.purge_deleted_tenants(grace_days integer)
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
        DELETE FROM nexus.shadow_policy WHERE shadow_policy.tenant_id = t;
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
