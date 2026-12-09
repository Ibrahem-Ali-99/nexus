"""M4 reliability in the pipeline: retries, fallbacks, circuit breakers, budgets and limits
(RL-1..RL-5, AC-2..AC-4), driven with scripted in-process adapters so every fault is exact.

The real Postgres ledger and the real Valkey limiter are exercised in
``tests/integration/test_m4.py``; here they are replaced by faithful in-memory doubles.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest

from nexus.auth.principal import Principal
from nexus.metering.budget import Reservation, ReserveStatus
from nexus.metering.ledger import UsageRecord
from nexus.metering.limits import Admission, LimitKind, Limits, RateLimiter, Scope
from nexus.pipeline import errors as gateway_errors
from nexus.pipeline.chat import Batch, ChatPipeline, Data, Done, Heartbeat
from nexus.pipeline.drain import Drain
from nexus.pipeline.errors import GatewayError
from nexus.policy.model import Deployment, Price
from nexus.policy.routes_store import ActiveRoute, Shadow
from nexus.providers.egress import EgressPermit
from nexus.providers.types import (
    Completion,
    StreamChunk,
    UpstreamError,
    UpstreamErrorKind,
    Usage,
)
from nexus.resilience.health import BreakerConfig, HealthTracker, RetryConfig
from nexus.routing.routes import parse_policy
from nexus.store.db import StoreUnavailableError
from nexus.telemetry.metrics import GatewayMetrics
from nexus.tiers import PrivacyTier

pytestmark = pytest.mark.anyio

TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000aa")


def _deployment(alias: str, **extra: Any) -> Deployment:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "alias": alias,
        "provider": "fake",
        "upstream_model": alias,
        "endpoint": "https://example.com/v1",
        "api_key_env": None,
        "privacy_tier": PrivacyTier.RESTRICTED,
        "region": "eu",
        "context_window": 100_000,
        "max_output_tokens": 1000,
        "capabilities": frozenset(),
        "allow_private_network": False,
        "enabled": True,
        "price": Price(Decimal(1), Decimal(2)),
    }
    values.update(extra)
    return Deployment(**values)


Step = UpstreamError | str | float  # an error to raise, "ok", or a delay before "ok"


@dataclass
class FakeAdapter:
    """Each upstream model has a script of outcomes, consumed one per call; the last repeats."""

    scripts: dict[str, list[Step]] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    stream_failure: dict[str, int] = field(default_factory=dict)  # fail after n chunks

    def _next(self, model: str) -> Step:
        script = self.scripts.get(model, ["ok"])
        return script.pop(0) if len(script) > 1 else script[0]

    async def _run(self, permit: EgressPermit, body: dict[str, Any]) -> None:
        self.calls.append((permit.upstream_model, body))
        step = self._next(permit.upstream_model)
        if isinstance(step, UpstreamError):
            raise step
        if isinstance(step, float):
            await asyncio.sleep(step)

    async def complete(self, permit: EgressPermit, body: dict[str, Any]) -> Completion:
        await self._run(permit, body)
        content = {"choices": [{"message": {"role": "assistant", "content": "a b"}}]}
        return Completion(body=content, usage=Usage(10, 2))

    async def open_stream(self, permit: EgressPermit, body: dict[str, Any]) -> FakeStream:
        await self._run(permit, body)
        return FakeStream(self.stream_failure.get(permit.upstream_model))


class FakeStream:
    def __init__(self, fail_after: int | None) -> None:
        self.fail_after = fail_after
        self.closed = False

    async def _chunks(self) -> AsyncIterator[StreamChunk]:
        for i in range(3):
            if self.fail_after is not None and i == self.fail_after:
                raise UpstreamError(UpstreamErrorKind.UNAVAILABLE)
            payload = {"choices": [{"delta": {"content": f"t{i}"}}]}
            yield StreamChunk(json.dumps(payload).encode(), None, False, True)
        usage = {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3}}
        yield StreamChunk(json.dumps(usage).encode(), Usage(10, 3), True, False)

    def __aiter__(self) -> AsyncIterator[StreamChunk]:
        return self._chunks()

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class FakeRegistry:
    items: dict[str, Deployment]

    async def deployments(self, tenant_id: uuid.UUID) -> dict[str, Deployment]:
        return self.items


@dataclass
class FakeRoutes:
    items: dict[str, ActiveRoute] = field(default_factory=dict)
    shadow_permits: int = 1_000_000  # leased shadow decisions (migration 0009)

    def shadow_permit(self, tenant_id: uuid.UUID, shadow: Shadow) -> bool:
        if self.shadow_permits <= 0:
            return False
        self.shadow_permits -= 1
        return True

    async def active(self, tenant_id: uuid.UUID) -> dict[str, ActiveRoute]:
        return self.items

    def put(self, name: str, definition: dict[str, object]) -> None:
        self.items[name] = ActiveRoute(name, 1, definition, parse_policy(name, 1, definition))


@dataclass
class MemoryLedger:
    """In-memory double of BudgetLedger with the same atomic and idempotent semantics."""

    limit: Decimal | None = None
    reserved: Decimal = Decimal(0)
    spent: Decimal = Decimal(0)
    open: dict[tuple[uuid.UUID, int], Decimal] = field(default_factory=dict)
    settlements: list[tuple[int, Decimal]] = field(default_factory=list)
    down: bool = False
    amounts: list[Decimal] = field(default_factory=list)

    async def reserve(
        self,
        tenant: uuid.UUID,
        request: uuid.UUID,
        attempt: int,
        dep: uuid.UUID,
        amount: Decimal,
        **scopes: object,
    ) -> Reservation:
        if self.down:
            from nexus.metering.budget import BudgetUnavailableError  # noqa: PLC0415

            raise BudgetUnavailableError("down")
        if self.limit is None:
            return Reservation(tenant, request, attempt, Decimal(0), ReserveStatus.UNLIMITED)
        if self.spent + self.reserved + amount > self.limit:
            return Reservation(tenant, request, attempt, amount, ReserveStatus.EXCEEDED)
        self.reserved += amount
        self.open[(request, attempt)] = amount
        self.amounts.append(amount)
        return Reservation(tenant, request, attempt, amount, ReserveStatus.RESERVED)

    async def settle(self, reservation: Reservation, actual: Decimal) -> bool:
        amount = self.open.pop((reservation.request_id, reservation.attempt), None)
        if amount is None:
            return False
        self.reserved -= amount
        self.spent += actual
        self.settlements.append((reservation.attempt, actual))
        return True


@dataclass
class Sink:
    records: list[UsageRecord] = field(default_factory=list)

    def submit(self, record: UsageRecord) -> None:
        self.records.append(record)


@dataclass
class Harness:
    pipeline: ChatPipeline
    adapter: FakeAdapter
    sink: Sink
    metrics: GatewayMetrics
    routes: FakeRoutes
    registry: FakeRegistry
    health: HealthTracker
    ledger: MemoryLedger | None
    principal: Principal

    async def prepare(self, model: str, **extra: Any):  # type: ignore[no-untyped-def]
        body = {"model": model, "messages": [{"role": "user", "content": "hello"}]} | extra
        return await self.pipeline.prepare(
            self.principal, body, request_id=uuid.uuid4(), started=time.perf_counter()
        )

    async def complete(self, model: str, **extra: Any):  # type: ignore[no-untyped-def]
        return await self.pipeline.complete(await self.prepare(model, **extra))

    async def stream(self, model: str, **extra: Any) -> list[object]:
        result = await self.pipeline.open_stream(await self.prepare(model, stream=True, **extra))
        return [event async for event in result.events]


def _harness(
    deployments: list[Deployment],
    *,
    ledger: MemoryLedger | None = None,
    limiter: RateLimiter | None = None,
    retry: RetryConfig | None = None,
    breaker: BreakerConfig | None = None,
    clock: list[float] | None = None,
    principal: Principal | None = None,
    ttft_timeout: float = 5.0,
) -> Harness:
    metrics = GatewayMetrics()
    now = clock or [0.0]
    health = HealthTracker(breaker or BreakerConfig(), clock=lambda: now[0])
    adapter, sink, routes = FakeAdapter(), Sink(), FakeRoutes()
    registry = FakeRegistry({d.alias: d for d in deployments})
    pipeline = ChatPipeline(
        registry=registry,
        routes=routes,
        adapters={"fake": adapter},
        ledger=sink,
        metrics=metrics,
        drain=Drain(),
        secret=lambda name: None,
        heartbeat_seconds=0.05,
        budget=ledger,  # type: ignore[arg-type]
        limiter=limiter,
        health=health,
        retry=retry or RetryConfig(base_delay_seconds=0.001, max_delay_seconds=0.002),
        output_cap=100,
        ttft_timeout_seconds=ttft_timeout,
        total_timeout_seconds=30,
    )
    principal = principal or Principal(
        tenant_id=TENANT,
        project_id=None,
        api_key_id=uuid.uuid4(),
        classification_floor=PrivacyTier.PUBLIC,
        allowed_regions=(),
        allowed_models=(),
    )
    return Harness(pipeline, adapter, sink, metrics, routes, registry, health, ledger, principal)


def _down() -> UpstreamError:
    return UpstreamError(UpstreamErrorKind.UNAVAILABLE, status=503)


ROUTE = {"strategy": "static", "candidates": ["a", "b", "c"]}


# --- Retries and fallbacks ---------------------------------------------------------------


async def test_transient_failure_is_retried_on_the_same_deployment() -> None:
    h = _harness([_deployment("a")])
    h.adapter.scripts["a"] = [_down(), "ok"]
    result = await h.complete("a")
    assert result.headers["x-nexus-model"] == "a"
    assert [c[0] for c in h.adapter.calls] == ["a", "a"]
    [record] = h.sink.records
    assert record.status == "ok"
    assert record.decision is not None
    assert [a["outcome"] for a in record.decision.attempts] == ["unavailable", "ok"]


async def test_fallback_moves_to_the_next_eligible_candidate() -> None:
    h = _harness([_deployment("a"), _deployment("b"), _deployment("c")])
    h.routes.put("r", ROUTE)
    h.adapter.scripts["a"] = [_down()]
    result = await h.complete("r")
    assert result.headers["x-nexus-model"] == "b"
    assert [c[0] for c in h.adapter.calls] == ["a", "a", "b"]  # one retry, then fallback
    record = h.sink.records[-1]
    assert record.model_alias == "b"
    assert record.decision is not None
    assert record.decision.chosen == "a"  # routing's choice; attempts show what happened
    assert [a["model"] for a in record.decision.attempts] == ["a", "a", "b"]


async def test_fallback_never_reaches_a_candidate_that_fails_a_hard_constraint() -> None:
    """Constraints never relax on fallback: a public-tier candidate is never tried for
    restricted content, even when every eligible candidate is down (ADR-013)."""
    h = _harness([_deployment("a"), _deployment("b", privacy_tier=PrivacyTier.PUBLIC)])
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    h.adapter.scripts["a"] = [_down()]
    with pytest.raises(GatewayError) as raised:
        await h.complete("r", nexus={"classification": "restricted"})
    assert raised.value.status == 503
    assert {c[0] for c in h.adapter.calls} == {"a"}


async def test_fallback_respects_route_regions() -> None:
    h = _harness([_deployment("a"), _deployment("b", region="us")])
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"], "allowed_regions": ["eu"]})
    h.adapter.scripts["a"] = [_down()]
    with pytest.raises(GatewayError):
        await h.complete("r")
    assert {c[0] for c in h.adapter.calls} == {"a"}


async def test_a_rejected_request_is_not_retried_or_sent_elsewhere() -> None:
    h = _harness([_deployment("a"), _deployment("b")])
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    h.adapter.scripts["a"] = [UpstreamError(UpstreamErrorKind.REJECTED, status=400)]
    with pytest.raises(GatewayError) as raised:
        await h.complete("r")
    assert raised.value.code == "upstream_rejected"
    assert [c[0] for c in h.adapter.calls] == ["a"]


async def test_429_marks_quota_exhausted_without_opening_the_error_breaker() -> None:
    clock = [0.0]
    h = _harness([_deployment("a"), _deployment("b")], clock=clock)
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    h.adapter.scripts["a"] = [UpstreamError(UpstreamErrorKind.RATE_LIMITED, retry_after=30)]
    assert (await h.complete("r")).headers["x-nexus-model"] == "b"
    assert (await h.complete("r")).headers["x-nexus-model"] == "b"
    assert [c[0] for c in h.adapter.calls] == ["a", "b", "b"]  # a skipped while exhausted
    assert h.health.state("a").value == "closed"
    record = h.sink.records[-1]
    assert record.decision is not None
    assert record.decision.attempts[0] == {"model": "a", "outcome": "quota_exhausted"}
    clock[0] = 31.0
    h.adapter.scripts["a"] = ["ok"]
    assert (await h.complete("r")).headers["x-nexus-model"] == "a"


async def test_short_retry_after_is_honoured_on_the_same_deployment() -> None:
    h = _harness([_deployment("a")])
    h.adapter.scripts["a"] = [UpstreamError(UpstreamErrorKind.RATE_LIMITED, retry_after=0.01), "ok"]
    began = time.perf_counter()
    assert (await h.complete("a")).headers["x-nexus-model"] == "a"
    assert time.perf_counter() - began >= 0.01
    assert len(h.adapter.calls) == 2


async def test_attempts_are_bounded_across_the_chain() -> None:
    deployments = [_deployment(name) for name in "abcdef"]
    h = _harness(deployments, retry=RetryConfig(base_delay_seconds=0, max_attempts=3))
    h.routes.put("r", {"strategy": "static", "candidates": list("abcdef")})
    for name in "abcdef":
        h.adapter.scripts[name] = [_down()]
    with pytest.raises(GatewayError) as raised:
        await h.complete("r")
    assert raised.value.code == "upstream_unavailable"
    assert len(h.adapter.calls) == 3


async def test_upstream_timeout_before_the_response_falls_back() -> None:
    h = _harness([_deployment("a"), _deployment("b")], ttft_timeout=0.05)
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    h.adapter.scripts["a"] = [1.0]  # never answers within the timeout
    events = await h.stream("r")
    assert any(isinstance(e, Batch) for e in events)
    assert [c[0] for c in h.adapter.calls] == ["a", "a", "b"]


# --- Circuit breaker ---------------------------------------------------------------------


async def test_breaker_opens_on_errors_excludes_and_recovers_through_a_probe() -> None:
    clock = [0.0]
    config = BreakerConfig(min_calls=2, failure_ratio=0.5, open_seconds=10)
    h = _harness(
        [_deployment("a"), _deployment("b")],
        clock=clock,
        breaker=config,
        retry=RetryConfig(attempts_per_deployment=1, base_delay_seconds=0),
    )
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    h.adapter.scripts["a"] = [_down(), _down(), "ok"]
    await h.complete("r")
    await h.complete("r")
    assert h.health.state("a").value == "open"
    calls = len(h.adapter.calls)
    assert (await h.complete("r")).headers["x-nexus-model"] == "b"
    assert h.adapter.calls[calls][0] == "b"  # a not attempted while open
    clock[0] = 11.0  # cool-down over: one probe is admitted and succeeds
    assert (await h.complete("r")).headers["x-nexus-model"] == "a"
    assert h.health.state("a").value == "closed"


def test_half_open_admits_one_probe_and_a_failed_probe_reopens() -> None:
    clock = [0.0]
    health = HealthTracker(BreakerConfig(min_calls=1, open_seconds=5), clock=lambda: clock[0])
    health.record_failure("a")
    assert health.availability("a").value == "circuit_open"
    clock[0] = 6.0
    assert health.availability("a").value == "available"  # the probe
    assert health.availability("a").value == "circuit_open"  # no second concurrent probe
    health.record_failure("a")
    assert health.state("a").value == "open"
    clock[0] = 12.0
    assert health.availability("a").value == "available"
    health.record_success("a")
    assert health.state("a").value == "closed"


def test_breaker_needs_minimum_calls_and_ratio() -> None:
    health = HealthTracker(BreakerConfig(min_calls=4, failure_ratio=0.5))
    for _ in range(3):
        health.record_success("a")
    health.record_failure("a")
    assert health.state("a").value == "closed"  # 1 of 4 failed
    health.record_failure("a")
    health.record_failure("a")
    assert health.state("a").value == "open"  # 3 of 6


# --- Streams -----------------------------------------------------------------------------


async def test_no_retry_or_fallback_after_the_first_byte() -> None:
    h = _harness([_deployment("a"), _deployment("b")])
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    h.adapter.stream_failure["a"] = 1  # fails after one content chunk
    events = await h.stream("r")
    assert [c[0] for c in h.adapter.calls] == ["a"]
    payloads = [p for e in events if isinstance(e, Batch) for p in e.payloads]
    errors = [e for e in events if isinstance(e, Data)]
    assert len(payloads) == 1
    assert json.loads(errors[0].payload)["error"]["code"] == "upstream_stream_failed"
    assert isinstance(events[-1], Done)
    record = h.sink.records[-1]
    assert (record.status, record.usage_estimated, record.out_tokens) == ("upstream_error", True, 1)


# --- Budgets -----------------------------------------------------------------------------


async def test_each_attempt_reserves_and_settles_and_success_settles_at_actual_cost() -> None:
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a"), _deployment("b")], ledger=ledger)
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    h.adapter.scripts["a"] = [_down()]
    await h.complete("r")
    await h.pipeline.aclose()
    assert ledger.open == {}
    assert ledger.reserved == 0
    # Two failed attempts on a (settled at 0), then b at its billed cost.
    assert [s[1] for s in ledger.settlements] == [0, 0, Decimal("0.000014000")]
    assert ledger.spent == Decimal("0.000014000")


async def test_reservation_covers_the_injected_output_cap() -> None:
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a", max_output_tokens=50)], ledger=ledger)
    await h.complete("a")
    [(_, body)] = h.adapter.calls
    assert body["max_tokens"] == 50  # min(output cap 100, deployment max 50)
    await h.pipeline.aclose()


async def test_budget_aware_fallback_skips_candidates_over_the_headroom() -> None:
    ledger = MemoryLedger(limit=Decimal("0.001"))
    pricey = _deployment("a", price=Price(Decimal(1000), Decimal(1000)))
    h = _harness([pricey, _deployment("b")], ledger=ledger)
    h.routes.put("r", {"strategy": "static", "candidates": ["a", "b"]})
    result = await h.complete("r")
    assert result.headers["x-nexus-model"] == "b"
    assert [c[0] for c in h.adapter.calls] == ["b"]
    record = h.sink.records[-1]
    assert record.decision is not None
    assert record.decision.attempts[0] == {"model": "a", "outcome": "budget_exceeded"}
    await h.pipeline.aclose()


async def test_an_exhausted_hard_budget_rejects_with_budget_exceeded() -> None:
    ledger = MemoryLedger(limit=Decimal(0))
    h = _harness([_deployment("a")], ledger=ledger)
    with pytest.raises(GatewayError) as raised:
        await h.complete("a")
    assert (raised.value.status, raised.value.code) == (429, "budget_exceeded")
    assert not h.adapter.calls


async def test_an_unreachable_ledger_fails_closed() -> None:
    ledger = MemoryLedger(limit=Decimal(1), down=True)
    h = _harness([_deployment("a")], ledger=ledger)
    with pytest.raises(GatewayError) as raised:
        await h.complete("a")
    assert raised.value.status == 503
    assert not h.adapter.calls


async def test_concurrent_requests_never_reserve_past_the_limit() -> None:
    ledger = MemoryLedger(limit=Decimal("0.0005"))
    h = _harness([_deployment("a")], ledger=ledger)
    h.adapter.scripts["a"] = [0.01]  # slow enough that every request overlaps

    async def one() -> str:
        try:
            await h.complete("a")
        except GatewayError as error:
            return error.code
        return "ok"

    outcomes = await asyncio.gather(*(one() for _ in range(50)))
    await h.pipeline.aclose()
    worst = ledger.amounts[0]  # the same body and deployment: every reservation is equal
    assert set(ledger.amounts) == {worst}
    admitted = outcomes.count("ok")
    assert admitted == int(Decimal("0.0005") // worst)
    assert set(outcomes) == {"ok", "budget_exceeded"}
    assert ledger.spent <= ledger.limit  # type: ignore[operator]
    assert ledger.reserved == 0


async def test_cancellation_mid_attempt_settles_the_reservation() -> None:
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a")], ledger=ledger)
    h.adapter.scripts["a"] = [5.0]
    task = asyncio.create_task(h.complete("a"))
    for _ in range(100):
        if ledger.open:
            break
        await asyncio.sleep(0.005)
    assert ledger.open
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await h.pipeline.aclose()
    assert ledger.open == {}  # no leaked reservation
    assert ledger.reserved == 0
    assert h.sink.records[-1].status == "cancelled"


async def test_cancelled_stream_after_first_byte_settles_and_releases() -> None:
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a")], ledger=ledger)
    result = await h.pipeline.open_stream(await h.prepare("a", stream=True))
    events = result.events
    first = await events.__anext__()
    assert isinstance(first, (Batch, Heartbeat))
    await events.aclose()  # the client went away
    await h.pipeline.aclose()
    assert ledger.open == {}
    assert h.sink.records[-1].status == "cancelled"


# --- Rate and concurrency limits ---------------------------------------------------------


class FakeRedis:
    def __init__(self) -> None:
        self.up = True

    async def eval(self, script: str, numkeys: int, *args: object) -> object:
        msg = "connection refused"
        raise ConnectionError(msg)


async def test_rate_limits_reject_with_429_and_degrade_locally_without_redis() -> None:
    redis = FakeRedis()
    limiter = RateLimiter(redis, replicas=2, lease_seconds=60)  # type: ignore[arg-type]
    principal = Principal(
        tenant_id=TENANT,
        project_id=None,
        api_key_id=uuid.uuid4(),
        classification_floor=PrivacyTier.PUBLIC,
        allowed_regions=(),
        allowed_models=(),
        key_limits=Limits(requests_per_minute=4),
    )
    h = _harness([_deployment("a")], limiter=limiter, principal=principal)
    codes = []
    for _ in range(4):
        try:
            await h.complete("a")
            codes.append("ok")
        except GatewayError as error:
            codes.append(f"{error.code}:{error.headers.get('retry-after') is not None}")
    # Redis is down: the local limit is 4 / 2 replicas = 2 per minute.
    assert codes == ["ok", "ok", "rate_limit_exceeded:True", "rate_limit_exceeded:True"]
    assert len(h.adapter.calls) == 2


async def test_concurrency_slot_is_released_when_the_request_ends() -> None:
    limiter = RateLimiter(None, replicas=1, lease_seconds=60)
    principal = dataclasses.replace(_harness([]).principal, tenant_limits=Limits(max_concurrency=1))
    h = _harness([_deployment("a")], limiter=limiter, principal=principal)
    h.adapter.scripts["a"] = [0.05]
    first = asyncio.create_task(h.complete("a"))
    await asyncio.sleep(0.01)
    with pytest.raises(GatewayError) as raised:
        await h.complete("a")
    assert raised.value.code == "rate_limit_exceeded"
    await first
    await h.pipeline.aclose()
    await h.complete("a")  # the slot came back
    await h.pipeline.aclose()


async def test_concurrency_slot_is_released_when_routing_rejects() -> None:
    limiter = RateLimiter(None, replicas=1, lease_seconds=60)
    principal = dataclasses.replace(_harness([]).principal, tenant_limits=Limits(max_concurrency=1))
    h = _harness([_deployment("a")], limiter=limiter, principal=principal)
    for _ in range(3):
        with pytest.raises(GatewayError) as raised:
            await h.complete("unknown")
        assert raised.value.code == "no_eligible_model"
        await h.pipeline.aclose()


def test_local_limiter_counts_tokens_and_windows() -> None:
    now = [0.0]
    limiter = RateLimiter(None, replicas=1, lease_seconds=60, clock=lambda: now[0])

    async def run() -> list[Admission]:
        scope = [Scope("tenant", "t", Limits(tokens_per_minute=100))]
        first = await limiter.admit(scope, tokens=60)
        second = await limiter.admit(scope, tokens=60)
        now[0] = 61.0
        third = await limiter.admit(scope, tokens=60)
        return [first, second, third]

    first, second, third = asyncio.run(run())
    assert first.allowed
    assert not second.allowed
    assert second.kind is LimitKind.TOKENS
    assert third.allowed  # a new window


def test_error_mapping_for_limits_and_budgets() -> None:
    assert gateway_errors.limit_exceeded(0.2).headers == {"retry-after": "1"}
    error = gateway_errors.budget_exceeded()
    assert (error.status, error.type, error.headers) == (429, "insufficient_quota", {})


async def test_store_unavailable_during_settlement_is_left_to_the_sweeper() -> None:
    class FlakyLedger(MemoryLedger):
        async def settle(self, reservation: Reservation, actual: Decimal) -> bool:
            raise StoreUnavailableError("down")

    ledger = FlakyLedger(limit=Decimal(1))
    h = _harness([_deployment("a")], ledger=ledger)
    await h.complete("a")
    await h.pipeline.aclose()
    assert len(ledger.open) == 1  # still reserved: the sweeper settles it after the lease
    sample = h.metrics.budget.labels("settle_deferred")._value.get()
    assert sample == 1


# --- Regressions from the independent M4 reviews ------------------------------------------


async def test_a_half_open_probe_is_released_when_the_ledger_fails() -> None:
    """Review H1: a probe claimed before a ledger outage must not pin the breaker open."""
    clock = [0.0]
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness(
        [_deployment("a")],
        ledger=ledger,
        clock=clock,
        breaker=BreakerConfig(min_calls=1, open_seconds=5),
        retry=RetryConfig(attempts_per_deployment=1),
    )
    h.adapter.scripts["a"] = [_down(), "ok"]
    with pytest.raises(GatewayError):
        await h.complete("a")
    assert h.health.state("a").value == "open"
    clock[0] = 6.0
    ledger.down = True  # the probe is claimed, then the reservation fails
    with pytest.raises(GatewayError) as raised:
        await h.complete("a")
    assert raised.value.status == 503
    ledger.down = False
    assert (await h.complete("a")).headers["x-nexus-model"] == "a"  # a new probe was possible
    assert h.health.state("a").value == "closed"
    await h.pipeline.aclose()


def test_a_lost_probe_is_given_up_after_a_cool_down() -> None:
    clock = [0.0]
    health = HealthTracker(BreakerConfig(min_calls=1, open_seconds=5), clock=lambda: clock[0])
    health.record_failure("a")
    clock[0] = 6.0
    assert health.availability("a").value == "available"  # probe claimed and never reported
    assert health.availability("a").value == "circuit_open"
    clock[0] = 11.0
    assert health.availability("a").value == "available"


async def test_retries_end_by_the_total_deadline() -> None:
    """Review H2: per-attempt timeouts cannot add up past the request's total timeout."""
    h = _harness([_deployment(n) for n in "abcd"], ttft_timeout=10)
    h.pipeline._total_timeout = 0.3
    h.routes.put("r", {"strategy": "static", "candidates": list("abcd")})
    for name in "abcd":
        h.adapter.scripts[name] = [5.0]
    began = time.perf_counter()
    with pytest.raises(GatewayError):
        await h.complete("r")
    assert time.perf_counter() - began < 1.0


