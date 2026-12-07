"""Tenant isolation suite v1 (TN-1, NF-7, SECURITY §5), run as ``nexus_app`` through PgBouncer
in transaction mode, so server connections are shared between transactions and clients."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import asyncpg
import pytest

from nexus.auth.keys import Peppers, issue_key
from nexus.policy.registry import Registry
from nexus.store.db import Database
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
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    key_b, _ = await _seed_rows(owner, tenants.b)
    issued = issue_key("test", PEPPERS)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with database.tenant_transaction(tenants.a) as connection:
            await connection.execute(
                "INSERT INTO nexus.api_key (id, tenant_id, prefix, hash, pepper_id) "
                "VALUES ($1, $2, $3, $4, 1)",
                uuid.uuid4(),
                tenants.b,
                issued.prefix,
                issued.hash,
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
    async with database.tenant_transaction(tenants.a) as connection:
        result = await connection.execute(
            "UPDATE nexus.api_key SET revoked_at = now() WHERE id = $1", key_b
        )
    assert result == "UPDATE 0"  # another tenant's key is invisible, so untouchable
    assert await owner.fetchval("SELECT revoked_at FROM nexus.api_key WHERE id = $1", key_b) is None
    with pytest.raises(asyncpg.InsufficientPrivilegeError):  # column-level grant: revoked_at only
        async with database.tenant_transaction(tenants.b) as connection:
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
        "SELECT count(*) FROM nexus.request_log_default",  # partitions are not granted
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
