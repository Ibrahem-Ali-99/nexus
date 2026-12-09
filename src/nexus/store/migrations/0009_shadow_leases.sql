-- 0009: a strict, cross-replica cap on shadow decisions (M7 follow-up, ADR-024 addendum).
--
-- Before: replicas checked the cap against a cached count, so each could record up to one
-- route-cache TTL of decisions past it. Now a replica records a shadow decision only from a
-- lease it took here; the CHECK makes the sum of all leases (and so every decision recorded,
-- on every replica) at most max_decisions. Unused leases are lost, so the cap can under-run,
-- never over-run. decisions_recorded stays the exact count for reports.

ALTER TABLE nexus.shadow_policy
    ADD COLUMN decisions_leased bigint NOT NULL DEFAULT 0,
    ADD CONSTRAINT shadow_policy_leases_within_cap
        CHECK (decisions_leased >= 0 AND decisions_leased <= max_decisions);

-- Existing policies: what was already recorded counts as leased.
UPDATE nexus.shadow_policy SET decisions_leased = LEAST(decisions_recorded, max_decisions);

GRANT UPDATE (decisions_leased) ON nexus.shadow_policy TO nexus_app;