async def test_slot_is_released_when_the_registry_is_down() -> None:
    """Review H3: a store outage after admission must not keep the concurrency slot."""
    limiter = RateLimiter(None, replicas=1, lease_seconds=60)
    principal = dataclasses.replace(_harness([]).principal, tenant_limits=Limits(max_concurrency=1))
    h = _harness([_deployment("a")], limiter=limiter, principal=principal)

    async def down(tenant_id: uuid.UUID) -> dict[str, Deployment]:
        raise StoreUnavailableError("down")

    h.registry.deployments = down  # type: ignore[method-assign]
    for _ in range(3):
        with pytest.raises(StoreUnavailableError):
            await h.complete("a")
        await h.pipeline.aclose()


async def test_a_request_larger_than_the_token_limit_is_refused_without_retry_after() -> None:
    limiter = RateLimiter(None, replicas=1, lease_seconds=60)
    principal = dataclasses.replace(_harness([]).principal, key_limits=Limits(tokens_per_minute=50))
    h = _harness([_deployment("a")], limiter=limiter, principal=principal)
    with pytest.raises(GatewayError) as raised:
        await h.complete("a", max_tokens=100)
    assert (raised.value.status, raised.value.code) == (400, "tokens_exceed_rate_limit")
    assert "retry-after" not in raised.value.headers


