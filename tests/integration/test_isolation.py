"""Tenant isolation suite v1 (TN-1, NF-7, SECURITY §5), run as ``nexus_app`` through PgBouncer
in transaction mode, so server connections are shared between transactions and clients."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import asyncpg
import pytest

from nexus.auth.keys import Peppers, issue_key
from nexus.metering.ledger import PostgresLedgerStore, RecordRejectedError, UsageRecord
from nexus.policy.registry import Registry
from nexus.policy.routes_store import RouteConflictError, RouteNotFoundError, RouteStore
from nexus.store.db import Database, unavailable_as_error
from nexus.store.decisions import DecisionReader
from tests.integration.conftest import APP_URL, Tenants

pytestmark = pytest.mark.anyio

PEPPERS = Peppers({1: b"i" * 32}, 1)


async def _seed_rows(owner: asyncpg.Connection, tenant: uuid.UUID) -> tuple[uuid.UUID, str]:
    """One key, one request_log row and one decision row for ``tenant`` (inserted as owner)."""
    issued = issue_key("test", PEPPERS)
    key_id = uuid.uuid4()
    await owner.execute(
        "INSERT INTO nexus.api_key (id, tenant_id, prefix, hash, pepper_id) "
        "VALUES ($1, $2, $3, $4, 1)",
        key_id,
        tenant,
        issued.prefix,
        issued.hash,
    )
    request_id, now = uuid.uuid4(), datetime.now(UTC)
    await owner.execute(
        "INSERT INTO nexus.request_log (id, ts, tenant_id, api_key_id, model_alias, stream, "
        "status, http_status, latency_ms) VALUES ($1, $2, $3, $4, 'm', false, 'ok', 200, 1)",
        request_id,
        now,
        tenant,
        key_id,
    )
    await owner.execute(
        "INSERT INTO nexus.routing_decision (request_id, ts, tenant_id, strategy, policy_version, "
        "reason_code, classification_inputs, top_candidates) "
        "VALUES ($1, $2, $3, 'static', 'v', 'r', '{}', '[]')",
        request_id,
        now,
        tenant,
    )
    return key_id, issued.prefix


TABLES = ("tenant", "project", "api_key", "request_log", "routing_decision")


async def _visible(connection: object, table: str, tenant: uuid.UUID) -> int:
    column = "id" if table == "tenant" else "tenant_id"
    return int(
        await connection.fetchval(  # type: ignore[attr-defined]
            f"SELECT count(*) FROM nexus.{table} WHERE {column} = $1", tenant
        )
    )


async def test_no_tenant_context_sees_no_tenant_rows(
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    await _seed_rows(owner, tenants.a)
    async with database.no_tenant_transaction() as connection:
        for table in TABLES:
            assert await connection.fetchval(f"SELECT count(*) FROM nexus.{table}") == 0, table


async def test_tenant_sees_only_its_own_rows(
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    await _seed_rows(owner, tenants.a)
    await _seed_rows(owner, tenants.b)
    for me, other in ((tenants.a, tenants.b), (tenants.b, tenants.a)):
        async with database.tenant_transaction(me) as connection:
            for table in TABLES:
                assert await _visible(connection, table, me) == 1, table
                assert await _visible(connection, table, other) == 0, table


async def test_with_check_blocks_cross_tenant_writes(
    owner: asyncpg.Connection,
    database: Database,
    admin_database: Database,
    tenants: Tenants,
) -> None:
    key_b, _ = await _seed_rows(owner, tenants.b)
    issued = issue_key("test", PEPPERS)
    # The serving role cannot write keys at all (least privilege, ADR-023) ...
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with database.tenant_transaction(tenants.a) as connection:
            await connection.execute(
                "INSERT INTO nexus.api_key (id, tenant_id, prefix, hash, pepper_id) "
                "VALUES ($1, $2, $3, $4, 1)",
                uuid.uuid4(),
                tenants.a,
                issued.prefix,
                issued.hash,
            )
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with database.tenant_transaction(tenants.a) as connection:
            await connection.execute(
                "UPDATE nexus.api_key SET revoked_at = now() WHERE id = $1", key_b
            )
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with database.tenant_transaction(tenants.a) as connection:
            await connection.execute(
                "INSERT INTO nexus.request_log (id, ts, tenant_id, api_key_id, model_alias, "
                "stream, status, http_status, latency_ms) "
                "VALUES ($1, now(), $2, $3, 'm', false, 'ok', 200, 1)",
                uuid.uuid4(),
                tenants.b,
                key_b,
            )
    # ... and the admin role is still bound by RLS to the tenant in context.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with admin_database.tenant_transaction(tenants.a) as connection:
            await connection.execute(
                "INSERT INTO nexus.api_key (id, tenant_id, prefix, hash, pepper_id) "
                "VALUES ($1, $2, $3, $4, 1)",
                uuid.uuid4(),
                tenants.b,
                issued.prefix,
                issued.hash,
            )
    async with admin_database.tenant_transaction(tenants.a) as connection:
        result = await connection.execute(
            "UPDATE nexus.api_key SET revoked_at = now() WHERE id = $1", key_b
        )
    assert result == "UPDATE 0"  # another tenant's key is invisible, so untouchable
    assert await owner.fetchval("SELECT revoked_at FROM nexus.api_key WHERE id = $1", key_b) is None
    with pytest.raises(asyncpg.InsufficientPrivilegeError):  # column grant: no tenant_id moves
        async with admin_database.tenant_transaction(tenants.b) as connection:
            await connection.execute(
                "UPDATE nexus.api_key SET tenant_id = $1 WHERE id = $2", tenants.a, key_b
            )


async def test_context_never_leaks_across_pooled_transactions(
    owner: asyncpg.Connection, tenants: Tenants
) -> None:
    assert APP_URL
    await _seed_rows(owner, tenants.a)
    await _seed_rows(owner, tenants.b)
    # One client connection: consecutive transactions reuse the same pooler session.
    single = await Database.connect(APP_URL, min_size=1, max_size=1)
    try:
        async with single.tenant_transaction(tenants.a) as connection:
            assert await _visible(connection, "api_key", tenants.a) == 1
        async with single.no_tenant_transaction() as connection:
            assert await connection.fetchval("SELECT nexus.current_tenant()") is None
            assert await connection.fetchval("SELECT count(*) FROM nexus.api_key") == 0
    finally:
        await single.close()

    # Many interleaved transactions over a small server pool: each sees only its tenant.
    many = await Database.connect(APP_URL, min_size=4, max_size=16)

    async def check(tenant: uuid.UUID, other: uuid.UUID) -> None:
        async with many.tenant_transaction(tenant) as connection:
            assert await connection.fetchval("SELECT nexus.current_tenant()") == tenant
            await asyncio.sleep(0)
            assert await _visible(connection, "request_log", other) == 0
            assert await _visible(connection, "request_log", tenant) == 1

    try:
        await asyncio.gather(
            *(
                check(tenants.a, tenants.b) if i % 2 else check(tenants.b, tenants.a)
                for i in range(200)
            )
        )
    finally:
        await many.close()


async def test_app_role_cannot_bypass_rls(database: Database, tenants: Tenants) -> None:
    del tenants
    async with database.no_tenant_transaction() as connection:
        role = await connection.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        assert role is not None
        assert (role["rolsuper"], role["rolbypassrls"]) == (False, False)
    async with database.no_tenant_transaction() as connection:
        await connection.execute("SET LOCAL row_security = off")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.fetchval("SELECT count(*) FROM nexus.api_key")
    for statement in (
        "INSERT INTO nexus.model_deployment (id, alias, provider, upstream_model, endpoint, "
        "region, context_window, max_output_tokens) "
        "VALUES (gen_random_uuid(), 'x', 'p', 'u', 'https://e', 'eu', 1, 1)",
        "DELETE FROM nexus.request_log",
        "SELECT nexus.ensure_month_partitions(current_date, 1)",
        "SELECT count(*) FROM public.nexus_schema_migrations",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with database.no_tenant_transaction() as connection:
                await connection.execute(statement)


async def test_app_role_has_no_privileges_on_any_partition(owner: asyncpg.Connection) -> None:
    partitions = await owner.fetch(
        "SELECT c.oid::regclass::text AS name FROM pg_inherits AS i "
        "JOIN pg_class AS c ON c.oid = i.inhrelid "
        "WHERE i.inhparent IN ('nexus.request_log'::regclass, 'nexus.routing_decision'::regclass)"
    )
    assert len(partitions) >= 2 * 13  # the current month plus a year ahead, for both tables
    for row in partitions:
        granted = await owner.fetchval(
            "SELECT has_table_privilege('nexus_app', $1, 'SELECT,INSERT,UPDATE,DELETE')",
            row["name"],
        )
        assert granted is False, row["name"]
    assert not await owner.fetchval(
        "SELECT count(*) FROM pg_inherits WHERE inhrelid::regclass::text LIKE '%default'"
    )


async def test_revocation_is_one_way(
    owner: asyncpg.Connection, admin_database: Database, tenants: Tenants
) -> None:
    key_id, _ = await _seed_rows(owner, tenants.a)
    async with admin_database.tenant_transaction(tenants.a) as connection:
        await connection.execute(
            "UPDATE nexus.api_key SET revoked_at = now() WHERE id = $1", key_id
        )
    # Neither a policy (WITH CHECK) nor the guard trigger lets a revoked key come back.
    with pytest.raises((asyncpg.InsufficientPrivilegeError, asyncpg.RaiseError)):
        async with admin_database.tenant_transaction(tenants.a) as connection:
            await connection.execute(
                "UPDATE nexus.api_key SET revoked_at = NULL WHERE id = $1", key_id
            )
    with pytest.raises(asyncpg.RaiseError):  # not even the schema owner, short of the trigger
        await owner.execute("UPDATE nexus.api_key SET revoked_at = NULL WHERE id = $1", key_id)
    assert await owner.fetchval(
        "SELECT revoked_at IS NOT NULL FROM nexus.api_key WHERE id = $1", key_id
    )


async def test_ledger_rejects_bad_rows_permanently(
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    key_id, _ = await _seed_rows(owner, tenants.a)
    store = PostgresLedgerStore(database.tenant_transaction)

    def record(**changes: object) -> UsageRecord:
        base = UsageRecord(
            id=uuid.uuid4(), ts=datetime.now(UTC), tenant_id=tenants.a, project_id=None,
            api_key_id=key_id, model_alias="m", deployment_id=None, stream=False, status="ok",
            http_status=200, error_code=None, in_tokens=1, out_tokens=1, reasoning_tokens=None,
            usage_estimated=False, cost_usd=Decimal(0), ttft_ms=None, latency_ms=1.0,
            upstream_ms=None, trace_id=None,
        )  # fmt: skip
        return dataclasses.replace(base, **changes)  # type: ignore[arg-type]

    for bad in (
        record(model_alias="x\0"),  # NUL: Postgres text cannot store it
        record(in_tokens=-1),  # CHECK constraint
        record(out_tokens=2**31),  # int4 overflow
        record(status="weird"),  # CHECK constraint
    ):
        with pytest.raises(RecordRejectedError):
            await store.write(tenants.a, [bad])
    good = record()
    await store.write(tenants.a, [good])
    await store.write(tenants.a, [good])  # replay is idempotent
    assert (
        await owner.fetchval("SELECT count(*) FROM nexus.request_log WHERE id = $1", good.id) == 1
    )


async def test_tenant_deployment_rows_cannot_name_secrets_or_private_networks(
    owner: asyncpg.Connection, tenants: Tenants
) -> None:
    insert = (
        "INSERT INTO nexus.model_deployment (id, tenant_id, alias, provider, upstream_model, "
        "endpoint, api_key_env, region, context_window, max_output_tokens, "
        "allow_private_network) VALUES (gen_random_uuid(), $1, $2, 'p', 'u', 'https://e', $3, "
        "'eu', 1, 1, $4)"
    )
    for tenant, env, private in (
        (None, "NEXUS_KEY_PEPPERS", False),  # never usable, even globally
        (tenants.a, "OPENAI_API_KEY", False),  # tenant rows hold no server credential
        (tenants.a, None, True),  # tenant rows never reach private networks
    ):
        with pytest.raises(asyncpg.CheckViolationError):
            await owner.execute(insert, tenant, f"x-{uuid.uuid4()}", env, private)


async def test_auth_lookup_returns_only_the_principal(
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    key_id, prefix = await _seed_rows(owner, tenants.a)
    record = await database.auth_lookup(prefix)
    assert record is not None
    assert (record.api_key_id, record.tenant_id) == (key_id, tenants.a)
    assert await database.auth_lookup("0" * 16) is None
    async with database.no_tenant_transaction() as connection:
        columns = await connection.fetch("SELECT * FROM nexus.auth_lookup($1)", prefix)
    assert set(columns[0].keys()) == {
        "api_key_id", "tenant_id", "project_id", "hash", "pepper_id", "key_floor",
        "tenant_floor", "allowed_regions", "allowed_models", "expires_at", "revoked_at",
        "tenant_allowed_models", "tenant_rpm", "tenant_tpm", "tenant_concurrency",
        "key_rpm", "key_tpm", "key_concurrency", "rate_limit_mode",
    }  # fmt: skip


async def test_registry_shows_global_and_own_deployments_only(
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    for tenant in (tenants.a, tenants.b):
        await owner.execute(
            "INSERT INTO nexus.model_deployment (id, tenant_id, alias, provider, upstream_model, "
            "endpoint, region, context_window, max_output_tokens) "
            "VALUES ($1, $2, $3, 'openai_compatible', 'u', 'https://e', 'eu', 1, 1)",
            uuid.uuid4(),
            tenant,
            f"private/{tenant}",
        )
    visible = await Registry(database, ttl_seconds=0).deployments(tenants.a)
    assert f"private/{tenants.a}" in visible
    assert f"private/{tenants.b}" not in visible
    assert "mock/echo" in visible  # global seed rows


async def test_partition_maintenance_creates_ahead_and_drops_past_retention(
    owner: asyncpg.Connection, database: Database
) -> None:
    # An old month with a row in it, as if left from years ago.
    await owner.execute(
        "CREATE TABLE IF NOT EXISTS nexus.request_log_200001 PARTITION OF nexus.request_log "
        "FOR VALUES FROM ('2000-01-01 00:00+00') TO ('2000-02-01 00:00+00')"
    )
    actions = await owner.fetch("SELECT * FROM nexus.maintain_partitions(14, 13)")
    dropped = {r["partition_name"] for r in actions if r["action"] == "dropped"}
    assert "request_log_200001" in dropped
    assert await owner.fetchval("SELECT to_regclass('nexus.request_log_200001')") is None
    # Current month and the months ahead exist; running again is a no-op.
    ahead = await owner.fetchval(
        "SELECT count(*) FROM pg_inherits WHERE inhparent = 'nexus.request_log'::regclass "
        "AND pg_get_expr((SELECT relpartbound FROM pg_class WHERE oid = inhrelid), inhrelid) "
        "LIKE '%' || to_char(date_trunc('month', now() AT TIME ZONE 'UTC') "
        "+ interval '14 months', 'YYYY-MM') || '%'"
    )
    assert ahead >= 1
    assert await owner.fetch("SELECT * FROM nexus.maintain_partitions(14, 13)") == []
    # The current month is never dropped, whatever the retention.
    current = await owner.fetchval(
        "SELECT 'request_log_' || to_char(now() AT TIME ZONE 'UTC', 'YYYYMM')"
    )
    await owner.fetch("SELECT * FROM nexus.maintain_partitions(1, 1)")
    assert await owner.fetchval("SELECT to_regclass('nexus.' || $1::text)", current) is not None
    with pytest.raises(asyncpg.RaiseError):
        await owner.fetch("SELECT * FROM nexus.maintain_partitions(12, 0)")
    # The request-serving role can neither run it nor reach the new partitions directly.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with database.no_tenant_transaction() as connection:
            await connection.fetch("SELECT * FROM nexus.maintain_partitions(12, 13)")
    await owner.fetch("SELECT * FROM nexus.maintain_partitions(12, 13)")  # restore the window


# M3a: routes, tenant allow-lists and decision records ---------------------------------------
ROUTE = {"strategy": "static", "candidates": ["m/a"]}


async def test_routes_are_tenant_isolated_and_versions_immutable(
    owner: asyncpg.Connection, database: Database, admin_database: Database, tenants: Tenants
) -> None:
    store = RouteStore(admin_database, ttl_seconds=0)  # route writes: control plane only
    reader = RouteStore(database, ttl_seconds=0)
    await store.create(tenants.a, "r", ROUTE, visible_aliases=frozenset(), activate=True)
    second = await store.create(
        tenants.a,
        "r",
        ROUTE | {"candidates": ["m/a", "m/b"]},
        visible_aliases=frozenset(),
        activate=False,
    )
    assert second.version == 2
    assert [v.active for v in await store.versions(tenants.a, "r")] == [True, False]
    assert set(await reader.active(tenants.a)) == {"r"}
    assert await reader.active(tenants.b) == {}
    with pytest.raises(RouteNotFoundError):
        await store.versions(tenants.b, "r")
    with pytest.raises(RouteNotFoundError):  # tenant B cannot activate tenant A's route
        await store.activate(tenants.b, "r", 2, visible_aliases=frozenset())
    for role in (database, admin_database):
        async with role.tenant_transaction(tenants.a) as connection:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):  # versions are immutable
                await connection.execute(
                    "UPDATE nexus.route SET definition = '{}' WHERE name = 'r'"
                )
        async with role.tenant_transaction(tenants.a) as connection:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await connection.execute("DELETE FROM nexus.route WHERE name = 'r'")
    async with admin_database.tenant_transaction(tenants.b) as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # WITH CHECK on insert
            await connection.execute(
                "INSERT INTO nexus.route (tenant_id, name, version, definition) "
                "VALUES ($1, 'x', 1, '{\"strategy\": \"static\"}')",
                tenants.a,
            )
        # Cross-tenant activation rows are refused by the policy too.
    async with admin_database.tenant_transaction(tenants.b) as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.execute(
                "INSERT INTO nexus.route_active (tenant_id, name, version) VALUES ($1, 'r', 1)",
                tenants.a,
            )
    # The database refuses learned strategies even if the validation layer were bypassed.
    with pytest.raises(asyncpg.CheckViolationError):
        await owner.execute(
            "INSERT INTO nexus.route (tenant_id, name, version, definition) "
            "VALUES ($1, 'k', 1, '{\"strategy\": \"knn\"}')",
            tenants.a,
        )
    await store.deactivate(tenants.a, "r")
    assert await reader.active(tenants.a) == {}


async def test_route_create_maps_data_conflicts_not_to_unavailable(
    owner: asyncpg.Connection, admin_database: Database, tenants: Tenants
) -> None:
    """Integrity errors are the caller's problem (409/404), never a 503 'store unavailable'."""
    store = RouteStore(admin_database, ttl_seconds=0)
    with pytest.raises(RouteNotFoundError):  # unknown tenant: foreign-key violation
        await store.create(uuid.uuid4(), "r", ROUTE, visible_aliases=frozenset(), activate=False)
    # A concurrent writer's version collision surfaces as a conflict, not an outage.
    with pytest.raises(asyncpg.UniqueViolationError):
        async with unavailable_as_error():
            raise asyncpg.UniqueViolationError("duplicate")
    with pytest.raises(asyncpg.CheckViolationError):  # non-object definitions are refused
        await owner.execute(
            "INSERT INTO nexus.route (tenant_id, name, version, definition) "
            "VALUES ($1, 'arr', 1, '[\"static\"]')",
            tenants.a,
        )


