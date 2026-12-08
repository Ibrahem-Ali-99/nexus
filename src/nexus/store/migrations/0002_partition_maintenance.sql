-- Partition maintenance and retention (M1 hardening; SECURITY section 7, U-18).
--
-- nexus.maintain_partitions(months_ahead, retention_months) creates the monthly UTC partitions
-- of request_log and routing_decision up to `months_ahead` months ahead, and drops whole
-- partitions that ended before the retention cutoff (the first day of the current UTC month
-- minus `retention_months` months). It never drops the current or a future month, and refuses
-- a retention below one month. Run it as the schema owner (python -m nexus.store.maintain);
-- the request-serving role cannot execute it. New partitions get no grants: nexus_app reaches
-- rows only through the RLS-protected parents.

CREATE FUNCTION nexus.maintain_partitions(months_ahead integer, retention_months integer)
    RETURNS TABLE (action text, partition_name text)
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    AS $$
DECLARE
    current_month date := date_trunc('month', now() AT TIME ZONE 'UTC')::date;
    cutoff timestamptz;
    m date;
    t text;
    part record;
BEGIN
    IF months_ahead IS NULL OR months_ahead < 1 OR months_ahead > 60 THEN
        RAISE EXCEPTION 'months_ahead must be between 1 and 60';
    END IF;
    IF retention_months IS NULL OR retention_months < 1 THEN
        RAISE EXCEPTION 'retention_months must be at least 1';
    END IF;
    cutoff := (current_month - make_interval(months => retention_months))::timestamp
        AT TIME ZONE 'UTC';

    FOR i IN 0 .. months_ahead LOOP
        m := (current_month + make_interval(months => i))::date;
        FOREACH t IN ARRAY ARRAY['request_log', 'routing_decision'] LOOP
            IF to_regclass(format('nexus.%I', t || '_' || to_char(m, 'YYYYMM'))) IS NULL THEN
                EXECUTE format(
                    'CREATE TABLE nexus.%I PARTITION OF nexus.%I FOR VALUES FROM (%L) TO (%L)',
                    t || '_' || to_char(m, 'YYYYMM'), t,
                    m::timestamp AT TIME ZONE 'UTC',
                    (m + interval '1 month')::timestamp AT TIME ZONE 'UTC');
                action := 'created';
                partition_name := t || '_' || to_char(m, 'YYYYMM');
                RETURN NEXT;
            END IF;
        END LOOP;
    END LOOP;

    -- Drop only partitions whose whole range ends at or before the cutoff.
    FOR part IN
        SELECT c.relname, p.relname AS parent,
               (regexp_match(pg_get_expr(c.relpartbound, c.oid),
                             'TO \(''([^'']+)''\)'))[1]::timestamptz AS upper_bound
        FROM pg_inherits AS i
        JOIN pg_class AS c ON c.oid = i.inhrelid
        JOIN pg_class AS p ON p.oid = i.inhparent
        JOIN pg_namespace AS n ON n.oid = p.relnamespace
        WHERE n.nspname = 'nexus' AND p.relname IN ('request_log', 'routing_decision')
    LOOP
        IF part.upper_bound IS NOT NULL AND part.upper_bound <= cutoff THEN
            EXECUTE format('ALTER TABLE nexus.%I DETACH PARTITION nexus.%I',
                           part.parent, part.relname);
            EXECUTE format('DROP TABLE nexus.%I', part.relname);
            action := 'dropped';
            partition_name := part.relname;
            RETURN NEXT;
        END IF;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION nexus.maintain_partitions(integer, integer) FROM PUBLIC;

-- Functions created later are not executable by PUBLIC unless granted explicitly
-- (defence in depth for future SECURITY DEFINER functions).
ALTER DEFAULT PRIVILEGES IN SCHEMA nexus REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
