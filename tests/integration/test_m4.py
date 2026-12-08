"""M4 on real local infrastructure: the Postgres budget ledger (through PgBouncer, under forced
RLS) and the Valkey rate limiter (AC-2, AC-3, AC-4, RL-6).

"Replicas" are separate ledger/limiter instances with their own connection pools or clients,
which is exactly what separate gateway processes share: the database and Valkey.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
import redis.asyncio as redis_asyncio

from nexus.metering.budget import (
    BudgetLedger,
    BudgetMode,
    BudgetUnavailableError,
    ReserveStatus,
    period_of,
)
from nexus.metering.limits import LimitKind, Limits, RateLimiter, Scope
from nexus.store.db import Database
from tests.integration.conftest import APP_URL, Tenants

pytestmark = pytest.mark.anyio

REDIS_URL = os.environ.get("NEXUS_REDIS_URL")
DEPLOYMENT = uuid.uuid4()


@pytest.fixture
async def valkey() -> AsyncIterator[redis_asyncio.Redis]:
    if not REDIS_URL:
        if os.environ.get("NEXUS_REQUIRE_INTEGRATION") == "1":
            pytest.fail("NEXUS_REQUIRE_INTEGRATION=1 but NEXUS_REDIS_URL is not set")
        pytest.skip("NEXUS_REDIS_URL not set")
    client = redis_asyncio.from_url(REDIS_URL)
    try:
        yield client
    finally:
        await client.aclose()


async def _replica() -> Database:
    assert APP_URL
    return await Database.connect(APP_URL, min_size=1, max_size=8)


async def _ledger(database: Database, lease: float = 60.0) -> BudgetLedger:
    return BudgetLedger(database, lease_seconds=lease)


def _admin(admin_database: Database, **kwargs: Any) -> BudgetLedger:
    """Budgets are set through the control-plane role; serving cannot write them (ADR-023)."""
    return BudgetLedger(admin_database, lease_seconds=60, **kwargs)


async def test_concurrent_reservations_across_replicas_never_exceed_a_hard_budget(
    admin_database: Database, database: Database, tenants: Tenants
) -> None:
    """Budget race: 2 replicas x 60 concurrent attempts compete for a budget that fits 17."""
    other = await _replica()
    try:
        first, second = await _ledger(database), await _ledger(other)
        await _admin(admin_database).set_budget(
            tenants.a, limit_usd=Decimal("1.7"), mode=BudgetMode.HARD, ratio=Decimal("0.8")
        )
        amount = Decimal("0.1")

        async def attempt(ledger: BudgetLedger) -> ReserveStatus:
            reservation = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, amount)
            return reservation.status

        statuses = await asyncio.gather(*(attempt(first if i % 2 else second) for i in range(120)))
        assert statuses.count(ReserveStatus.RESERVED) == 17
        assert statuses.count(ReserveStatus.EXCEEDED) == 103
        view = await first.view(tenants.a)
        assert view is not None
        assert view.reserved == Decimal("1.7")
        assert view.spent + view.reserved <= view.limit_usd
    finally:
        await other.close()


async def test_settlement_is_idempotent_and_moves_reserved_to_actual(
    admin_database: Database, database: Database, tenants: Tenants
) -> None:
    ledger = await _ledger(database)
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal(1), mode=BudgetMode.HARD, ratio=Decimal(1)
    )
    reservation = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.5"))
    assert reservation.status is ReserveStatus.RESERVED
    assert await ledger.settle(reservation, Decimal("0.2"))
    assert not await ledger.settle(reservation, Decimal("0.2"))  # duplicate: no effect
    other = await _replica()
    try:  # a duplicate from another replica is a no-op too
        assert not await (await _ledger(other)).settle(reservation, Decimal("0.4"))
    finally:
        await other.close()
    view = await ledger.view(tenants.a)
    assert view is not None
    assert (view.reserved, view.spent) == (Decimal(0), Decimal("0.2"))


async def test_concurrent_settle_and_sweep_settle_exactly_once(
    admin_database: Database, database: Database, tenants: Tenants
) -> None:
    ledger = await _ledger(database, lease=0.0)  # expires at once: the sweeper may race
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal(10), mode=BudgetMode.HARD, ratio=Decimal(1)
    )
    reservations = [
        await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.5"))
        for _ in range(20)
    ]
    await asyncio.sleep(0.01)
    settled = await asyncio.gather(
        ledger.sweep(), *(ledger.settle(r, Decimal("0.1")) for r in reservations)
    )
    swept, by_request = settled[0], settled[1:]
    assert swept + sum(by_request) == 20
    view = await ledger.view(tenants.a)
    assert view is not None
    assert view.reserved == 0
    # Each reservation counted once: by the request at 0.1 or by the sweeper at 0.5.
    assert view.spent == Decimal("0.1") * sum(by_request) + Decimal("0.5") * swept


async def test_sweeper_settles_crashed_requests_from_durable_usage_or_conservatively(
    admin_database: Database, owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    """A gateway crash leaves reservations open; after the lease the sweeper settles each at the
    durably logged cost when the usage record exists, else at the full reserved amount."""
    ledger = await _ledger(database, lease=0.0)
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal(10), mode=BudgetMode.HARD, ratio=Decimal(1)
    )
    logged = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.5"))
    lost = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.3"))
    await owner.execute(
        "INSERT INTO nexus.request_log (id, ts, tenant_id, api_key_id, model_alias, "
        "deployment_id, stream, status, http_status, in_tokens, out_tokens, usage_estimated, "
        "cost_usd, latency_ms) VALUES ($1, now(), $2, $3, 'm', $4, false, 'ok', 200, 1, 1, "
        "false, 0.05, 1)",
        logged.request_id,
        tenants.a,
        uuid.uuid4(),
        DEPLOYMENT,
    )
    await asyncio.sleep(0.01)
    assert await ledger.sweep() == 2
    assert await ledger.sweep() == 0
    rows = {
        r["request_id"]: (r["settled_amount"], r["settled_by"])
        for r in await owner.fetch(
            "SELECT request_id, settled_amount, settled_by FROM nexus.budget_reservation "
            "WHERE tenant_id = $1",
            tenants.a,
        )
    }
    assert rows[logged.request_id] == (Decimal("0.05"), "sweeper")
    assert rows[lost.request_id] == (Decimal("0.3"), "sweeper")
    view = await ledger.view(tenants.a)
    assert view is not None
    assert (view.reserved, view.spent) == (Decimal(0), Decimal("0.35"))


async def test_budgets_and_reservations_are_tenant_isolated(
    admin_database: Database, owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    ledger = await _ledger(database)
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal(1), mode=BudgetMode.HARD, ratio=Decimal(1)
    )
    await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.5"))
    assert await ledger.view(tenants.b) is None
    async with database.tenant_transaction(tenants.b) as connection:
        assert await connection.fetchval("SELECT count(*) FROM nexus.budget") == 0
        assert await connection.fetchval("SELECT count(*) FROM nexus.budget_reservation") == 0
        # Tenant B cannot spend from, or reset, tenant A's budget.
        result = await connection.execute(
            "UPDATE nexus.budget SET spent = 0, reserved = 0 WHERE tenant_id = $1", tenants.a
        )
        assert result == "UPDATE 0"
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connection.execute(
                "INSERT INTO nexus.budget (tenant_id, period_start, limit_usd, mode) "
                "VALUES ($1, $2, 100, 'hard')",
                tenants.a,
                period_of(datetime.now(UTC)),
            )
    async with database.tenant_transaction(tenants.a) as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # reservations are never deleted
            await connection.execute("DELETE FROM nexus.budget_reservation")
    # Tenant B without a budget is unlimited and unaffected by A's exhaustion.
    unlimited = await ledger.reserve(tenants.b, uuid.uuid4(), 1, DEPLOYMENT, Decimal(5))
    assert unlimited.status is ReserveStatus.UNLIMITED
    # The sweeper's cross-tenant discovery returns tenant ids only, through a definer function.
    async with database.no_tenant_transaction() as connection:
        assert await connection.fetchval("SELECT count(*) FROM nexus.budget_reservation") == 0


async def test_soft_budget_allows_and_alerts_and_a_new_period_rolls_over(
    admin_database: Database, database: Database, tenants: Tenants
) -> None:
    now = [datetime(2026, 12, 31, 23, 59, tzinfo=UTC)]
    ledger = BudgetLedger(database, lease_seconds=60, clock=lambda: now[0])
    await _admin(admin_database, clock=lambda: now[0]).set_budget(
        tenants.a, limit_usd=Decimal(1), mode=BudgetMode.SOFT, ratio=Decimal("0.5")
    )
    quiet = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.4"))
    loud = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal(2))
    assert (quiet.status, quiet.soft_alert) == (ReserveStatus.RESERVED, False)
    assert (loud.status, loud.soft_alert) == (ReserveStatus.RESERVED, True)  # allowed, alerted
    now[0] += timedelta(minutes=2)  # January: a fresh period with the same limit and mode
    fresh = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.1"))
    assert fresh.status is ReserveStatus.RESERVED
    view = await ledger.view(tenants.a)
    assert view is not None
    assert (view.period_start.month, view.reserved, view.mode) == (1, Decimal("0.1"), "soft")


async def test_unreachable_ledger_fails_closed_except_for_recently_unbudgeted_tenants(
    admin_database: Database, database: Database, tenants: Tenants
) -> None:
    replica = await _replica()
    ledger = await _ledger(replica)
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal(1), mode=BudgetMode.HARD, ratio=Decimal(1)
    )
    first = await ledger.reserve(tenants.b, uuid.uuid4(), 1, DEPLOYMENT, Decimal(1))
    assert first.status is ReserveStatus.UNLIMITED
    await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.1"))
    await replica.close()  # the database becomes unreachable for this replica
    with pytest.raises(BudgetUnavailableError):  # a tenant with a hard budget: fail closed
        await ledger.reserve(tenants.a, uuid.uuid4(), 2, DEPLOYMENT, Decimal("0.1"))
    served = await ledger.reserve(tenants.b, uuid.uuid4(), 2, DEPLOYMENT, Decimal("0.1"))
    assert served.status is ReserveStatus.UNLIMITED  # cached (<= 60 s): B has no budget


# --- Valkey rate limiter -----------------------------------------------------------------


async def test_rate_limits_are_shared_across_replicas(valkey: redis_asyncio.Redis) -> None:
    other = redis_asyncio.from_url(REDIS_URL or "")
    try:
        replicas = [
            RateLimiter(valkey, replicas=2, lease_seconds=30),
            RateLimiter(other, replicas=2, lease_seconds=30),
        ]
        scope = [Scope("tenant", str(uuid.uuid4()), Limits(requests_per_minute=10))]
        admissions = await asyncio.gather(
            *(replicas[i % 2].admit(scope, tokens=1) for i in range(30))
        )
        assert sum(a.allowed for a in admissions) == 10  # global, not 10 per replica
        refused = [a for a in admissions if not a.allowed]
        assert {a.kind for a in refused} == {LimitKind.REQUESTS}
        assert all(0 < a.retry_after <= 60 for a in refused)
        assert not any(a.degraded for a in admissions)
    finally:
        await other.aclose()


async def test_distributed_concurrency_slots_and_release(valkey: redis_asyncio.Redis) -> None:
    other = redis_asyncio.from_url(REDIS_URL or "")
    try:
        first = RateLimiter(valkey, replicas=2, lease_seconds=30)
        second = RateLimiter(other, replicas=2, lease_seconds=30)
        tenant, key = str(uuid.uuid4()), str(uuid.uuid4())
        scopes = [
            Scope("tenant", tenant, Limits(max_concurrency=3)),
            Scope("key", f"{tenant}:{key}", Limits(max_concurrency=2)),
        ]
        a = await first.admit(scopes, tokens=1)
        b = await second.admit(scopes, tokens=1)
        c = await first.admit(scopes, tokens=1)
        assert (a.allowed, b.allowed, c.allowed) == (True, True, False)
        assert (c.scope, c.kind) == ("key", LimitKind.CONCURRENCY)  # the tighter scope
        # All-or-nothing: the refused request took no tenant slot either.
        other_key = [Scope("tenant", tenant, Limits(max_concurrency=3))]
        assert (await second.admit(other_key, tokens=1)).allowed
        assert not (await second.admit(other_key, tokens=1)).allowed
        await second.release(b.slot)
        assert (await first.admit(scopes, tokens=1)).allowed
    finally:
        await other.aclose()


async def test_concurrency_leases_expire_after_a_crash(valkey: redis_asyncio.Redis) -> None:
    crashed = RateLimiter(valkey, replicas=1, lease_seconds=0.2)
    scope = [Scope("tenant", str(uuid.uuid4()), Limits(max_concurrency=1))]
    assert (await crashed.admit(scope, tokens=1)).allowed  # never released
    assert not (await crashed.admit(scope, tokens=1)).allowed
    await asyncio.sleep(0.3)
    assert (await crashed.admit(scope, tokens=1)).allowed


async def test_tenants_do_not_share_counters(valkey: redis_asyncio.Redis) -> None:
    limiter = RateLimiter(valkey, replicas=1, lease_seconds=30)
    a = [Scope("tenant", str(uuid.uuid4()), Limits(requests_per_minute=1))]
    b = [Scope("tenant", str(uuid.uuid4()), Limits(requests_per_minute=1))]
    assert (await limiter.admit(a, tokens=1)).allowed
    assert not (await limiter.admit(a, tokens=1)).allowed
    assert (await limiter.admit(b, tokens=1)).allowed


async def test_redis_outage_degrades_to_local_limits_and_recovers(
    valkey: redis_asyncio.Redis,
) -> None:
    dead = redis_asyncio.from_url(
        "redis://127.0.0.1:1/0", socket_timeout=0.2, socket_connect_timeout=0.2
    )
    flips: list[bool] = []
    try:
        limiter = RateLimiter(
            dead, replicas=4, lease_seconds=30, redis_retry_seconds=60, on_degraded=flips.append
        )
        scope = [Scope("tenant", str(uuid.uuid4()), Limits(requests_per_minute=8))]
        admissions = [await limiter.admit(scope, tokens=1) for _ in range(4)]
        assert [a.allowed for a in admissions] == [True, True, False, False]  # 8 / 4 replicas
        assert all(a.degraded for a in admissions)
        assert flips == [True]
        limiter._redis = valkey
        limiter._redis_down_until = 0.01
        recovered = await limiter.admit(scope, tokens=1)
        assert recovered.allowed
        assert not recovered.degraded
        assert flips == [True, False]
    finally:
        await dead.aclose()


async def test_redis_state_loss_does_not_break_limits(valkey: redis_asyncio.Redis) -> None:
    """A Valkey restart without persistence loses counters and scripts: the limiter reloads
    its script and starts counting again (rate limits are capacity, not money)."""
    limiter = RateLimiter(valkey, replicas=1, lease_seconds=30)
    scope = [Scope("tenant", str(uuid.uuid4()), Limits(requests_per_minute=2))]
    assert (await limiter.admit(scope, tokens=1)).allowed
    await valkey.script_flush()
    for key in await valkey.keys(f"nexus:rl:{{{scope[0].ident}}}:*"):  # tenant scope: tag == id
        await valkey.delete(key)
    assert (await limiter.admit(scope, tokens=1)).allowed
    assert (await limiter.admit(scope, tokens=1)).allowed
    assert not (await limiter.admit(scope, tokens=1)).allowed


async def test_sweeper_prices_only_the_final_attempt_from_the_usage_record(
    admin_database: Database, owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    """Review M3: an earlier unsettled attempt on the same deployment keeps its reserved
    amount instead of being charged the successful attempt's cost."""
    ledger = await _ledger(database, lease=0.0)
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal(10), mode=BudgetMode.HARD, ratio=Decimal(1)
    )
    request = uuid.uuid4()
    first = await ledger.reserve(tenants.a, request, 1, DEPLOYMENT, Decimal("0.4"))
    final = await ledger.reserve(tenants.a, request, 2, DEPLOYMENT, Decimal("0.4"))
    await owner.execute(
        "INSERT INTO nexus.request_log (id, ts, tenant_id, api_key_id, model_alias, "
        "deployment_id, stream, status, http_status, in_tokens, out_tokens, usage_estimated, "
        "cost_usd, latency_ms) VALUES ($1, now(), $2, $3, 'm', $4, false, 'ok', 200, 1, 1, "
        "false, 0.05, 1)",
        request,
        tenants.a,
        uuid.uuid4(),
        DEPLOYMENT,
    )
    await asyncio.sleep(0.01)
    assert await ledger.sweep() == 2
    amounts = dict(
        await owner.fetch(
            "SELECT attempt, settled_amount FROM nexus.budget_reservation "
            "WHERE tenant_id = $1 AND request_id = $2",
            tenants.a,
            request,
        )
    )
    assert amounts == {first.attempt: Decimal("0.4"), final.attempt: Decimal("0.05")}


