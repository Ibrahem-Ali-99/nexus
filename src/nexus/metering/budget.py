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
    ) -> Reservation:
        now = self._clock()
        period = period_of(now)
        seen = self._unbudgeted.get(tenant_id)
        if seen is not None and self._monotonic() - seen <= self._presence_ttl:
            return Reservation(tenant_id, request_id, attempt, Decimal(0), ReserveStatus.UNLIMITED)
        lease = now + self._lease
        try:
            async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
                row = await _take_and_record(
                    conn, tenant_id, period, amount, request_id, attempt, deployment_id, lease
                )
                if row is None:
                    exists = await conn.fetchval(
                        "SELECT 1 FROM nexus.budget WHERE tenant_id = $1 AND period_start = $2",
                        tenant_id,
                        period,
                    )
                    if exists is None and await _roll_over(conn, tenant_id, period):
                        row = await _take_and_record(
                            conn, tenant_id, period, amount, request_id, attempt, deployment_id,
                            lease,
                        )  # fmt: skip
                        exists = 1
                    if row is None:
                        if exists is None:
                            self._unbudgeted[tenant_id] = self._monotonic()
                            return Reservation(
                                tenant_id, request_id, attempt, Decimal(0), ReserveStatus.UNLIMITED
                            )
                        return Reservation(
                            tenant_id, request_id, attempt, amount, ReserveStatus.EXCEEDED
                        )
        except StoreUnavailableError as error:
            seen = self._unbudgeted.get(tenant_id)
            if seen is not None and self._monotonic() - seen <= self._no_budget_ttl:
                return Reservation(
                    tenant_id, request_id, attempt, Decimal(0), ReserveStatus.UNLIMITED
                )
            raise BudgetUnavailableError(str(error)) from error
        self._unbudgeted.pop(tenant_id, None)
        mode, limit, spent, reserved, ratio = row
        soft_alert = mode == BudgetMode.SOFT and spent + reserved >= limit * ratio
        return Reservation(
            tenant_id, request_id, attempt, amount, ReserveStatus.RESERVED, soft_alert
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

    async def view(self, tenant_id: uuid.UUID) -> BudgetView | None:
        period = period_of(self._clock())
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            row = await conn.fetchrow(
                "SELECT period_start, limit_usd, mode, soft_alert_ratio, reserved, spent "
                "FROM nexus.budget WHERE tenant_id = $1 AND period_start <= $2 "
                "ORDER BY period_start DESC LIMIT 1",
                tenant_id,
                period,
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
        self, tenant_id: uuid.UUID, *, limit_usd: Decimal, mode: BudgetMode, ratio: Decimal
    ) -> None:
        """Set the limit for the current and later periods; spent and reserved are kept."""
        period = period_of(self._clock())
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            await conn.execute(
                "INSERT INTO nexus.budget (tenant_id, period_start, limit_usd, mode, "
                "soft_alert_ratio) VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (tenant_id, period_start) DO UPDATE SET limit_usd = $3, mode = $4, "
                "soft_alert_ratio = $5, updated_at = now()",
                tenant_id,
                period,
                limit_usd,
                mode.value,
                ratio,
            )
        self._unbudgeted.pop(tenant_id, None)

    def invalidate(self, tenant_id: uuid.UUID) -> None:
        """Forget the cached "no budget" state of a tenant (a budget was set elsewhere)."""
        self._unbudgeted.pop(tenant_id, None)


async def _take_and_record(  # noqa: PLR0917 (one statement's parameters)
    conn: object,
    tenant_id: uuid.UUID,
    period: date,
    amount: Decimal,
    request_id: uuid.UUID,
    attempt: int,
    deployment_id: uuid.UUID,
    lease_expires_at: datetime,
) -> tuple[str, Decimal, Decimal, Decimal, Decimal] | None:
    """Take ``amount`` from the period's budget and write the reservation row in one statement
    (one round trip, and the budget row is locked only until COMMIT). The INSERT runs only if
    the conditional UPDATE matched, so both happen or neither does."""
    row = await conn.fetchrow(  # type: ignore[attr-defined]
        "WITH taken AS ("
        " UPDATE nexus.budget SET reserved = reserved + $3, updated_at = now() "
        " WHERE tenant_id = $1 AND period_start = $2 "
        " AND (mode = 'soft' OR spent + reserved + $3 <= limit_usd) "
        " RETURNING mode, limit_usd, spent, reserved, soft_alert_ratio), "
        "recorded AS ("
        " INSERT INTO nexus.budget_reservation (tenant_id, request_id, attempt, period_start, "
        " deployment_id, amount, lease_expires_at) "
        " SELECT $1, $4, $5, $2, $6, $3, $7 FROM taken RETURNING 1) "
        "SELECT taken.*, (SELECT count(*) FROM recorded) AS recorded FROM taken",
        tenant_id,
        period,
        amount,
        request_id,
        attempt,
        deployment_id,
        lease_expires_at,
    )
    if row is None:
        return None
    return (row["mode"], row["limit_usd"], row["spent"], row["reserved"], row["soft_alert_ratio"])


async def _roll_over(conn: object, tenant_id: uuid.UUID, period: date) -> bool:
    """Open the period from the latest earlier one (same limit and mode, nothing spent)."""
    result: str = await conn.execute(  # type: ignore[attr-defined]
        "INSERT INTO nexus.budget (tenant_id, period_start, limit_usd, mode, soft_alert_ratio) "
        "SELECT tenant_id, $2, limit_usd, mode, soft_alert_ratio FROM nexus.budget "
        "WHERE tenant_id = $1 AND period_start < $2 ORDER BY period_start DESC LIMIT 1 "
        "ON CONFLICT (tenant_id, period_start) DO NOTHING",
        tenant_id,
        period,
    )
    if result == "INSERT 0 1":
        return True
    # A concurrent request may have opened it: it exists now either way if any earlier existed.
    exists = await conn.fetchval(  # type: ignore[attr-defined]
        "SELECT 1 FROM nexus.budget WHERE tenant_id = $1 AND period_start = $2", tenant_id, period
    )
    return exists is not None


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
    result: str = await conn.execute(  # type: ignore[attr-defined]
        "WITH done AS ("
        " UPDATE nexus.budget_reservation SET state = 'settled', settled_amount = $4, "
        " settled_by = $5, settled_at = now() "
        " WHERE tenant_id = $1 AND request_id = $2 AND attempt = $3 AND state = 'reserved' "
        " RETURNING period_start, amount) "
        "UPDATE nexus.budget AS b SET reserved = b.reserved - done.amount, "
        "spent = b.spent + $4, updated_at = now() FROM done "
        "WHERE b.tenant_id = $1 AND b.period_start = done.period_start",
        tenant_id,
        request_id,
        attempt,
        actual,
        settled_by,
    )
    return result == "UPDATE 1"