async def test_reservation_bounds_n_choices_tools_and_media() -> None:
    """Security review H1: the worst case covers n completions, tool schemas and images."""
    ledger = MemoryLedger(limit=Decimal(100))
    h = _harness([_deployment("a", capabilities=frozenset({"n"}))], ledger=ledger)
    await h.complete("a", max_tokens=10)
    plain = ledger.amounts[-1]
    await h.complete("a", max_tokens=10, n=4)
    # 3 more choices x 10 tokens x $2/M, plus the bytes of "n" itself in the input bound
    assert Decimal("0.00006") <= ledger.amounts[-1] - plain < Decimal("0.00007")
    image = {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}}
    body = [{"role": "user", "content": [{"type": "text", "text": "hi"}, image]}]
    await h.pipeline.complete(
        await h.pipeline.prepare(
            h.principal,
            {"model": "a", "messages": body, "max_tokens": 10},
            request_id=uuid.uuid4(),
            started=time.perf_counter(),
        )
    )
    assert ledger.amounts[-1] - plain > Decimal("0.016")  # >= 16k tokens at $1/M
    await h.pipeline.aclose()


async def test_a_cancelled_request_is_charged_its_reserved_worst_case() -> None:
    """Architecture review: without provider usage the budget assumes the provider billed the
    whole completion, so cancelling cannot be used to overspend a hard budget."""
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a")], ledger=ledger)
    h.adapter.scripts["a"] = [5.0]
    task = asyncio.create_task(h.complete("a"))
    for _ in range(100):
        if h.adapter.calls:  # the upstream call is in flight
            break
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await h.pipeline.aclose()
    assert ledger.settlements == [(1, ledger.amounts[0])]