async def test_budget_presence_cache_skips_unbudgeted_tenants_until_invalidated(
    admin_database: Database, database: Database, tenants: Tenants
) -> None:
    """Part A hardening: an unbudgeted tenant costs no Postgres round trip within the presence
    TTL; a budget set through the admin role applies after invalidation (or the TTL)."""
    replica = await _ledger(database)
    first = await replica.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal(1))
    assert first.status is ReserveStatus.UNLIMITED
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal("0.5"), mode=BudgetMode.HARD, ratio=Decimal("0.8")
    )
    cached = await replica.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal(1))
    assert cached.status is ReserveStatus.UNLIMITED  # stale within the TTL, by design
    replica.invalidate(tenants.a)
    enforced = await replica.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal(1))
    assert enforced.status is ReserveStatus.EXCEEDED


async def test_tenant_transaction_refuses_a_non_uuid_tenant(database: Database) -> None:
    """The tenant id is the one value interpolated into SQL; anything but a UUID is refused."""
    with pytest.raises(AttributeError):
        async with database.tenant_transaction("x'; DROP TABLE nexus.tenant; --"):  # type: ignore[arg-type]
            pass


async def test_retention_purges_only_old_settled_reservations(
    admin_database: Database, owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    """Reservation-table retention: settled rows of long-past periods go; open rows, recent
    rows and anything under the minimum retention stay."""
    ledger = await _ledger(database)
    await _admin(admin_database).set_budget(
        tenants.a, limit_usd=Decimal(10), mode=BudgetMode.HARD, ratio=Decimal(1)
    )
    kept_open = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.1"))
    recent = await ledger.reserve(tenants.a, uuid.uuid4(), 1, DEPLOYMENT, Decimal("0.1"))
    await ledger.settle(recent, Decimal("0.05"))
    old_period = date(2025, 1, 1)
    await owner.execute(
        "INSERT INTO nexus.budget (tenant_id, period_start, scope, scope_id, limit_usd, mode) "
        "VALUES ($1, $2, 'tenant', $1, 1, 'hard')",
        tenants.a,
        old_period,
    )
    old_ids = [uuid.uuid4(), uuid.uuid4()]
    for i, request_id in enumerate(old_ids):
        await owner.execute(
            "INSERT INTO nexus.budget_reservation (tenant_id, request_id, attempt, period_start, "
            "deployment_id, amount, state, settled_amount, settled_by, lease_expires_at, "
            "charged_scopes, charged_ids) "
            "VALUES ($1, $2, 1, $3, $4, 0.1, $5, $6, $7, now(), '{tenant}', ARRAY[$1::uuid])",
            tenants.a,
            request_id,
            old_period,
            DEPLOYMENT,
            "settled" if i == 0 else "reserved",
            Decimal("0.1") if i == 0 else None,
            "request" if i == 0 else None,
        )
    with pytest.raises(asyncpg.RaiseError):
        await owner.fetchval("SELECT nexus.purge_settled_reservations(7, 100)")
    removed = await owner.fetchval("SELECT nexus.purge_settled_reservations(90, 100)")
    assert removed == 1
    left = {
        r["request_id"]
        for r in await owner.fetch(
            "SELECT request_id FROM nexus.budget_reservation WHERE tenant_id = $1", tenants.a
        )
    }
    assert left == {kept_open.request_id, recent.request_id, old_ids[1]}


async def test_deployment_capacity_is_shared_across_replicas(valkey: object) -> None:
    """AC-2: a deployment's concurrency limit holds across gateway replicas (one Valkey)."""
    assert REDIS_URL
    clients = [redis_asyncio.from_url(REDIS_URL) for _ in range(2)]
    try:
        limiters = [RateLimiter(c, replicas=2, lease_seconds=60) for c in clients]
        scope = [Scope("deployment", str(uuid.uuid4()), Limits(max_concurrency=3))]
        admissions = [await limiters[i % 2].admit(scope, tokens=10) for i in range(5)]
        assert [a.allowed for a in admissions] == [True, True, True, False, False]
        assert admissions[3].kind is LimitKind.CONCURRENCY
        await limiters[1].release(admissions[0].slot)
        assert (await limiters[0].admit(scope, tokens=10)).allowed
    finally:
        for c in clients:
            await c.aclose()


async def test_strict_rate_limit_mode_reaches_the_principal(
    owner: asyncpg.Connection, database: Database, tenants: Tenants
) -> None:
    await owner.execute(
        "UPDATE nexus.tenant SET rate_limit_mode = 'strict' WHERE id = $1", tenants.a
    )
    prefix = f"test{uuid.uuid4().hex[:12]}"
    await owner.execute(
        "INSERT INTO nexus.api_key (id, tenant_id, prefix, hash, pepper_id) "
        "VALUES ($1, $2, $3, $4, 1)",
        uuid.uuid4(),
        tenants.a,
        prefix,
        b"\0" * 32,
    )
    record = await database.auth_lookup(prefix)
    assert record is not None
    assert record.strict_limits
    with pytest.raises(asyncpg.CheckViolationError):
        await owner.execute(
            "UPDATE nexus.tenant SET rate_limit_mode = 'off' WHERE id = $1", tenants.a
        )
