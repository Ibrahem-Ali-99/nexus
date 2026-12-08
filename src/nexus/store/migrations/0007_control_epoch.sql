-- 0007: a control-plane epoch in Postgres (M6 follow-up, ADR-023 addendum).
--
-- Pub/sub invalidation has no delivery guarantee: when the admin replica cannot publish while
-- other replicas stay subscribed, those replicas keep cached principals and policy until their
-- TTL. Every admin change that invalidates caches now also increments this counter in its own
-- transaction; each replica polls it every few seconds and clears its caches when it moved,
-- so a failed publish costs at most one poll interval of staleness, not a TTL.
--
-- Not tenant data (one global counter), but kept under forced RLS like every other table.

CREATE TABLE nexus.control_epoch (
    id         boolean PRIMARY KEY DEFAULT true CHECK (id),
    epoch      bigint NOT NULL DEFAULT 0,
    changed_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO nexus.control_epoch DEFAULT VALUES;

ALTER TABLE nexus.control_epoch ENABLE ROW LEVEL SECURITY;
ALTER TABLE nexus.control_epoch FORCE ROW LEVEL SECURITY;
CREATE POLICY control_epoch_read ON nexus.control_epoch FOR SELECT TO nexus_app, nexus_admin
    USING (true);
CREATE POLICY control_epoch_bump ON nexus.control_epoch FOR UPDATE TO nexus_admin
    USING (true) WITH CHECK (true);

REVOKE ALL ON nexus.control_epoch FROM PUBLIC;
GRANT SELECT (epoch) ON nexus.control_epoch TO nexus_app;
GRANT SELECT (epoch), UPDATE (epoch, changed_at) ON nexus.control_epoch TO nexus_admin;

-- The epoch only moves forward.
CREATE FUNCTION nexus.control_epoch_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
BEGIN
    IF NEW.epoch <= OLD.epoch THEN
        RAISE EXCEPTION 'the control epoch only increases';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER control_epoch_guard BEFORE UPDATE ON nexus.control_epoch
    FOR EACH ROW EXECUTE FUNCTION nexus.control_epoch_guard();
