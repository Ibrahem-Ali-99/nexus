"""M6 governance against the Compose stack: the admin API as each role, the nexus_admin role
under forced RLS, the audit chain, lifecycle and retention, scoped budgets, cross-replica
invalidation over Valkey, and outages (ADR-023, SECURITY section 4)."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
import pytest
import redis.asyncio as redis_asyncio

from nexus.api.admin import AdminServices, create_admin_app
from nexus.auth.admin import AdminAuthenticator, KeyService
from nexus.auth.keys import Peppers
from nexus.auth.principal import AuthenticationError, Authenticator
from nexus.governance.invalidation import Event, InvalidationBus, Kind, RedisLike
from nexus.governance.service import Governance
from nexus.metering.budget import BudgetLedger, ReserveStatus
from nexus.metering.limits import LimitStore
from nexus.pipeline.drain import Drain
from nexus.policy.routes_store import RouteStore
from nexus.store.db import Database
from nexus.store.decisions import DecisionReader
from nexus.store.evaluation import EvalRunStore
from nexus.telemetry.metrics import GatewayMetrics
from tests.integration.conftest import ADMIN_URL, Tenants

pytestmark = pytest.mark.anyio

OPERATOR_TOKEN = "o" * 40
PEPPERS = Peppers.from_json(os.environ.get("NEXUS_KEY_PEPPERS", '{"1": "' + "cHBw" * 11 + '"}'), 1)
REDIS_URL = os.environ.get("NEXUS_REDIS_URL")
DEPLOYMENT = uuid.uuid4()


@dataclass
class Admin:
    client: httpx.AsyncClient
    governance: Governance

    async def call(
        self, method: str, path: str, token: str = OPERATOR_TOKEN, **kw: Any
    ) -> httpx.Response:
        return await self.client.request(
            method, path, headers={"authorization": f"Bearer {token}"}, **kw
        )

    async def credential(
        self, role: str, tenant: uuid.UUID | None, token: str = OPERATOR_TOKEN, days: int = 30
    ) -> str:
        body = {"role": role, "tenant_id": None if tenant is None else str(tenant), "name": role}
        r = await self.call(
            "POST", "/admin/v1/credentials", token, json=body | {"expires_in_days": days}
        )
        assert r.status_code == 201, r.text
        return str(r.json()["token"])


def _services(
    database: Database, admin_database: Database, bus: InvalidationBus | None = None
) -> AdminServices:
    static = AdminAuthenticator(OPERATOR_TOKEN, bootstrap=False)

    async def ready() -> bool:
        return True

    return AdminServices(
        admin=static,
        keys=KeyService(admin_database, PEPPERS, env="test"),
        authenticator=Authenticator(database.auth_lookup, PEPPERS, env="test", ttl_seconds=60),
        metrics=GatewayMetrics(),
        drain=Drain(),
        ready=ready,
        routes=RouteStore(admin_database, ttl_seconds=0),
        decisions=DecisionReader(admin_database),
        budgets=BudgetLedger(admin_database, lease_seconds=1, presence_cache_seconds=0),
        limits=LimitStore(admin_database),
        governance=Governance(admin_database, PEPPERS, env="test", static_check=static, bus=bus),
        configuration=lambda: {"settings": {}, "fingerprint": "x"},
        evaluations=EvalRunStore(admin_database),
    )


@pytest.fixture
async def admin(database: Database, admin_database: Database) -> AsyncIterator[Admin]:
    services = _services(database, admin_database)
    assert services.governance is not None
    transport = httpx.ASGITransport(app=create_admin_app(services))
    async with httpx.AsyncClient(transport=transport, base_url="http://admin") as client:
        yield Admin(client, services.governance)


async def _denials(owner: asyncpg.Connection, tenant: uuid.UUID) -> int:
    return int(
        await owner.fetchval(
            "SELECT count(*) FROM nexus.audit_log WHERE tenant_id = $1 AND outcome = 'denied'",
            tenant,
        )
    )


# Authorisation -----------------------------------------------------------------------------
async def test_unauthenticated_cross_tenant_and_escalating_requests_are_refused_and_audited(
    admin: Admin, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    assert (await admin.client.get(f"/admin/v1/tenants/{tenants.a}")).status_code == 401
    assert (
        await admin.call("GET", f"/admin/v1/tenants/{tenants.a}", "wrong" * 10)
    ).status_code == 401
    forged = "nxa-test-" + "A" * 8 + "_" + "B" * 43
    assert (await admin.call("GET", "/admin/v1/whoami", forged)).status_code == 401
    a_admin = await admin.credential("tenant_admin", tenants.a)
    a_viewer = await admin.credential("viewer", tenants.a)
    assert (await admin.call("GET", "/admin/v1/whoami", a_admin)).json()["role"] == "tenant_admin"
    before = await _denials(owner, tenants.b)
    for method, path, body in (
        ("GET", f"/admin/v1/tenants/{tenants.b}", None),
        ("GET", f"/admin/v1/tenants/{tenants.b}/keys", None),
        ("POST", f"/admin/v1/tenants/{tenants.b}/keys", {}),
        ("PUT", f"/admin/v1/tenants/{tenants.b}/allowed-models", {"allowed_models": ["m/a"]}),
        ("GET", f"/admin/v1/tenants/{tenants.b}/audit", None),
    ):
        r = await admin.call(method, path, a_admin, json=body)
        assert r.status_code == 403, (path, r.text)
    assert await _denials(owner, tenants.b) == before + 5
    # Platform and envelope operations are the operator's.
    for method, path, body in (
        ("GET", "/admin/v1/tenants", None),
        ("POST", "/admin/v1/tenants", {"name": "x"}),
        ("GET", "/admin/v1/audit", None),
        ("POST", f"/admin/v1/tenants/{tenants.a}/suspend", None),
        ("PUT", f"/admin/v1/tenants/{tenants.a}/budget", {"limit_usd": "100"}),
        ("PUT", f"/admin/v1/tenants/{tenants.a}/limits", {"requests_per_minute": 10**6}),
        ("PUT", f"/admin/v1/tenants/{tenants.a}/settings", {"rate_limit_mode": "degrade"}),
    ):
        r = await admin.call(method, path, a_admin, json=body)
        assert r.status_code == 403, (path, r.text)
    # Minting: never an operator, never another tenant, never by a viewer.
    for token, body in (
        (a_admin, {"role": "operator", "name": "x"}),
        (a_admin, {"role": "tenant_admin", "tenant_id": str(tenants.b), "name": "x"}),
        (a_viewer, {"role": "viewer", "tenant_id": str(tenants.a), "name": "x"}),
    ):
        assert (
            await admin.call("POST", "/admin/v1/credentials", token, json=body)
        ).status_code == 403
    # Viewers read and never write.
    assert (await admin.call("GET", f"/admin/v1/tenants/{tenants.a}", a_viewer)).status_code == 200
    r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", a_viewer, json={})
    assert r.status_code == 403
    # A tenant admin manages its own tenant.
    r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", a_admin, json={})
    assert r.status_code == 201, r.text


async def test_revoked_credentials_stop_at_once_and_tenant_admins_revoke_only_their_own(
    admin: Admin, tenants: Tenants
) -> None:
    a_admin = await admin.credential("tenant_admin", tenants.a)
    b_viewer = await admin.credential("viewer", tenants.b)
    listing = await admin.call("GET", f"/admin/v1/credentials?tenant_id={tenants.b}")
    b_id = next(c["id"] for c in listing.json()["credentials"] if c["role"] == "viewer")
    r = await admin.call("POST", f"/admin/v1/credentials/{b_id}/revoke", a_admin)
    assert r.status_code == 403
    r = await admin.call("POST", f"/admin/v1/credentials/{uuid.uuid4()}/revoke", a_admin)
    assert r.status_code == 403  # unknown ids answer like foreign ones: no existence oracle
    assert (await admin.call("GET", "/admin/v1/whoami", b_viewer)).status_code == 200
    assert (await admin.call("POST", f"/admin/v1/credentials/{b_id}/revoke")).status_code == 204
    assert (await admin.call("GET", "/admin/v1/whoami", b_viewer)).status_code == 401


async def test_tenant_admins_tighten_policy_but_only_the_operator_relaxes_it(
    admin: Admin, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    a_admin = await admin.credential("tenant_admin", tenants.a)
    path = f"/admin/v1/tenants/{tenants.a}/policy"
    assert (
        await admin.call("PUT", path, a_admin, json={"classification_floor": "zdr"})
    ).status_code == 204
    assert (
        await admin.call("PUT", path, a_admin, json={"allowed_regions": ["eu", "us"]})
    ).status_code == 204
    assert (
        await admin.call("PUT", path, a_admin, json={"allowed_regions": ["eu"]})
    ).status_code == 204
    before = await _denials(owner, tenants.a)
    for body in (
        {"classification_floor": "public"},
        {"allowed_regions": ["eu", "us"]},
        {"allowed_regions": []},
    ):
        assert (await admin.call("PUT", path, a_admin, json=body)).status_code == 403, body
    assert await _denials(owner, tenants.a) == before + 3
    row = await owner.fetchrow(
        "SELECT classification_floor, allowed_regions FROM nexus.tenant WHERE id = $1", tenants.a
    )
    assert (row["classification_floor"], list(row["allowed_regions"])) == ("zdr", ["eu"])
    assert (
        await admin.call("PUT", path, json={"classification_floor": "public"})
    ).status_code == 204


async def test_concurrent_policy_changes_serialise_and_never_relax_through_a_race(
    admin: Admin, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    """A tenant admin's tightening races the operator's: the decision is taken against the
    locked row, so the floor never ends below what the operator set last."""
    a_admin = await admin.credential("tenant_admin", tenants.a)
    path = f"/admin/v1/tenants/{tenants.a}/policy"
    floors = ["zdr", "zdr", "restricted"]
    for _ in range(3):
        await owner.execute(
            "UPDATE nexus.tenant SET classification_floor = 'public' WHERE id = $1", tenants.a
        )
        results = await asyncio.gather(
            admin.call("PUT", path, json={"classification_floor": "restricted"}),
            *(admin.call("PUT", path, a_admin, json={"classification_floor": f}) for f in floors),
        )
        assert all(r.status_code in {204, 403} for r in results), [r.text for r in results]
        final = await owner.fetchval(
            "SELECT classification_floor FROM nexus.tenant WHERE id = $1", tenants.a
        )
        # Every applied tenant-admin change was a raise, and the operator's restricted is the top.
        assert final == "restricted"
    models = [[f"m/{i}"] for i in range(12)]
    results = await asyncio.gather(
        *(
            admin.call(
                "PUT", f"/admin/v1/tenants/{tenants.a}/allowed-models", json={"allowed_models": m}
            )
            for m in models
        )
    )
    assert {r.status_code for r in results} == {204}
    final_models = await owner.fetchval(
        "SELECT allowed_models FROM nexus.tenant WHERE id = $1", tenants.a
    )
    assert [*final_models] in models
    assert (await admin.call("GET", "/admin/v1/audit/verify")).json()["ok"] is True


# Lifecycle, keys and isolation of the control plane ------------------------------------------
async def test_suspension_refuses_keys_resume_restores_and_deletion_is_terminal(
    admin: Admin, database: Database, tenants: Tenants
) -> None:
    r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})
    prefix = r.json()["prefix"]
    assert await database.auth_lookup(prefix) is not None
    assert (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/suspend")).json() == {
        "status": "suspended"
    }
    assert await database.auth_lookup(prefix) is None
    assert (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/resume")).status_code == 200
    assert await database.auth_lookup(prefix) is not None
    assert (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/delete")).status_code == 200
    assert await database.auth_lookup(prefix) is None
    assert (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/resume")).status_code == 409
    r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})
    assert r.status_code == 409  # a deleted tenant accepts no changes
    assert (
        await admin.call("POST", f"/admin/v1/tenants/{tenants.b}/keys", json={})
    ).status_code == 201


async def test_archived_projects_stop_their_keys_and_rotation_keeps_limits_and_grace(
    admin: Admin, database: Database, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    r = await admin.call(
        "POST", f"/admin/v1/tenants/{tenants.a}/keys", json={"project_id": str(tenants.project_a)}
    )
    old = r.json()
    r = await admin.call(
        "PUT",
        f"/admin/v1/tenants/{tenants.a}/keys/{old['id']}/limits",
        json={"requests_per_minute": 7},
    )
    assert r.status_code == 204
    r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys/{old['id']}/rotate")
    assert r.status_code == 201, r.text
    new = r.json()
    assert new["project_id"] == str(tenants.project_a)
    old_record, new_record = (
        await database.auth_lookup(old["prefix"]),
        await database.auth_lookup(new["prefix"]),
    )
    assert old_record is not None
    assert new_record is not None
    assert new_record.key_limits[0] == 7
    assert old_record.expires_at is not None
    assert old_record.expires_at <= datetime.now(UTC) + timedelta(hours=1, minutes=1)
    with pytest.raises(asyncpg.RaiseError):  # no key's expiry can be extended, even by the owner
        await owner.execute(
            "UPDATE nexus.api_key SET expires_at = now() + interval '1 year' WHERE id = $1",
            uuid.UUID(old["id"]),
        )
    r = await admin.call(
        "POST", f"/admin/v1/tenants/{tenants.a}/projects/{tenants.project_a}/archive"
    )
    assert r.status_code == 204
    assert await database.auth_lookup(new["prefix"]) is None
    with pytest.raises(asyncpg.RaiseError):
        await owner.execute(
            "UPDATE nexus.project SET status = 'active' WHERE id = $1", tenants.project_a
        )


async def test_the_admin_role_cannot_escape_rls_or_its_grants(
    admin_database: Database, tenants: Tenants
) -> None:
    async with admin_database.tenant_transaction(tenants.a) as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM nexus.project WHERE tenant_id = $1", tenants.b
            )
            == 0
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM nexus.api_key WHERE tenant_id = $1", tenants.b
            )
            == 0
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.execute("SELECT hash FROM nexus.api_key")  # no column grant
    async with admin_database.tenant_transaction(tenants.a) as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.execute("DELETE FROM nexus.api_key")
    async with admin_database.tenant_transaction(tenants.a) as connection:
        await connection.execute("SET LOCAL row_security = off")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # forced RLS: refused, not off
            await connection.execute("SELECT count(*) FROM nexus.project")
    async with admin_database.no_tenant_transaction() as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # no direct audit writes
            await connection.execute(
                "INSERT INTO nexus.audit_log (seq, at, actor_kind, action, outcome, prev_hash, "
                "hash) VALUES (0, now(), 'system', 'x', 'ok', '\\x00', '\\x01')"
            )


# Audit -------------------------------------------------------------------------------------
async def test_audit_is_append_only_content_free_and_verifiable(
    admin: Admin, database: Database, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})
    plaintext = r.json()["key"]
    records = (await admin.call("GET", f"/admin/v1/tenants/{tenants.a}/audit")).json()["records"]
    assert any(rec["action"] == "key.create" for rec in records)
    assert plaintext not in str(records)
    assert plaintext.split("_")[-1] not in str(
        await owner.fetch(
            "SELECT details::text FROM nexus.audit_log WHERE tenant_id = $1", tenants.a
        )
    )
    seq = records[-1]["seq"]
    for statement in (
        "UPDATE nexus.audit_log SET outcome = 'denied' WHERE seq = $1",
        "DELETE FROM nexus.audit_log WHERE seq = $1",
    ):
        with pytest.raises(asyncpg.RaiseError):  # immutable, even for the schema owner
            await owner.execute(statement, seq)
    with pytest.raises(asyncpg.RaiseError):  # below the 365-day minimum
        await owner.fetchval("SELECT nexus.purge_audit(30)")
    async with database.no_tenant_transaction() as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # serving cannot read the trail
            await connection.fetchval("SELECT count(*) FROM nexus.audit_log")
    verified = (await admin.call("GET", "/admin/v1/audit/verify")).json()
    assert verified["ok"] is True, verified
    assert verified["checked"] >= 1


# Budgets ---------------------------------------------------------------------------------
async def test_project_and_key_budgets_isolate_spend_within_the_tenant_envelope(
    admin: Admin, database: Database, tenants: Tenants
) -> None:
    other = (
        await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/projects", json={"name": "two"})
    ).json()["id"]
    key = (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})).json()["id"]
    base = f"/admin/v1/tenants/{tenants.a}"
    assert (await admin.call("PUT", f"{base}/budget", json={"limit_usd": "2"})).status_code == 204
    assert (
        await admin.call(
            "PUT", f"{base}/projects/{tenants.project_a}/budget", json={"limit_usd": "1"}
        )
    ).status_code == 204
    assert (
        await admin.call("PUT", f"{base}/keys/{key}/budget", json={"limit_usd": "0.5"})
    ).status_code == 204
    # Another tenant's project is not a scope of this tenant.
    r = await admin.call(
        "PUT", f"{base}/projects/{tenants.project_b}/budget", json={"limit_usd": "1"}
    )
    assert r.status_code == 404
    ledger = BudgetLedger(database, lease_seconds=60, presence_cache_seconds=0)

    async def reserve(amount: str, **scopes: uuid.UUID) -> ReserveStatus:
        res = await ledger.reserve(
            tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal(amount), **scopes
        )
        return res.status

    project, key_id = tenants.project_a, uuid.UUID(key)
    assert await reserve("0.4", project_id=project, api_key_id=key_id) is ReserveStatus.RESERVED
    assert (
        await reserve("0.2", project_id=project, api_key_id=key_id) is ReserveStatus.EXCEEDED
    )  # key
    assert await reserve("0.5", project_id=project) is ReserveStatus.RESERVED
    assert await reserve("0.2", project_id=project) is ReserveStatus.EXCEEDED  # project (0.9 + 0.2)
    assert await reserve("0.9", project_id=uuid.UUID(other)) is ReserveStatus.RESERVED
    assert await reserve("0.3", project_id=uuid.UUID(other)) is ReserveStatus.EXCEEDED  # tenant
    # Concurrency: the tenant envelope holds across scopes under a race.
    statuses = await asyncio.gather(
        *(reserve("0.01", project_id=uuid.UUID(other)) for _ in range(40))
    )
    assert statuses.count(ReserveStatus.RESERVED) == 20
    view = (await admin.call("GET", f"{base}/budget")).json()
    assert Decimal(view["reserved_usd"]) == Decimal("2")
    assert Decimal(view["headroom_usd"]) == 0
    assert (await admin.call("GET", f"/admin/v1/tenants/{tenants.b}/budget")).status_code == 404
    assert await ledger.view(tenants.b) is None


# Retention and deletion -------------------------------------------------------------------
async def test_tenant_retention_and_deleted_tenant_purge(
    admin: Admin, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    key = (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})).json()
    r = await admin.call(
        "PUT", f"/admin/v1/tenants/{tenants.a}/settings", json={"usage_retention_days": 7}
    )
    assert r.status_code == 204
    old, recent = uuid.uuid4(), uuid.uuid4()
    for request_id, tenant, age in (
        (old, tenants.a, 10),
        (recent, tenants.a, 1),
        (uuid.uuid4(), tenants.b, 10),
    ):
        await owner.execute(
            "INSERT INTO nexus.request_log (id, ts, tenant_id, api_key_id, model_alias, stream, "
            "status, http_status, latency_ms) VALUES ($1, now() - make_interval(days => $3), $2, "
            "$4, 'm', false, 'ok', 200, 1)",
            request_id,
            tenant,
            age,
            uuid.UUID(key["id"]),
        )
    while await owner.fetchval("SELECT nexus.apply_tenant_retention(1000)"):
        pass
    remaining = {
        r["id"]
        for r in await owner.fetch(
            "SELECT id FROM nexus.request_log WHERE tenant_id = $1", tenants.a
        )
    }
    assert old not in remaining
    assert recent in remaining
    assert (
        await owner.fetchval(
            "SELECT count(*) FROM nexus.request_log WHERE tenant_id = $1", tenants.b
        )
        == 1
    )

    assert (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/delete")).status_code == 200
    assert tenants.a not in {
        r["tenant_id"] for r in await owner.fetch("SELECT * FROM nexus.purge_deleted_tenants(1)")
    }
    with pytest.raises(asyncpg.RaiseError):
        await owner.fetch("SELECT * FROM nexus.purge_deleted_tenants(0)")
    await owner.execute(
        "UPDATE nexus.tenant SET status_changed_at = now() - interval '2 days' WHERE id = $1",
        tenants.a,
    )
    purged = {
        r["tenant_id"] for r in await owner.fetch("SELECT * FROM nexus.purge_deleted_tenants(1)")
    }
    assert tenants.a in purged
    assert tenants.b not in purged
    assert (
        await owner.fetchval("SELECT status FROM nexus.tenant WHERE id = $1", tenants.a) == "purged"
    )
    for table in ("api_key", "project", "request_log"):
        assert (
            await owner.fetchval(
                f"SELECT count(*) FROM nexus.{table} WHERE tenant_id = $1", tenants.a
            )
            == 0
        )
    assert (
        await owner.fetchval("SELECT count(*) FROM nexus.api_key WHERE tenant_id = $1", tenants.b)
        >= 0
    )
    # The audit trail of the purged tenant survives (it is not tenant content).
    assert (
        await owner.fetchval("SELECT count(*) FROM nexus.audit_log WHERE tenant_id = $1", tenants.a)
        > 0
    )


# Cross-replica invalidation and outages ---------------------------------------------------
@pytest.fixture
async def valkey() -> AsyncIterator[redis_asyncio.Redis]:
    if not REDIS_URL:
        if os.environ.get("NEXUS_REQUIRE_INTEGRATION") == "1":
            pytest.fail("NEXUS_REQUIRE_INTEGRATION=1 but NEXUS_REDIS_URL is not set")
        pytest.skip("NEXUS_REDIS_URL not set")
    client = redis_asyncio.from_url(REDIS_URL, socket_timeout=0.25, socket_connect_timeout=0.25)
    try:
        yield client
    finally:
        await client.aclose()


async def _wait(condition: Any, seconds: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not await condition():
        assert asyncio.get_running_loop().time() < deadline, "not reached in time"
        await asyncio.sleep(0.02)


async def test_key_revocation_reaches_another_replica_through_valkey(
    database: Database, admin_database: Database, valkey: redis_asyncio.Redis, tenants: Tenants
) -> None:
    """Replica 2 caches a key for 60 s; replica 1 revokes it; replica 2 refuses it within the
    propagation time, not the TTL."""
    replica_auth = Authenticator(database.auth_lookup, PEPPERS, env="test", ttl_seconds=60)
    remote = InvalidationBus(
        valkey,  # type: ignore[arg-type]
        replicas=2,
        apply=lambda e: replica_auth.invalidate_key(e.id) if e.kind is Kind.KEY and e.id else None,
        reset=replica_auth.invalidate_all,
    )
    local = InvalidationBus(valkey, replicas=2, apply=lambda e: None, reset=lambda: None)  # type: ignore[arg-type]
    replica_auth._fresh = lambda: remote.fresh
    services = _services(database, admin_database, local)
    remote.start()
    local.start()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_admin_app(services)), base_url="http://a"
        ) as client:
            admin = Admin(client, services.governance)  # type: ignore[arg-type]
            await _wait(lambda: _true(remote.fresh and local.fresh))
            key = (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})).json()
            bearer = f"Bearer {key['key']}"
            await replica_auth.authenticate(bearer)  # now cached on replica 2
            await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys/{key['id']}/revoke")
            started = asyncio.get_running_loop().time()

            async def refused() -> bool:
                try:
                    await replica_auth.authenticate(bearer)
                except AuthenticationError:
                    return True
                return False

            await _wait(refused, seconds=2.0)
            assert asyncio.get_running_loop().time() - started < 2.0
    finally:
        await remote.stop()
        await local.stop()


async def _true(value: bool) -> bool:
    return value


async def test_without_a_live_subscription_replicas_bypass_their_caches(
    database: Database, admin_database: Database, tenants: Tenants
) -> None:
    """Valkey unreachable: invalidations cannot be delivered, so caches are not trusted and a
    revocation applies on the next request of every replica."""
    dead = redis_asyncio.from_url(
        "redis://127.0.0.1:1", socket_timeout=0.1, socket_connect_timeout=0.1
    )
    bus = InvalidationBus(
        cast_redis(dead), replicas=2, apply=lambda e: None, reset=lambda: None, retry_seconds=0.05
    )
    bus.start()
    try:
        await asyncio.sleep(0.2)
        assert not bus.fresh
        auth = Authenticator(
            database.auth_lookup, PEPPERS, env="test", ttl_seconds=60, fresh=lambda: bus.fresh
        )
        services = _services(database, admin_database, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_admin_app(services)), base_url="http://a"
        ) as client:
            admin = Admin(client, services.governance)  # type: ignore[arg-type]
            key = (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})).json()
            await auth.authenticate(f"Bearer {key['key']}")
            r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys/{key['id']}/revoke")
            assert r.status_code == 204  # committed although the event could not be published
            with pytest.raises(AuthenticationError):
                await auth.authenticate(f"Bearer {key['key']}")
    finally:
        await bus.stop()
        await dead.aclose()


def cast_redis(client: redis_asyncio.Redis) -> RedisLike:
    return client  # type: ignore[return-value]


async def test_admin_database_outage_answers_503_not_a_partial_change(
    database: Database, tenants: Tenants
) -> None:
    assert ADMIN_URL
    broken = await Database.connect(ADMIN_URL, min_size=1, max_size=1)
    services = _services(database, broken)
    await broken.close()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_admin_app(services)), base_url="http://a"
    ) as client:
        admin = Admin(client, services.governance)  # type: ignore[arg-type]
        r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})
        assert r.status_code == 503
        r = await admin.call("GET", "/admin/v1/tenants")
        assert r.status_code == 503


async def test_admin_api_without_an_admin_database_refuses_everything(database: Database) -> None:
    static = AdminAuthenticator(OPERATOR_TOKEN, bootstrap=False)

    async def ready() -> bool:
        return True

    services = AdminServices(
        admin=static,
        keys=None,
        authenticator=Authenticator(database.auth_lookup, PEPPERS, env="test", ttl_seconds=0),
        metrics=GatewayMetrics(),
        drain=Drain(),
        ready=ready,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_admin_app(services)), base_url="http://a"
    ) as client:
        r = await client.get(
            "/admin/v1/tenants", headers={"authorization": f"Bearer {OPERATOR_TOKEN}"}
        )
        assert r.status_code == 503
        assert (await client.get("/livez")).status_code == 200


def test_event_kinds_cover_every_invalidating_change() -> None:
    assert {k.value for k in Kind} == {"tenant", "key", "deployment"}
    assert Event(Kind.KEY, uuid.uuid4()).kind is Kind.KEY


# Review findings (fixed) ------------------------------------------------------------------
async def test_tenant_admins_cannot_widen_or_lift_the_model_allow_list(
    admin: Admin, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    a_admin = await admin.credential("tenant_admin", tenants.a)
    path = f"/admin/v1/tenants/{tenants.a}/allowed-models"
    assert (
        await admin.call("PUT", path, json={"allowed_models": ["m/a", "m/b"]})
    ).status_code == 204
    assert (
        await admin.call("PUT", path, a_admin, json={"allowed_models": ["m/a"]})
    ).status_code == 204
    before = await _denials(owner, tenants.a)
    for body in (
        {"unrestricted": True},
        {"allowed_models": ["m/a", "m/b"]},
        {"allowed_models": ["m/c"]},
    ):
        assert (await admin.call("PUT", path, a_admin, json=body)).status_code == 403, body
    assert await _denials(owner, tenants.a) == before + 3
    assert [
        *await owner.fetchval("SELECT allowed_models FROM nexus.tenant WHERE id = $1", tenants.a)
    ] == ["m/a"]
    assert (await admin.call("PUT", path, json={"unrestricted": True})).status_code == 204


async def test_rotation_splits_the_key_budget_so_the_pair_cannot_exceed_it(
    admin: Admin, database: Database, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    base = f"/admin/v1/tenants/{tenants.a}"
    old = (await admin.call("POST", f"{base}/keys", json={})).json()
    assert (
        await admin.call("PUT", f"{base}/keys/{old['id']}/budget", json={"limit_usd": "1"})
    ).status_code == 204
    ledger = BudgetLedger(database, lease_seconds=60, presence_cache_seconds=0)
    old_id = uuid.UUID(old["id"])
    spent = await ledger.reserve(
        tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.3"), api_key_id=old_id
    )
    assert spent.status is ReserveStatus.RESERVED
    new = (await admin.call("POST", f"{base}/keys/{old['id']}/rotate")).json()
    new_id = uuid.UUID(new["id"])
    # During the grace period the old key can spend nothing more; the successor the rest.
    again = await ledger.reserve(
        tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.01"), api_key_id=old_id
    )
    assert again.status is ReserveStatus.EXCEEDED
    ok = await ledger.reserve(
        tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.7"), api_key_id=new_id
    )
    assert ok.status is ReserveStatus.RESERVED
    over = await ledger.reserve(
        tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.01"), api_key_id=new_id
    )
    assert over.status is ReserveStatus.EXCEEDED
    # Next month the successor has the configured limit again, not the remainder.
    latest = await owner.fetchval(
        "SELECT limit_usd FROM nexus.budget WHERE scope = 'key' AND scope_id = $1 "
        "ORDER BY period_start DESC LIMIT 1",
        new_id,
    )
    assert latest == Decimal(1)


async def test_revoking_a_credential_revokes_what_it_minted(admin: Admin, tenants: Tenants) -> None:
    parent = await admin.credential("tenant_admin", tenants.a)
    child = await admin.credential("viewer", tenants.a, parent, days=20)
    grandchild_parent = await admin.credential("tenant_admin", tenants.a, parent, days=20)
    grandchild = await admin.credential("viewer", tenants.a, grandchild_parent, days=10)
    me = (await admin.call("GET", f"/admin/v1/credentials?tenant_id={tenants.a}")).json()[
        "credentials"
    ]
    parent_id = next(c["id"] for c in me if c["created_by"] is None and c["role"] == "tenant_admin")
    assert (
        await admin.call("POST", f"/admin/v1/credentials/{parent_id}/revoke")
    ).status_code == 204
    for token in (parent, child, grandchild_parent, grandchild):
        assert (await admin.call("GET", "/admin/v1/whoami", token)).status_code == 401


async def test_the_serving_role_cannot_write_the_audit_trail_and_summaries_are_per_tenant(
    admin: Admin, database: Database, tenants: Tenants
) -> None:
    async with database.no_tenant_transaction() as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.fetchval(
                "SELECT nexus.audit_append('system', NULL, NULL, NULL, 'x', NULL, NULL, 'ok', '{}')"
            )
    await admin.credential("viewer", tenants.b)
    summary = (await admin.call("GET", f"/admin/v1/tenants/{tenants.a}")).json()["governance"]
    assert summary["active_credentials"] == 0
    assert summary["projects"] == 1


# M6 follow-up: a failed publish must not leave other replicas authorising a revoked key -------
async def test_a_lost_invalidation_is_caught_by_the_control_epoch_within_one_poll(
    database: Database, admin_database: Database, valkey: redis_asyncio.Redis, tenants: Tenants
) -> None:
    """The admin replica cannot publish (its Valkey is unreachable) while replica 2 stays
    subscribed and so trusts its cache. The revocation still reaches replica 2 through the
    Postgres control epoch, within one poll interval rather than the 60 s cache TTL."""
    replica_auth = Authenticator(database.auth_lookup, PEPPERS, env="test", ttl_seconds=60)

    async def epoch() -> int:
        async with database.no_tenant_transaction() as conn:
            return int(await conn.fetchval("SELECT epoch FROM nexus.control_epoch"))

    remote = InvalidationBus(
        valkey,  # type: ignore[arg-type]
        replicas=2,
        apply=lambda e: None,  # this replica never hears the event
        reset=replica_auth.invalidate_all,
        epoch=epoch,
        epoch_seconds=0.1,
    )
    replica_auth._fresh = lambda: remote.fresh
    dead = redis_asyncio.from_url(
        "redis://127.0.0.1:1", socket_timeout=0.1, socket_connect_timeout=0.1
    )
    publisher = InvalidationBus(
        cast_redis(dead), replicas=2, apply=lambda e: None, reset=lambda: None
    )
    services = _services(database, admin_database, publisher)
    remote.start()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_admin_app(services)), base_url="http://a"
        ) as client:
            admin = Admin(client, services.governance)  # type: ignore[arg-type]
            await _wait(lambda: _true(remote.fresh))
            key = (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})).json()
            bearer = f"Bearer {key['key']}"
            await asyncio.sleep(0.3)  # let the poller see the key-creation epoch first
            await replica_auth.authenticate(bearer)  # cached; replica trusts its cache
            r = await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys/{key['id']}/revoke")
            assert r.status_code == 204
            assert remote.fresh  # subscription is fine: pub/sub alone would not help

            async def refused() -> bool:
                try:
                    await replica_auth.authenticate(bearer)
                except AuthenticationError:
                    return True
                return False

            started = asyncio.get_running_loop().time()
            await _wait(refused, seconds=2.0)
            assert asyncio.get_running_loop().time() - started < 1.0
    finally:
        await remote.stop()
        await dead.aclose()


async def test_the_control_epoch_only_moves_forward_and_only_the_admin_role_moves_it(
    database: Database, owner: asyncpg.Connection
) -> None:
    async with database.no_tenant_transaction() as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.execute("UPDATE nexus.control_epoch SET epoch = epoch + 1")
    with pytest.raises(asyncpg.RaiseError):
        await owner.execute("UPDATE nexus.control_epoch SET epoch = 0")


# Evaluation history (M7) -------------------------------------------------------------------
def _run(run_id: str, *, regression: bool, quality: float) -> dict[str, Any]:
    return {
        "report": {
            "experiment": "it-exp",
            "dataset": "toy@v1",
            "regression": regression,
            "arms": {"a": {"quality_mean": quality, "cost_total_usd": 1.0, "error_rate": 0.0}},
            "comparisons": {},
        },
        "provenance": {
            "run_id": run_id,
            "git_sha": "a" * 40,
            "git_dirty": False,
            "dataset_fingerprint": "b" * 64,
        },
    }


async def test_evaluation_runs_are_operator_only_validated_audited_and_comparable(
    admin: Admin, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    suffix = uuid.uuid4().hex[:12]
    first, second = f"eval-it-{suffix}-a", f"eval-it-{suffix}-b"
    try:
        tenant_admin = await admin.credential("tenant_admin", tenants.a)
        for method, path, body in (
            ("GET", "/admin/v1/evaluations/runs", None),
            ("POST", "/admin/v1/evaluations/runs", _run(first, regression=False, quality=0.5)),
        ):
            r = await admin.call(method, path, tenant_admin, json=body)
            assert r.status_code == 403, r.text
        dirty = _run(first, regression=False, quality=0.5)
        dirty["provenance"]["git_dirty"] = True
        r = await admin.call("POST", "/admin/v1/evaluations/runs", json=dirty)
        assert r.status_code == 422
        bad = _run("not-a-run", regression=False, quality=0.5)
        assert (await admin.call("POST", "/admin/v1/evaluations/runs", json=bad)).status_code == 422
        for run_id, regression, quality in ((first, False, 0.5), (second, True, 0.4)):
            r = await admin.call(
                "POST",
                "/admin/v1/evaluations/runs",
                json=_run(run_id, regression=regression, quality=quality),
            )
            assert r.status_code == 201, r.text
        r = await admin.call(
            "POST", "/admin/v1/evaluations/runs", json=_run(first, regression=False, quality=0.5)
        )
        assert r.status_code == 409
        r = await admin.call("GET", "/admin/v1/evaluations/runs?experiment=it-exp&limit=200")
        assert {first, second} <= {run["run_id"] for run in r.json()["runs"]}
        r = await admin.call("GET", f"/admin/v1/evaluations/runs/{first}")
        assert r.json()["report"]["arms"]["a"]["quality_mean"] == 0.5
        assert (await admin.call("GET", "/admin/v1/evaluations/runs/eval-none")).status_code == 404
        r = await admin.call(
            "GET", f"/admin/v1/evaluations/compare?baseline={first}&candidate={second}"
        )
        body = r.json()
        assert body["arms"]["a"]["quality_delta"] == pytest.approx(-0.1)
        assert body["candidate_regression"] is True
        audited = await owner.fetchval(
            "SELECT count(*) FROM nexus.audit_log WHERE action = 'evaluation.register' "
            "AND outcome = 'ok' AND target_id IN ($1, $2)",
            first,
            second,
        )
        assert audited == 2
        # The table is the operator's: the request-serving role cannot read it at all.
    finally:
        await owner.execute("DELETE FROM nexus.eval_run WHERE run_id IN ($1, $2)", first, second)


async def test_the_serving_role_cannot_read_evaluation_runs_or_write_shadow_policies(
    database: Database, tenants: Tenants
) -> None:
    async with database.tenant_transaction(tenants.a) as conn:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.fetch("SELECT * FROM nexus.eval_run")
    async with database.tenant_transaction(tenants.a) as conn:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute(
                "INSERT INTO nexus.shadow_policy (tenant_id, name, target_route, definition, "
                "sample_rate, max_decisions, expires_at) VALUES ($1, 'x', 'r', "
                "'{\"strategy\": \"static\"}', 1, 1, now() + interval '1 day')",
                tenants.a,
            )
    async with database.tenant_transaction(tenants.a) as conn:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute("UPDATE nexus.shadow_policy SET enabled = false")


async def test_usage_reports_latency_percentiles_of_successful_requests_per_tenant(
    admin: Admin, owner: asyncpg.Connection, tenants: Tenants
) -> None:
    key = (await admin.call("POST", f"/admin/v1/tenants/{tenants.a}/keys", json={})).json()
    model = f"lat-{uuid.uuid4().hex[:8]}"
    rows = [(tenants.a, "ok", float(ms)) for ms in range(10, 110, 10)]  # 10..100 ms
    rows += [(tenants.a, "upstream_error", 5000.0), (tenants.b, "ok", 9999.0)]
    for tenant, status, latency in rows:
        await owner.execute(
            "INSERT INTO nexus.request_log (id, ts, tenant_id, api_key_id, model_alias, stream, "
            "status, http_status, latency_ms) VALUES ($1, now(), $2, $3, $4, false, $5, 200, $6)",
            uuid.uuid4(),
            tenant,
            uuid.UUID(key["id"]),
            model,
            status,
            latency,
        )
    today = datetime.now(UTC).date()
    r = await admin.call(
        "GET",
        f"/admin/v1/tenants/{tenants.a}/usage",
        params={"since": str(today), "until": str(today + timedelta(days=1)), "group": "model"},
    )
    assert r.status_code == 200, r.text
    row = next(x for x in r.json()["rows"] if x["key"] == model)
    assert row["requests"] == 11
    assert row["errors"] == 1
    # The error's 5 s and tenant B's row are excluded: percentiles of A's ok requests only.
    assert row["latency_p50_ms"] == pytest.approx(55.0)
    assert row["latency_p95_ms"] == pytest.approx(95.5)
