-- M3a: tenant allow-lists, versioned routes and full decision records (RT-1, RT-2, RT-3a,
-- RT-4, TN-6; SECURITY section 5). Every new tenant-owned table has tenant_id and FORCED
-- row-level security; the request-serving role reaches rows only for its tenant context.

-- Tenant-level model allow-list (empty = every visible model). It narrows, never widens, the
-- registry visible to the tenant; key allow-lists narrow it further.
ALTER TABLE nexus.tenant ADD COLUMN allowed_models text[] NOT NULL DEFAULT '{}';

-- The admin API (running as nexus_app inside the tenant's context) may change only this column.
CREATE POLICY tenant_update_allow_list ON nexus.tenant FOR UPDATE
    USING (id = nexus.current_tenant())
    WITH CHECK (id = nexus.current_tenant());
GRANT UPDATE (allowed_models) ON nexus.tenant TO nexus_app;

-- auth_lookup now also returns the tenant allow-list. Its result type changes, so it is
-- dropped and re-created with the same narrow contract and grants.
DROP FUNCTION nexus.auth_lookup(text);
CREATE FUNCTION nexus.auth_lookup(key_prefix text)
    RETURNS TABLE (
        api_key_id uuid, tenant_id uuid, project_id uuid, hash bytea, pepper_id integer,
        key_floor nexus.privacy_tier, tenant_floor nexus.privacy_tier,
        allowed_regions text[], allowed_models text[], expires_at timestamptz,
        revoked_at timestamptz, tenant_allowed_models text[])
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $$
        SELECT k.id, k.tenant_id, k.project_id, k.hash, k.pepper_id, k.classification_floor,
               t.classification_floor, t.allowed_regions, k.allowed_models, k.expires_at,
               k.revoked_at, t.allowed_models
        FROM nexus.api_key AS k JOIN nexus.tenant AS t ON t.id = k.tenant_id
        WHERE k.prefix = key_prefix
    $$;
REVOKE ALL ON FUNCTION nexus.auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nexus.auth_lookup(text) TO nexus_app;

-- Versioned routes. A version is immutable once written (no UPDATE/DELETE grant); changing a
-- route means inserting the next version and activating it. The definition is data only and
-- is validated by nexus.routing.routes.parse_policy before insert; the CHECK keeps any
-- strategy outside the production set (in particular learned ones) out of the table.
CREATE TABLE nexus.route (
    tenant_id  uuid NOT NULL REFERENCES nexus.tenant (id),
    name       text NOT NULL CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$'),
    version    integer NOT NULL CHECK (version >= 1),
    definition jsonb NOT NULL
        CHECK (jsonb_typeof(definition) = 'object'
               AND coalesce(definition ->> 'strategy', '') IN ('static', 'cheapest', 'rule')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, name, version)
);

-- At most one active version per route name; deleting the row deactivates the route.
CREATE TABLE nexus.route_active (
    tenant_id    uuid NOT NULL,
    name         text NOT NULL,
    version      integer NOT NULL,
    activated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, name),
    FOREIGN KEY (tenant_id, name, version) REFERENCES nexus.route (tenant_id, name, version)
);

ALTER TABLE nexus.route ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.route FORCE ROW LEVEL SECURITY;
CREATE POLICY route_read ON nexus.route FOR SELECT USING (tenant_id = nexus.current_tenant());
CREATE POLICY route_insert ON nexus.route FOR INSERT
    WITH CHECK (tenant_id = nexus.current_tenant());

ALTER TABLE nexus.route_active ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.route_active FORCE ROW LEVEL SECURITY;
CREATE POLICY route_active_all ON nexus.route_active FOR ALL
    USING (tenant_id = nexus.current_tenant())
    WITH CHECK (tenant_id = nexus.current_tenant());

GRANT SELECT, INSERT ON nexus.route TO nexus_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON nexus.route_active TO nexus_app;

-- Full decision records: the route and version used, every considered candidate with its
-- status, and the content-free selection inputs (replayable offline). Existing rows keep
-- their compact form.
ALTER TABLE nexus.routing_decision
    ADD COLUMN route         text,
    ADD COLUMN route_version integer,
    ADD COLUMN candidates    jsonb NOT NULL DEFAULT '[]',
    ADD COLUMN inputs        jsonb NOT NULL DEFAULT '{}';
