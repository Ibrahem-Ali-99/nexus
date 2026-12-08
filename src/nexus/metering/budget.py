"""Budget ledger: per-attempt reservations, idempotent settlement and the lease sweeper
(AC-3, AC-4, RL-2, RL-6; ADR-017 as revised by ADR-022).

Postgres is the ledger of record and also the point of atomicity. A reservation is one
transaction that (1) raises ``budget.reserved`` only if ``spent + reserved + amount`` stays
within a hard limit — the row lock makes this check atomic across every gateway replica — and
(2) inserts the ``budget_reservation`` row with a lease, before any upstream call. Settlement
moves exactly one reservation from ``reserved`` to ``settled`` (a second settlement matches no
row, so duplicates are no-ops) and moves its amount from ``reserved`` to ``spent`` at the actual
cost. Reservations whose request never settled (crash, lost settlement) are settled by the
sweeper after their lease expires: at the durable usage cost if the request's usage record
exists for that deployment, otherwise conservatively at the reserved amount.

Worst-case cost (:func:`worst_case_cost`) bounds the input with the UTF-8 size of the messages
and the output with the cap that the pipeline injects upstream, so reserved ≥ actual whenever
the provider honours ``max_tokens``.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from nexus.metering.cost import cost_usd
from nexus.policy.model import Price
from nexus.store.db import Database, StoreUnavailableError, unavailable_as_error

log = logging.getLogger(__name__)

MESSAGE_OVERHEAD_TOKENS = 8  # role and framing tokens per message, generous for every tokenizer
REQUEST_OVERHEAD_TOKENS = 16


# Media parts are a few bytes of URL or reference but are billed by the provider per image or
# per second of audio; each is charged at this conservative ceiling (high-detail images of
# current providers stay below it).
MEDIA_PART_TOKENS = 16_384
_TEXT_PART_TYPES = frozenset({"text"})


def input_token_bound(body: object) -> int:
    """An upper bound on prompt tokens for the whole upstream body (messages, tools, schemas).

    Byte-level tokenizers emit at most one token per UTF-8 byte, so the serialised size of the
    body bounds every text token; each non-text content part (image, audio, file) is charged
    ``MEDIA_PART_TOKENS`` on top, and framing overhead per message is added.
    """
    messages = body.get("messages") if isinstance(body, dict) else body
    count = len(messages) if isinstance(messages, list) else 1
    media = 0
    for message in messages if isinstance(messages, list) else ():
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            media += sum(
                1
                for part in content
                if not (isinstance(part, dict) and part.get("type") in _TEXT_PART_TYPES)
            )
    size = len(json.dumps(body, ensure_ascii=False, default=str).encode())
    return (
        size + count * MESSAGE_OVERHEAD_TOKENS + REQUEST_OVERHEAD_TOKENS + media * MEDIA_PART_TOKENS
    )


def worst_case_cost(price: Price, *, input_tokens: int, output_tokens: int) -> Decimal:
    reasoning = price.reasoning_per_mtok
    output_rate = max(price.output_per_mtok, reasoning) if reasoning is not None else None
    return cost_usd(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=None,
        input_per_mtok=price.input_per_mtok,
        output_per_mtok=output_rate or price.output_per_mtok,
        reasoning_per_mtok=None,
    )


def period_of(moment: datetime) -> date:
    """Budgets are per calendar month in UTC."""
    return moment.astimezone(UTC).date().replace(day=1)


class BudgetMode(StrEnum):
    HARD = "hard"
    SOFT = "soft"


class BudgetScope(StrEnum):
    """M6: a budget applies to the whole tenant, one project or one API key (ADR-023)."""

    TENANT = "tenant"
    PROJECT = "project"
    KEY = "key"


class ReserveStatus(StrEnum):
    RESERVED = "reserved"
    UNLIMITED = "unlimited"  # the tenant has no budget: nothing to reserve
    EXCEEDED = "exceeded"  # a hard budget would be overspent by this attempt


@dataclass(frozen=True)
class Reservation:
    tenant_id: uuid.UUID
    request_id: uuid.UUID
    attempt: int
    amount: Decimal
    status: ReserveStatus
    soft_alert: bool = False  # a soft budget crossed its alert ratio or its limit


@dataclass(frozen=True)
class BudgetView:
    period_start: date
    limit_usd: Decimal
    mode: BudgetMode
    soft_alert_ratio: Decimal
    reserved: Decimal
    spent: Decimal


class BudgetUnavailableError(Exception):
    """The ledger cannot be reached and the tenant may have a hard budget: fail closed."""


class BudgetLedger:
    def __init__(
        self,
        database: Database,
        *,
        lease_seconds: float,
        no_budget_cache_seconds: float = 60.0,
        presence_cache_seconds: float = 10.0,
        fresh: Callable[[], bool] = lambda: True,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._database = database
        self._lease = timedelta(seconds=lease_seconds)
        self._no_budget_ttl = no_budget_cache_seconds
        # Hot path: a tenant seen without a budget less than this long ago is not looked up
        # again (no Postgres round trip for unbudgeted tenants). A budget set through this
        # ledger, or announced by invalidate(), applies at once; one set on another replica
        # applies within this TTL unless invalidation reaches this replica first.
        self._presence_ttl = presence_cache_seconds
        self._fresh = fresh  # False: the presence cache is bypassed (ADR-023)
        # Bumped by every invalidation; a read that started before one is not cached (it may
        # hold the state the invalidation was about).
        self._generation = 0
        self._clock = clock
        self._monotonic = monotonic
        # Tenants seen without any budget, so a Postgres outage can still serve them (RL-6:
        # cached configuration ≤ 60 s). Tenants with a budget are never served without one.
        self._unbudgeted: dict[uuid.UUID, float] = {}

    async def reserve(
        self,
        tenant_id: uuid.UUID,
        request_id: uuid.UUID,
        attempt: int,
        deployment_id: uuid.UUID,
        amount: Decimal,
        *,
        project_id: uuid.UUID | None = None,
        api_key_id: uuid.UUID | None = None,
    ) -> Reservation:
        """Reserve ``amount`` against every budget that applies to the request (tenant, its
        project, its key): all of them or none, in one statement (ADR-023)."""
        now = self._clock()
        period = period_of(now)
        seen = self._unbudgeted.get(tenant_id)
        if seen is not None and self._fresh() and self._monotonic() - seen <= self._presence_ttl:
            return Reservation(tenant_id, request_id, attempt, Decimal(0), ReserveStatus.UNLIMITED)
        lease = now + self._lease
        generation = self._generation
        try:
            async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
                take = _Take(tenant_id, period, amount, request_id, attempt, deployment_id, lease,
                             project_id, api_key_id)  # fmt: skip
                row = await take.run(conn)
                if row.period_rows == 0:
                    # A new period (or no budget at all): open every scope at once, then retry.
                    opened = await conn.fetchval(
                        "SELECT nexus.budget_roll_over($1, $2)", tenant_id, period
                    )
                    if opened:
                        row = await take.run(conn)
                    elif (
                        not await conn.fetchval(
                            "SELECT EXISTS (SELECT 1 FROM nexus.budget WHERE tenant_id = $1)",
                            tenant_id,
                        )
                        and generation == self._generation
                    ):
                        self._unbudgeted[tenant_id] = self._monotonic()
                if row.charged == 0:
                    if row.applicable == 0:
                        return Reservation(
                            tenant_id, request_id, attempt, Decimal(0), ReserveStatus.UNLIMITED
                        )
                    if not row.fits:
                        return Reservation(
                            tenant_id, request_id, attempt, amount, ReserveStatus.EXCEEDED
                        )
                    msg = "budget reservation applicable but not charged"  # defect guard
                    raise RuntimeError(msg)
        except StoreUnavailableError as error:
            seen = self._unbudgeted.get(tenant_id)
            if seen is not None and self._monotonic() - seen <= self._no_budget_ttl:
                return Reservation(
                    tenant_id, request_id, attempt, Decimal(0), ReserveStatus.UNLIMITED
                )
            raise BudgetUnavailableError(str(error)) from error
        self._unbudgeted.pop(tenant_id, None)
        return Reservation(
            tenant_id, request_id, attempt, amount, ReserveStatus.RESERVED, row.soft_alert
        )

    async def settle(self, reservation: Reservation, actual: Decimal) -> bool:
        """Settle at the actual cost. Returns False if it was already settled (idempotent)."""
        if reservation.status is not ReserveStatus.RESERVED:
            return False
        async with (
            unavailable_as_error(),
            self._database.tenant_transaction(reservation.tenant_id) as conn,
        ):
            return await _settle(
                conn,
                reservation.tenant_id,
                reservation.request_id,
                reservation.attempt,
                actual,
                settled_by="request",
            )

    async def sweep(self, *, max_tenants: int = 100, max_rows: int = 500) -> int:
        """Settle expired leases. Returns the number of reservations settled."""
        settled = 0
        async with unavailable_as_error(), self._database.no_tenant_transaction() as conn:
            tenants = [
                r["tenant_id"]
                for r in await conn.fetch(
                    "SELECT tenant_id FROM nexus.tenants_with_expired_leases($1)", max_tenants
                )
            ]
        for tenant_id in tenants:
            async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
                rows = await conn.fetch(
                    "SELECT r.request_id, r.attempt, r.amount, "
                    # The usage record prices only the request's final attempt; earlier
                    # unsettled attempts stay at their reserved amount (conservative).
                    "(SELECT l.cost_usd FROM nexus.request_log AS l "
                    " WHERE l.id = r.request_id AND l.deployment_id = r.deployment_id "
                    " AND r.attempt = (SELECT max(r2.attempt) FROM nexus.budget_reservation r2 "
                    "  WHERE r2.tenant_id = r.tenant_id AND r2.request_id = r.request_id) "
                    " LIMIT 1) AS logged "
                    "FROM nexus.budget_reservation AS r "
                    "WHERE r.state = 'reserved' AND r.lease_expires_at < now() "
                    "ORDER BY r.lease_expires_at LIMIT $1 FOR UPDATE OF r SKIP LOCKED",
                    max_rows,
                )
                for row in rows:
                    actual = row["logged"] if row["logged"] is not None else row["amount"]
                    if await _settle(
                        conn,
                        tenant_id,
                        row["request_id"],
                        row["attempt"],
                        actual,
                        settled_by="sweeper",
                    ):
                        settled += 1
        return settled

    async def view(
        self,
        tenant_id: uuid.UUID,
        scope: BudgetScope = BudgetScope.TENANT,
        scope_id: uuid.UUID | None = None,
    ) -> BudgetView | None:
        period = period_of(self._clock())
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            row = await conn.fetchrow(
                "SELECT period_start, limit_usd, mode, soft_alert_ratio, reserved, spent "
                "FROM nexus.budget WHERE tenant_id = $1 AND period_start <= $2 "
                "AND scope = $3 AND scope_id = $4 ORDER BY period_start DESC LIMIT 1",
                tenant_id,
                period,
                scope.value,
                scope_id or tenant_id,
            )
        if row is None:
            return None
        current = row["period_start"] == period
        return BudgetView(
            period_start=period,
            limit_usd=row["limit_usd"],
            mode=BudgetMode(row["mode"]),
            soft_alert_ratio=row["soft_alert_ratio"],
            reserved=row["reserved"] if current else Decimal(0),
            spent=row["spent"] if current else Decimal(0),
        )

    async def set_budget(
        self,
        tenant_id: uuid.UUID,
        *,
        limit_usd: Decimal,
        mode: BudgetMode,
        ratio: Decimal,
        scope: BudgetScope = BudgetScope.TENANT,
        scope_id: uuid.UUID | None = None,
        connection: object | None = None,
    ) -> None:
        """Set the limit for the current and later periods; spent and reserved are kept. The
        period is first opened for every existing scope, so a budget added mid-period never
        leaves another scope un-rolled. ``connection``: run inside the caller's transaction
        (the admin API's, which also writes the audit record)."""
        period = period_of(self._clock())
        if connection is not None:
            await _upsert_budget(connection, tenant_id, period, limit_usd, mode, ratio, scope,
                                 scope_id or tenant_id)  # fmt: skip
        else:
            async with (
                unavailable_as_error(),
                self._database.tenant_transaction(tenant_id) as conn,
            ):
                await _upsert_budget(conn, tenant_id, period, limit_usd, mode, ratio, scope,
                                     scope_id or tenant_id)  # fmt: skip
        self._unbudgeted.pop(tenant_id, None)

    def invalidate(self, tenant_id: uuid.UUID | None = None) -> None:
        """Forget the cached "no budget" state of a tenant (a budget was set elsewhere), or of
        every tenant. The outage fallback (served without reservation) is dropped too, so a
        tenant that now has a budget is never served unreserved."""
        self._generation += 1
        if tenant_id is None:
            self._unbudgeted.clear()
        else:
            self._unbudgeted.pop(tenant_id, None)


@dataclass(frozen=True)
class _Taken:
    period_rows: int  # budget rows of the tenant for the period (0: period not opened yet)
    applicable: int  # rows that apply to this request
    fits: bool
    charged: int  # rows charged (== applicable when reserved, else 0)
    soft_alert: bool


@dataclass(frozen=True)
class _Take:
    tenant_id: uuid.UUID
    period: date
    amount: Decimal
    request_id: uuid.UUID
    attempt: int
    deployment_id: uuid.UUID
    lease_expires_at: datetime
    project_id: uuid.UUID | None
    api_key_id: uuid.UUID | None

    async def run(self, conn: object) -> _Taken:
        """One statement: lock the applicable rows in a fixed order (scope, scope_id; the same
        order settlement uses, so concurrent requests cannot deadlock), take the amount from
        all of them only if every hard one fits, and record which scopes were charged."""
        row = await conn.fetchrow(  # type: ignore[attr-defined]
            "WITH target AS ("
            " SELECT scope, scope_id, mode, limit_usd, spent, reserved, soft_alert_ratio "
            " FROM nexus.budget WHERE tenant_id = $1 AND period_start = $2 AND ("
            "  (scope = 'tenant' AND scope_id = $1) OR (scope = 'project' AND scope_id = $8) "
            "  OR (scope = 'key' AND scope_id = $9)) "
            " ORDER BY scope, scope_id FOR UPDATE), "
            "verdict AS ("
            " SELECT count(*) AS n, "
            " coalesce(bool_and(mode = 'soft' OR spent + reserved + $3 <= limit_usd), true) "
            "  AS fits, "
            " coalesce(bool_or(mode = 'soft' AND spent + reserved + $3 >= limit_usd "
            "  * soft_alert_ratio), false) AS soft_alert, "
            " array_agg(scope ORDER BY scope, scope_id) AS scopes, "
            " array_agg(scope_id ORDER BY scope, scope_id) AS ids FROM target), "
            "taken AS ("
            " UPDATE nexus.budget AS b SET reserved = b.reserved + $3, updated_at = now() "
            " FROM target AS t, verdict AS v WHERE v.fits AND v.n > 0 AND b.tenant_id = $1 "
            " AND b.period_start = $2 AND b.scope = t.scope AND b.scope_id = t.scope_id "
            " RETURNING 1), "
            "recorded AS ("
            " INSERT INTO nexus.budget_reservation (tenant_id, request_id, attempt, "
            " period_start, deployment_id, amount, lease_expires_at, charged_scopes, "
            " charged_ids) SELECT $1, $4, $5, $2, $6, $3, $7, v.scopes, v.ids FROM verdict AS v "
            " WHERE v.fits AND v.n > 0 RETURNING 1) "
            "SELECT (SELECT count(*) FROM nexus.budget WHERE tenant_id = $1 "
            " AND period_start = $2) AS period_rows, v.n, v.fits, v.soft_alert, "
            " (SELECT count(*) FROM taken) AS charged, (SELECT count(*) FROM recorded) AS rec "
            "FROM verdict AS v",
            self.tenant_id,
            self.period,
            self.amount,
            self.request_id,
            self.attempt,
            self.deployment_id,
            self.lease_expires_at,
            self.project_id,
            self.api_key_id,
        )
        if row["charged"] and (row["charged"] != row["n"] or row["rec"] != 1):
            # Defect guard: a partial take must never commit (the transaction rolls back).
            msg = "budget reservation charged a partial set of scopes"
            raise RuntimeError(msg)
        return _Taken(row["period_rows"], row["n"], row["fits"], row["charged"], row["soft_alert"])


async def _upsert_budget(  # noqa: PLR0917 (one statement's parameters)
    conn: object,
    tenant_id: uuid.UUID,
    period: date,
    limit_usd: Decimal,
    mode: BudgetMode,
    ratio: Decimal,
    scope: BudgetScope,
    scope_id: uuid.UUID,
) -> None:
    await conn.fetchval(  # type: ignore[attr-defined]
        "SELECT nexus.budget_roll_over($1, $2)", tenant_id, period
    )
    await conn.execute(  # type: ignore[attr-defined]
        "INSERT INTO nexus.budget (tenant_id, period_start, scope, scope_id, limit_usd, mode, "
        "soft_alert_ratio) VALUES ($1, $2, $3, $4, $5, $6, $7) "
        "ON CONFLICT (tenant_id, period_start, scope, scope_id) DO UPDATE SET limit_usd = $5, "
        "mode = $6, soft_alert_ratio = $7, updated_at = now()",
        tenant_id,
        period,
        scope.value,
        scope_id,
        limit_usd,
        mode.value,
        ratio,
    )


async def _settle(
    conn: object,
    tenant_id: uuid.UUID,
    request_id: uuid.UUID,
    attempt: int,
    actual: Decimal,
    *,
    settled_by: str,
) -> bool:
    actual = max(actual, Decimal(0))
    # Exactly the scopes the reservation charged, locked in the reservation's order.
    settled: int = await conn.fetchval(  # type: ignore[attr-defined]
        "WITH done AS ("
        " UPDATE nexus.budget_reservation SET state = 'settled', settled_amount = $4, "
        " settled_by = $5, settled_at = now() "
        " WHERE tenant_id = $1 AND request_id = $2 AND attempt = $3 AND state = 'reserved' "
        " RETURNING period_start, amount, charged_scopes, charged_ids), "
        "charged AS (SELECT d.period_start, d.amount, c.scope, c.scope_id FROM done AS d, "
        " unnest(d.charged_scopes, d.charged_ids) AS c(scope, scope_id)), "
        "locked AS (SELECT b.scope, b.scope_id FROM nexus.budget AS b JOIN charged AS c "
        " ON b.tenant_id = $1 AND b.period_start = c.period_start AND b.scope = c.scope "
        " AND b.scope_id = c.scope_id ORDER BY b.scope, b.scope_id FOR UPDATE OF b), "
        "moved AS (UPDATE nexus.budget AS b SET reserved = b.reserved - c.amount, "
        " spent = b.spent + $4, updated_at = now() FROM charged AS c "
        " WHERE (SELECT count(*) FROM locked) >= 0 AND b.tenant_id = $1 "
        " AND b.period_start = c.period_start AND b.scope = c.scope "
        " AND b.scope_id = c.scope_id RETURNING 1) "
        "SELECT count(*) FROM done",
        tenant_id,
        request_id,
        attempt,
        actual,
        settled_by,
    )
    return settled == 1