async def test_cancellation_during_the_reservation_does_not_leak_it() -> None:
    """Security review L1: a reservation committed after the client left is released."""

    class SlowLedger(MemoryLedger):
        async def reserve(self, *args: Any, **kwargs: Any) -> Reservation:
            await asyncio.sleep(0.05)
            return await super().reserve(*args, **kwargs)

    ledger = SlowLedger(limit=Decimal(1))
    h = _harness([_deployment("a")], ledger=ledger)
    task = asyncio.create_task(h.complete("a"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await h.pipeline.aclose()
    assert ledger.open == {}
    assert ledger.settlements == [(1, Decimal(0))]  # nothing was sent upstream
    assert not h.adapter.calls


async def test_budget_refusals_do_not_use_up_the_attempt_cap() -> None:
    ledger = MemoryLedger(limit=Decimal("0.001"))
    pricey = [_deployment(n, price=Price(Decimal(1000), Decimal(1000))) for n in "abc"]
    h = _harness([*pricey, _deployment("d")], ledger=ledger, retry=RetryConfig(max_attempts=1))
    h.routes.put("r", {"strategy": "static", "candidates": list("abcd")})
    assert (await h.complete("r")).headers["x-nexus-model"] == "d"
    await h.pipeline.aclose()


async def test_a_stream_that_never_starts_is_settled_released_and_closed() -> None:
    """M4 verification: ``aclose()`` on an unstarted async generator skips its ``finally``, so a
    response dropped before its first event used to hold the reservation, the concurrency slot
    and the upstream connection until their leases expired."""
    ledger = MemoryLedger(limit=Decimal(1))
    limiter = RateLimiter(None, replicas=1, lease_seconds=60)
    principal = dataclasses.replace(_harness([]).principal, tenant_limits=Limits(max_concurrency=1))
    h = _harness([_deployment("a")], ledger=ledger, limiter=limiter, principal=principal)
    opened: list[FakeStream] = []
    original = h.adapter.open_stream

    async def track(permit: EgressPermit, body: dict[str, Any]) -> FakeStream:
        stream = await original(permit, body)
        opened.append(stream)
        return stream

    h.adapter.open_stream = track  # type: ignore[method-assign]
    result = await h.pipeline.open_stream(await h.prepare("a", stream=True))
    await result.events.aclose()  # never iterated
    await result.events.aclose()  # idempotent
    await h.pipeline.aclose()
    assert opened[0].closed
    assert ledger.open == {}
    assert ledger.settlements == [(1, ledger.amounts[0])]  # charged its worst case (estimated)
    assert h.sink.records[-1].status == "cancelled"
    await h.complete("a")  # the concurrency slot came back
    await h.pipeline.aclose()


async def test_sse_response_closes_its_events_when_the_response_cannot_start() -> None:
    from nexus.api.sse import SseResponse  # noqa: PLC0415

    class Events:
        closed = False

        def __aiter__(self) -> Events:
            return self

        async def __anext__(self) -> object:
            raise StopAsyncIteration

        async def aclose(self) -> None:
            Events.closed = True

    async def send(message: object) -> None:
        raise OSError("client gone")

    async def receive() -> dict[str, str]:
        return {"type": "http.disconnect"}

    response = SseResponse(Events(), {})  # type: ignore[arg-type]
    with pytest.raises(OSError, match="client gone"):
        await response({"type": "http"}, receive, send)
    assert Events.closed


async def test_an_unpriced_deployment_fails_closed_under_a_budget() -> None:
    """Security review M1: no price means no worst case, so nothing is reserved or sent."""
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a", price=None)], ledger=ledger)
    with pytest.raises(GatewayError) as raised:
        await h.complete("a")
    # The routing filter already excludes it; the pipeline's own 503 guard is the second layer.
    assert raised.value.code == "no_eligible_model"
    assert not h.adapter.calls
    assert ledger.amounts == []
    await h.pipeline.aclose()


# --- M4 hardening: per-deployment capacity, strict limits, overruns -----------------------


async def test_a_deployment_at_capacity_is_skipped_for_the_next_eligible_candidate() -> None:
    limiter = RateLimiter(None, replicas=1, lease_seconds=60)
    h = _harness(
        [_deployment("a", max_concurrency=1), _deployment("b"), _deployment("c")], limiter=limiter
    )
    h.routes.put("r", ROUTE)
    h.adapter.scripts["a"] = [0.05]
    first = asyncio.create_task(h.complete("r"))
    for _ in range(100):
        if h.adapter.calls:
            break
        await asyncio.sleep(0.005)
    second = await h.complete("r")
    assert second.headers["x-nexus-model"] == "b"
    assert h.metrics.limited.labels("deployment", "concurrency")._value.get() == 1
    await first
    await h.pipeline.aclose()
    third = await h.complete("r")  # a's slot came back when the first finished
    assert third.headers["x-nexus-model"] == "a"
    await h.pipeline.aclose()


async def test_a_deployment_whose_capacity_is_exhausted_everywhere_is_unavailable() -> None:
    limiter = RateLimiter(None, replicas=1, lease_seconds=60)
    h = _harness([_deployment("a", tokens_per_minute=10)], limiter=limiter)
    with pytest.raises(GatewayError) as raised:
        await h.complete("a")  # needs more than 10 tokens: never admitted
    assert raised.value.status in {422, 503}
    assert not h.adapter.calls
    await h.pipeline.aclose()


async def test_strict_tenants_are_refused_while_the_shared_limiter_is_down() -> None:
    limiter = RateLimiter(FakeRedis(), replicas=2, lease_seconds=60)  # type: ignore[arg-type]
    base = _harness([]).principal
    strict = dataclasses.replace(
        base, tenant_limits=Limits(requests_per_minute=100), strict_limits=True
    )
    h = _harness([_deployment("a")], limiter=limiter, principal=strict)
    with pytest.raises(GatewayError) as raised:
        await h.complete("a")
    assert (raised.value.status, raised.value.code) == (503, "service_unavailable")
    assert not h.adapter.calls
    lenient = dataclasses.replace(strict, strict_limits=False)
    h2 = _harness([_deployment("a")], limiter=limiter, principal=lenient)
    await h2.complete("a")  # degraded local limits (RL-6)
    await h2.pipeline.aclose()


async def test_usage_beyond_the_reserved_worst_case_is_settled_in_full_and_counted() -> None:
    """A provider that ignores max_tokens bills more than the reservation: the gateway cannot
    prevent the upstream cost, but it settles all of it and makes the overrun visible."""
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a")], ledger=ledger)

    async def generous(permit: EgressPermit, body: dict[str, Any]) -> Completion:
        completion = await FakeAdapter.complete(h.adapter, permit, body)
        return dataclasses.replace(completion, usage=Usage(10, 100_000))  # ignored max_tokens

    h.adapter.complete = generous  # type: ignore[method-assign]
    await h.complete("a", max_tokens=1)
    await h.pipeline.aclose()
    ((_attempt, settled),) = ledger.settlements
    assert settled > ledger.amounts[0]
    assert h.metrics.budget.labels("overrun")._value.get() == 1


# --- Verification follow-ups (M4 report #2 and #10) ----------------------------------------
class _StallingStream(FakeStream):
    """Sends one token, then goes silent (a model that stalls mid-stream)."""

    async def _chunks(self) -> AsyncIterator[StreamChunk]:
        payload = {"choices": [{"delta": {"content": "t0"}}]}
        yield StreamChunk(json.dumps(payload).encode(), None, False, True)
        await asyncio.sleep(60)


async def test_a_stream_stalled_mid_response_ends_at_the_total_deadline() -> None:
    """RL-4: the total timeout bounds a stream after its first byte too; heartbeats keep the
    connection alive meanwhile, and the attempt is settled and released."""
    ledger = MemoryLedger(limit=Decimal(1))
    h = _harness([_deployment("a")], ledger=ledger, ttft_timeout=10)
    h.pipeline._total_timeout = 0.4

    async def stalling(permit: object, body: dict[str, Any]) -> FakeStream:
        return _StallingStream(None)

    h.adapter.open_stream = stalling  # type: ignore[method-assign]
    began = time.perf_counter()
    events = await h.stream("a")
    elapsed = time.perf_counter() - began
    assert elapsed < 2.0  # bounded by the deadline, not by the 60 s stall
    assert any(isinstance(e, Heartbeat) for e in events)  # kept alive while silent
    await h.pipeline.aclose()
    assert ledger.open == {}
    assert h.sink.records[-1].status != "ok"


def _crc16(data: bytes) -> int:
    """CRC16/XMODEM, the Redis Cluster key-slot hash."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


def _slot(key: str) -> int:
    start = key.find("{")
    if start != -1:
        end = key.find("}", start + 1)
        if end > start + 1:
            key = key[start + 1 : end]
    return _crc16(key.encode()) % 16384


class _RecordingRedis:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def eval(self, script: str, numkeys: int, *args: object) -> object:
        self.calls.append([str(a) for a in args[:numkeys]])
        return [1, -1, 0, 0]


async def test_every_limiter_script_call_stays_within_one_cluster_slot() -> None:
    """M4 report #10: a script touching keys in several slots fails on a Valkey cluster
    (CROSSSLOT); tenant and key scopes share the tenant's hash tag, deployment scopes their own."""
    assert _slot("123456789") == 0x31C3 % 16384  # CRC16/XMODEM check value
    redis = _RecordingRedis()
    limiter = RateLimiter(redis, replicas=1, lease_seconds=60)  # type: ignore[arg-type]
    limits = Limits(requests_per_minute=10, tokens_per_minute=1000, max_concurrency=2)
    for _ in range(20):
        tenant, key = uuid.uuid4(), uuid.uuid4()
        await limiter.admit(
            [Scope("tenant", str(tenant), limits), Scope("key", f"{tenant}:{key}", limits)],
            tokens=5,
        )
        await limiter.admit([Scope("deployment", str(uuid.uuid4()), limits)], tokens=5)
    assert len(redis.calls) == 40
    for keys in redis.calls:
        assert len(keys) in {3, 6}
        assert len({_slot(k) for k in keys}) == 1, keys