async def test_route_name_must_not_shadow_an_alias(database: Database, tenants: Tenants) -> None:
    store = RouteStore(database, ttl_seconds=0)
    with pytest.raises(RouteConflictError):
        await store.create(
            tenants.a, "m/a", ROUTE, visible_aliases=frozenset({"m/a"}), activate=True
        )


async def test_tenant_allow_list_is_set_only_for_the_context_tenant(
    owner: asyncpg.Connection, database: Database, admin_database: Database, tenants: Tenants
) -> None:
    store = RouteStore(admin_database, ttl_seconds=0)
    await store.set_tenant_allowed_models(tenants.a, ("m/a",))
    async with database.tenant_transaction(tenants.a) as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # serving cannot change policy
            await connection.execute("UPDATE nexus.tenant SET allowed_models = '{m/b}'")
    async with admin_database.tenant_transaction(tenants.b) as connection:
        # Tenant B's context cannot see, so cannot change, tenant A's row.
        result = await connection.execute(
            "UPDATE nexus.tenant SET allowed_models = '{m/b}' WHERE id = $1", tenants.a
        )
        assert result == "UPDATE 0"
    _, prefix = await _seed_rows(owner, tenants.a)
    record = await database.auth_lookup(prefix)
    assert record is not None
    assert record.tenant_allowed_models == ("m/a",)
    async with admin_database.tenant_transaction(tenants.a) as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # name is not a granted column
            await connection.execute("UPDATE nexus.tenant SET name = 'renamed'")
    assert (
        await owner.fetchval("SELECT allowed_models FROM nexus.tenant WHERE id = $1", tenants.b)
        == []
    )


async def test_decisions_are_readable_only_by_their_tenant(
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    await _seed_rows(owner, tenants.a)
    reader = DecisionReader(database)
    [record] = await reader.recent(tenants.a, limit=10, before=None)
    assert await reader.get(tenants.a, uuid.UUID(record["request_id"])) is not None
    assert await reader.get(tenants.b, uuid.UUID(record["request_id"])) is None
    assert await reader.recent(tenants.b, limit=10, before=None) == []
