"""Chat-completion request lifecycle (ARCHITECTURE §4) as explicit stages.

parse → classify → registry → constraint filter (RT-3a) → routing strategy (RT-1) → egress
permit (TN-7) → upstream call → usage, cost, decision record, metrics.

The pipeline depends on the :class:`~nexus.routing.strategy.RoutingStrategy` protocol only, so
any strategy (static today; rule/cheapest/learned later) plugs in without gateway changes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, TypeVar

import anyio
from opentelemetry import trace

from nexus.auth.principal import Principal
from nexus.cache.exact import CachedResponse, ExactCache, cache_eligible
from nexus.metering.budget import (
    BudgetLedger,
    BudgetUnavailableError,
    Reservation,
    ReserveStatus,
    input_token_bound,
    worst_case_cost,
)
from nexus.metering.cost import cost_usd, estimate_text_tokens, message_characters
from nexus.metering.ledger import DecisionRecord, UsageRecord
from nexus.metering.limits import LimitKind, Limits, RateLimiter, Scope, Slot
from nexus.pipeline import errors
from nexus.pipeline.drain import Drain
from nexus.pipeline.errors import GatewayError
from nexus.pipeline.request import ChatRequest, parse_chat_request, recordable_model
from nexus.policy.classification import effective_classification
from nexus.policy.constraints import Requirements
from nexus.policy.model import Deployment
from nexus.policy.routes_store import ActiveRoute, Shadow
from nexus.policy.selection import (
    IneligibleChoiceError,
    Selection,
    select_model,
    shadow_decision,
    shadow_sampled,
    snapshot,
)
from nexus.providers.egress import EgressDeniedError, EgressPermit
from nexus.providers.types import (
    ProviderAdapter,
    StreamChunk,
    UpstreamError,
    UpstreamErrorKind,
    UpstreamStream,
    Usage,
)
from nexus.resilience.health import (
    Availability,
    BreakerState,
    HealthTracker,
    RetryBudget,
    RetryConfig,
    backoff_delay,
)
from nexus.store.db import StoreUnavailableError
from nexus.telemetry import tracing
from nexus.telemetry.metrics import GatewayMetrics
from nexus.tiers import PrivacyTier

log = logging.getLogger("nexus.pipeline")


class DeploymentSource(Protocol):
    async def deployments(self, tenant_id: uuid.UUID) -> dict[str, Deployment]: ...


class RouteSource(Protocol):
    async def active(self, tenant_id: uuid.UUID) -> Mapping[str, ActiveRoute]: ...

    def shadow_permit(self, tenant_id: uuid.UUID, shadow: Shadow) -> bool: ...


class NoRoutes:
    """A route source without routes: every ``model`` is a concrete alias (static)."""

    async def active(self, tenant_id: uuid.UUID) -> Mapping[str, ActiveRoute]:
        return {}

    def shadow_permit(self, tenant_id: uuid.UUID, shadow: Shadow) -> bool:
        return False


class UsageSink(Protocol):
    def submit(self, record: UsageRecord) -> None: ...


# Stream events; the API layer frames them as SSE.
@dataclass(frozen=True)
class Data:
    payload: bytes


@dataclass(frozen=True)
class Batch:
    """Several upstream payloads that arrived together, written to the client in one send."""

    payloads: tuple[bytes, ...]


@dataclass(frozen=True)
class Heartbeat:
    pass


@dataclass(frozen=True)
class Done:
    pass


StreamEvent = Data | Batch | Heartbeat | Done


@dataclass
class Prepared:
    request_id: uuid.UUID
    started: float  # perf_counter at request arrival
    ts: datetime
    principal: Principal
    request: ChatRequest
    deployment: Deployment
    permit: EgressPermit
    decision: DecisionRecord
    input_characters: int
    # M4: the eligible fallback chain (chosen first), what the egress permit re-checks for each
    # attempt, the reservation of the attempt in flight and the concurrency slot held.
    candidates: tuple[Deployment, ...] = ()
    classification: PrivacyTier = PrivacyTier.PUBLIC
    regions: tuple[str, ...] = ()
    input_bound: int = 0
    attempt: int = 0
    reservation: Reservation | None = None
    slot: Slot | None = None
    deployment_slot: Slot | None = None  # AC-2 per-deployment concurrency, held to the end
    cache_bypass: bool = False  # the client sent x-nexus-cache: bypass (CA-1)


_T = TypeVar("_T")


@dataclass
class _Chain:
    """State of one request's fallback chain."""

    deadline: float  # perf_counter time by which every attempt and wait must end
    last_upstream: UpstreamError | None = None
    last_gateway: GatewayError | None = None
    budget_refused: bool = False

    def remaining(self) -> float:
        return self.deadline - time.perf_counter()


@dataclass(frozen=True)
class _Value[V]:
    value: V


@dataclass(frozen=True)
class CompletionResult:
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass(frozen=True)
class StreamResult:
    headers: dict[str, str]
    events: RelayEvents


class RelayEvents:
    """The relay as an async iterator whose ``aclose()`` settles the request even when
    iteration never began. ``aclose()`` on an unstarted async generator skips its ``finally``,
    which would leave the reservation, the concurrency slot and the upstream connection held
    until their leases expire (for example when the client is gone before the response
    starts)."""

    def __init__(
        self,
        relay: AsyncGenerator[StreamEvent, None],
        abandon: Callable[[], Awaitable[None]],
    ) -> None:
        self._relay = relay
        self._abandon = abandon
        self._started = False
        self._closed = False

    def __aiter__(self) -> RelayEvents:
        return self

    async def __anext__(self) -> StreamEvent:
        self._started = True
        return await self._relay.__anext__()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._relay.aclose()
        if not self._started:
            await self._abandon()


@dataclass
class _Outcome:
    status: str = "ok"
    http_status: int = 200
    error_code: str | None = None
    usage: Usage | None = None
    ttft: float | None = None
    upstream_seconds: float = 0.0
    client_seconds: float = 0.0  # time blocked handing chunks to the client
    span: trace.Span | None = None  # the request's span; content-free (ADR-012)
    stream_span: bool = False  # True when _finish must end the span (streaming)


class ChatPipeline:
    def __init__(
        self,
        *,
        registry: DeploymentSource,
        routes: RouteSource,
        adapters: Mapping[str, ProviderAdapter],
        ledger: UsageSink,
        metrics: GatewayMetrics,
        drain: Drain,
        secret: Callable[[str], str | None],
        heartbeat_seconds: float,
        budget: BudgetLedger | None = None,
        limiter: RateLimiter | None = None,
        health: HealthTracker | None = None,
        retry: RetryConfig | None = None,
        output_cap: int = 4096,
        ttft_timeout_seconds: float = 60.0,
        total_timeout_seconds: float = 600.0,
        cache: ExactCache | None = None,
    ) -> None:
        self._cache = cache
        self._budget = budget
        self._limiter = limiter
        self._health = health or HealthTracker(
            on_transition=lambda name, state: metrics.breaker.labels(name, state.value).inc()
        )
        self._retry = retry or RetryConfig()
        self._retry_budget = RetryBudget(self._retry)
        self._output_cap = output_cap
        self._ttft_timeout = ttft_timeout_seconds
        self._total_timeout = total_timeout_seconds
        self._background: set[asyncio.Task[None]] = set()
        self._registry = registry
        self._routes = routes
        self._adapters = adapters
        self._ledger = ledger
        self._metrics = metrics
        self._drain = drain
        self._secret = secret
        self._heartbeat = heartbeat_seconds

    # Stage 1-6: everything before the upstream call ----------------------------------------
    async def prepare(
        self, principal: Principal, body: object, *, request_id: uuid.UUID, started: float
    ) -> Prepared:
        ts = datetime.now(UTC)
        model = body.get("model") if isinstance(body, dict) else None
        stream = bool(body.get("stream")) if isinstance(body, dict) else False
        decision: DecisionRecord | None = None
        slot: Slot | None = None
        try:
            request = parse_chat_request(body)
            slot = await self._admit(principal, request)
            classification = effective_classification(
                principal.classification_floor, request.requested_classification
            )
            deployments = await self._registry.deployments(principal.tenant_id)
            characters = message_characters(request.upstream_body.get("messages"))
            requirements = Requirements(
                classification=classification,
                allowed_regions=principal.allowed_regions,
                key_allowed_models=principal.allowed_models,
                capabilities=request.capabilities,
                estimated_input_tokens=estimate_text_tokens(characters),
                requested_output_tokens=request.requested_output_tokens,
                tenant_allowed_models=principal.tenant_allowed_models,
            )
            active = (await self._routes.active(principal.tenant_id)).get(request.model)
            if active is not None and request.model in deployments:
                # A concrete alias always wins over a same-named route (activation rejects this
                # shadowing; a later registry change can still introduce it).
                log.warning(
                    "route shadowed by a concrete alias", extra={"nexus": {"route": active.name}}
                )
                active = None
            selection = self._select(request.model, active, deployments, requirements)
            routed = selection.decision
            decision = _decision_record(
                selection,
                principal,
                request,
                snapshot(
                    requested=request.model,
                    route=selection.route,
                    route_definition=None if active is None else active.definition,
                    deployments=deployments,
                    requirements=requirements,
                ),
            )
            self._metrics.routing.labels(routed.strategy, routed.reason_code).inc()
            if active is not None and active.shadow is not None:
                shadow = self._shadow(
                    active.shadow,
                    tenant_id=principal.tenant_id,
                    request_id=request_id,
                    requested=request.model,
                    deployments=deployments,
                    requirements=requirements,
                    primary=selection,
                )
                if shadow is not None:
                    decision = replace(decision, shadow=shadow)
            if routed.chosen is None:
                raise errors.no_eligible_model()
            deployment = deployments[routed.chosen]
            regions = _effective_regions(principal.allowed_regions, selection)
            permit = self._permit(deployment, classification, regions)
            fallbacks = tuple(
                deployments[name]
                for name in routed.ranked
                if name != routed.chosen and name in deployments
            )
        except GatewayError as error:
            if slot is not None:
                self._spawn(self._release(slot))
            self._record_rejection(
                principal=principal,
                request_id=request_id,
                started=started,
                ts=ts,
                model=recordable_model(model),
                stream=stream,
                error=error,
                decision=decision,
            )
            raise
        except BaseException:
            # A store outage (mapped to 503 by the API) or a cancellation: never keep the slot.
            if slot is not None:
                self._spawn(self._release(slot))
            raise
        return Prepared(
            request_id=request_id,
            started=started,
            ts=ts,
            principal=principal,
            request=request,
            deployment=deployment,
            permit=permit,
            decision=decision,
            input_characters=characters,
            candidates=(deployment, *fallbacks),
            classification=classification,
            regions=regions,
            input_bound=input_token_bound(request.upstream_body),
            slot=slot,
        )

    def _shadow(
        self,
        shadow: Shadow,
        *,
        tenant_id: uuid.UUID,
        request_id: uuid.UUID,
        requested: str,
        deployments: Mapping[str, Deployment],
        requirements: Requirements,
        primary: Selection,
    ) -> dict[str, Any] | None:
        """The shadow policy's decision for a sampled request (M7). Pure computation, no
        provider call; any failure is counted and dropped, never affecting the request."""
        if not shadow_sampled(shadow.name, request_id, shadow.sample_rate):
            return None
        if not self._routes.shadow_permit(tenant_id, shadow):  # the strict cap (0009)
            self._metrics.shadow.labels("no_lease").inc()
            return None
        try:
            result = shadow_decision(
                name=shadow.name, policy=shadow.policy, requested=requested,
                deployments=deployments, requirements=requirements, primary=primary,
            )  # fmt: skip
        except Exception:  # a shadow must never fail the live request
            log.warning(
                "shadow evaluation failed", exc_info=True, extra={"nexus": {"shadow": shadow.name}}
            )
            self._metrics.shadow.labels("error").inc()
            return None
        outcome = (
            "no_eligible"
            if result["chosen"] is None
            else "agree"
            if result["agreement"]
            else "disagree"
        )
        self._metrics.shadow.labels(outcome).inc()
        return result

    @staticmethod
    def _select(
        requested: str,
        active: ActiveRoute | None,
        deployments: Mapping[str, Deployment],
        requirements: Requirements,
    ) -> Selection:
        if active is not None and active.policy is None:
            # The stored definition no longer parses: fail closed rather than guess a model.
            log.error("active route is unusable", extra={"nexus": {"route": active.name}})
            raise errors.service_unavailable()
        try:
            return select_model(
                requested=requested,
                route=None if active is None else active.policy,
                deployments=deployments,
                requirements=requirements,
            )
        except IneligibleChoiceError as error:
            # A strategy returned a model that failed a hard constraint: a bug. Fail closed.
            log.error("routing chose an ineligible model", extra={"nexus": {"model": str(error)}})
            raise errors.service_unavailable() from error

    # M4: admission, attempts, reservations ------------------------------------------------
    async def _admit(self, principal: Principal, request: ChatRequest) -> Slot | None:
        """Per-tenant and per-key rate/concurrency limits, before any expensive stage (AC-2)."""
        if self._limiter is None:
            return None
        tokens = estimate_text_tokens(message_characters(request.upstream_body.get("messages"))) + (
            request.requested_output_tokens or self._output_cap
        )
        tenant = str(principal.tenant_id)
        admission = await self._limiter.admit(
            [
                Scope("tenant", tenant, principal.tenant_limits),
                Scope("key", f"{tenant}:{principal.api_key_id}", principal.key_limits),
            ],
            tokens=tokens,
            strict=principal.strict_limits,
        )
        if not admission.allowed:
            self._metrics.limited.labels(admission.scope or "", str(admission.kind)).inc()
            if admission.kind is LimitKind.UNAVAILABLE:
                raise errors.service_unavailable()  # strict tenant, shared limiter down
            if admission.kind is LimitKind.TOO_LARGE:
                raise errors.request_exceeds_token_limit()  # waiting would never help
            raise errors.limit_exceeded(admission.retry_after)
        return admission.slot

    async def _release(self, slot: Slot | None) -> None:
        if self._limiter is not None and slot is not None:
            await self._limiter.release(slot)

    def _spawn(self, work: Awaitable[None]) -> asyncio.Task[None]:
        """Run bookkeeping that must outlive a cancelled request (settlement, slot release)."""

        async def run() -> None:
            await work

        task = asyncio.create_task(run())
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _close_request(
        self, reservation: Reservation | None, cost: Decimal, *slots: Slot | None
    ) -> None:
        try:
            await self._settle(reservation, cost)
        finally:
            for slot in slots:
                await self._release(slot)

    async def _admit_deployment(
        self, prepared: Prepared, deployment: Deployment
    ) -> tuple[bool, Slot | None]:
        """AC-2 per-deployment capacity, shared by every tenant and replica. A deployment at
        capacity is skipped like one with exhausted quota: the next eligible candidate is
        tried, and only the request's own constraints decide what is eligible."""
        if self._limiter is None or (
            deployment.max_concurrency is None and deployment.tokens_per_minute is None
        ):
            return True, None
        choices = prepared.request.upstream_body.get("n")
        n = choices if isinstance(choices, int) and choices > 1 else 1
        tokens = estimate_text_tokens(prepared.input_characters) + n * self._output_tokens(
            prepared, deployment
        )
        limits = Limits(None, deployment.tokens_per_minute, deployment.max_concurrency)
        admission = await self._limiter.admit(
            [Scope("deployment", str(deployment.id), limits)], tokens=tokens
        )
        if not admission.allowed:
            self._metrics.limited.labels("deployment", str(admission.kind)).inc()
            return False, None
        return True, admission.slot

    async def aclose(self) -> None:
        """Wait for pending settlements and releases (graceful shutdown)."""
        while self._background:
            # Take the batch out first: awaiting finished tasks does not yield to the loop, so
            # their done-callbacks would never get to empty the set.
            pending = list(self._background)
            self._background.difference_update(pending)
            await asyncio.gather(*pending, return_exceptions=True)

    def _upstream_body(self, prepared: Prepared, deployment: Deployment) -> dict[str, Any]:
        """The client's body with the output cap injected when the client gave none, so the
        reserved worst case bounds the billed output (ADR-017)."""
        body = prepared.request.upstream_body
        if prepared.request.requested_output_tokens:
            return body
        return body | {"max_tokens": self._output_tokens(prepared, deployment)}

    def _output_tokens(self, prepared: Prepared, deployment: Deployment) -> int:
        """The per-choice output cap (what is sent upstream as ``max_tokens``)."""
        requested = prepared.request.requested_output_tokens
        return requested or min(self._output_cap, deployment.max_output_tokens)

    async def _reserve(self, prepared: Prepared, deployment: Deployment) -> Reservation | None:
        if self._budget is None:
            return None
        if deployment.price is None:
            # The constraint filter excludes unpriced deployments; reaching here is a defect,
            # and an attempt that cannot be priced cannot be reserved. Fail closed.
            raise errors.service_unavailable()
        choices = prepared.request.upstream_body.get("n")
        amount = worst_case_cost(
            deployment.price,
            input_tokens=prepared.input_bound,
            output_tokens=self._output_tokens(prepared, deployment)
            * (choices if isinstance(choices, int) and choices > 1 else 1),
        )
        budget = self._budget
        work = asyncio.ensure_future(
            budget.reserve(
                prepared.principal.tenant_id,
                prepared.request_id,
                prepared.attempt,
                deployment.id,
                amount,
                project_id=prepared.principal.project_id,
                api_key_id=prepared.principal.api_key_id,
            )
        )
        try:
            # Shielded: a client that disconnects mid-reservation must not leave a committed
            # reservation that nothing settles until its lease expires.
            reservation = await asyncio.shield(work)
        except asyncio.CancelledError:
            self._spawn(self._settle_when_reserved(work))
            raise
        except BudgetUnavailableError as error:
            # Hard budgets fail closed when the ledger is unreachable (RL-6, AC-3).
            self._metrics.budget.labels("unavailable").inc()
            raise errors.service_unavailable() from error
        self._metrics.budget.labels(reservation.status.value).inc()
        if reservation.soft_alert:
            log.warning(
                "soft budget alert",
                extra={"nexus": {"tenant_id": str(prepared.principal.tenant_id)}},
            )
        return reservation

    async def _settle_when_reserved(self, work: asyncio.Future[Reservation]) -> None:
        with contextlib.suppress(Exception):
            await self._settle(await work, Decimal(0))  # nothing was sent upstream

    async def _settle(self, reservation: Reservation | None, actual: Decimal) -> None:
        if self._budget is None or reservation is None:
            return
        if reservation.status is not ReserveStatus.RESERVED:
            return
        try:
            await self._budget.settle(reservation, actual)
        except StoreUnavailableError:
            # The reservation row is durable; the sweeper settles it after its lease (AC-3).
            self._metrics.budget.labels("settle_deferred").inc()
            log.warning(
                "budget settlement deferred to the sweeper",
                extra={"nexus": {"request_id": str(reservation.request_id)}},
            )

    async def _attempts(
        self,
        prepared: Prepared,
        call: Callable[[Deployment, EgressPermit, dict[str, Any]], Awaitable[_T]],
        *,
        timeout: float,
    ) -> _T:
        """Run the fallback chain before the first byte reaches the client (RL-1, RL-2, RL-3).

        Every candidate already passed the hard-constraint filter for this request; each attempt
        re-checks the egress permit and takes its own budget reservation, so retries and
        fallbacks never relax a constraint or run unreserved. Nothing here runs after the
        response has started: streams are retried only up to the upstream's response head.
        ``timeout`` caps each attempt; all attempts and waits together end by the request's
        total deadline (RL-4).
        """
        chain = _Chain(deadline=prepared.started + self._total_timeout)
        self._retry_budget.deposit()
        for position, deployment in enumerate(prepared.candidates):
            if prepared.attempt >= self._retry.max_attempts or chain.remaining() <= 0:
                break
            outcome = await self._try_deployment(
                prepared,
                call=call,
                deployment=deployment,
                position=position,
                chain=chain,
                timeout=timeout,
            )
            if outcome is not None:
                return outcome.value
        if chain.last_upstream is not None:
            raise chain.last_upstream
        if chain.budget_refused:
            raise errors.budget_exceeded()
        if chain.last_gateway is not None:
            raise chain.last_gateway
        raise errors.upstream_unavailable()  # every candidate is transiently excluded

    async def _try_deployment(  # noqa: PLR0912, PLR0915 (one deployment's retry loop)
        self,
        prepared: Prepared,
        *,
        call: Callable[[Deployment, EgressPermit, dict[str, Any]], Awaitable[_T]],
        deployment: Deployment,
        position: int,
        chain: _Chain,
        timeout: float,
    ) -> _Value[_T] | None:
        """Attempts on one deployment. Returns the result, or None to move on to the next."""
        config, alias, record = self._retry, deployment.alias, prepared.decision.attempts
        availability = self._health.availability(alias)  # may claim the half-open probe
        if availability is not Availability.AVAILABLE:
            record.append({"model": alias, "outcome": availability.value})
            return None
        verdict = False  # True once the breaker has been told how this deployment did
        held: Slot | None = None  # this deployment's capacity slot until it succeeds
        try:
            try:
                permit = (
                    prepared.permit
                    if position == 0
                    else self._permit(deployment, prepared.classification, prepared.regions)
                )
            except GatewayError as error:
                record.append({"model": alias, "outcome": "unavailable"})
                chain.last_gateway = error
                return None
            admitted, held = await self._admit_deployment(prepared, deployment)
            if not admitted:
                record.append({"model": alias, "outcome": "deployment_limited"})
                return None
            body = self._upstream_body(prepared, deployment)
            tries = 0
            while True:
                prepared.attempt += 1
                reservation = await self._reserve(prepared, deployment)
                if reservation is not None and reservation.status is ReserveStatus.EXCEEDED:
                    # AC-4: a candidate whose worst case exceeds the headroom is skipped; no row
                    # was written, so the attempt number is reused and does not count.
                    prepared.attempt -= 1
                    record.append({"model": alias, "outcome": "budget_exceeded"})
                    chain.budget_refused = True
                    return None
                prepared.deployment, prepared.permit = deployment, permit
                prepared.reservation = reservation
                try:
                    async with asyncio.timeout(min(timeout, max(chain.remaining(), 0.0))):
                        result = await call(deployment, permit, body)
                except TimeoutError:
                    failure = UpstreamError(UpstreamErrorKind.TIMEOUT)
                except UpstreamError as raised:
                    failure = raised
                except asyncio.CancelledError:
                    # Settled in _finish (the caller records the cancel).
                    record.append({"model": alias, "outcome": "cancelled"})
                    raise
                else:
                    self._health.record_success(alias)
                    verdict = True
                    record.append({"model": alias, "outcome": "ok"})
                    if position or tries:
                        self._metrics.recovered.labels("fallback" if position else "retry").inc()
                    prepared.deployment_slot, held = held, None
                    return _Value(result)
                # No response reached the client. Providers do not bill failure responses; a
                # timeout may have been billed, so it keeps its reserved amount (conservative).
                # The settlement runs to completion even if the client goes away meanwhile.
                prepared.reservation = None
                timed_out = failure.kind is UpstreamErrorKind.TIMEOUT
                actual = reservation.amount if reservation and timed_out else Decimal(0)
                await asyncio.shield(self._spawn(self._settle(reservation, actual)))
                record.append(
                    {"model": alias, "outcome": failure.kind.value, "status": failure.status}
                )
                self._metrics.attempts.labels(alias, failure.kind.value).inc()
                chain.last_upstream = failure
                if failure.kind is UpstreamErrorKind.REJECTED:
                    raise failure  # the upstream refused this request itself: so would others
                if failure.kind is UpstreamErrorKind.RATE_LIMITED:
                    self._health.record_quota_exhausted(alias, failure.retry_after)
                else:
                    self._health.record_failure(alias)
                verdict = True
                tries += 1
                wait = backoff_delay(tries - 1, config)
                retriable = failure.kind in {
                    UpstreamErrorKind.UNAVAILABLE,
                    UpstreamErrorKind.TIMEOUT,
                }
                if (
                    failure.kind is UpstreamErrorKind.RATE_LIMITED
                    and failure.retry_after is not None
                    and failure.retry_after <= config.max_retry_after_seconds
                ):
                    retriable, wait = True, failure.retry_after
                if (
                    not retriable
                    or tries >= config.attempts_per_deployment
                    or prepared.attempt >= config.max_attempts
                    or wait >= chain.remaining()
                    or self._health.state(alias) is not BreakerState.CLOSED
                    or not self._retry_budget.try_spend()
                ):
                    return None
                self._metrics.retries.labels(alias).inc()
                await asyncio.sleep(wait)  # a short retry-after has expired by now
                verdict = False
        finally:
            if held is not None:  # moving on (or cancelled): free this deployment's slot
                self._spawn(self._release(held))
            if not verdict:
                # Budget refusal, permit refusal, ledger outage, cancellation or a defect:
                # no verdict for the breaker, so a claimed half-open probe must be freed.
                self._health.release_probe(alias)

    def _permit(
        self, deployment: Deployment, classification: PrivacyTier, allowed_regions: tuple[str, ...]
    ) -> EgressPermit:
        api_key = None
        if deployment.api_key_env:
            api_key = self._secret(deployment.api_key_env)
            if not api_key:
                log.error(
                    "deployment credential is not configured",
                    extra={"nexus": {"deployment": deployment.alias}},
                )
                raise errors.upstream_unavailable()
        try:
            return EgressPermit(
                endpoint=deployment.endpoint,
                upstream_model=deployment.upstream_model,
                deployment_tier=deployment.privacy_tier,
                deployment_region=deployment.region,
                classification=classification,
                allowed_regions=allowed_regions,
                allow_private_network=deployment.allow_private_network,
                api_key=api_key,
            )
        except EgressDeniedError as error:
            # The constraint filter already excluded such deployments; reaching this means a
            # bug or a misconfigured endpoint. Fail closed.
            log.error("egress permit refused", extra={"nexus": {"deployment": deployment.alias}})
            raise errors.service_unavailable() from error

    def _adapter(self, deployment: Deployment) -> ProviderAdapter:
        adapter = self._adapters.get(deployment.provider)
        if adapter is None:
            log.error("no adapter for provider", extra={"nexus": {"provider": deployment.provider}})
            raise errors.upstream_unavailable()
        return adapter

    # Stage 7a: non-streaming ---------------------------------------------------------------
    async def _cache_lookup(self, prepared: Prepared) -> tuple[str | None, CompletionResult | None]:
        """CA-1: the cache key and, on a hit whose producing deployment is still eligible for
        this request (every constraint re-checked: it must be in the current candidate list),
        the replayed result. Never raises: the cache is an optimisation."""
        request = prepared.request
        if self._cache is None or not cache_eligible(
            request.upstream_body, stream=request.stream, bypass=prepared.cache_bypass
        ):
            return None, None
        principal = prepared.principal
        key = await self._cache.key(
            tenant_id=principal.tenant_id,
            project_id=principal.project_id,
            classification=str(prepared.classification),
            requested=request.model,
            body=request.upstream_body,
        )
        if key is None:
            return None, None
        entry = await self._cache.get(principal.tenant_id, key)
        if entry is None:
            return key, None
        eligible = {d.alias: d for d in prepared.candidates or (prepared.deployment,)}
        producer = eligible.get(entry.deployment)
        if producer is None or str(producer.privacy_tier) != entry.tier:
            self._metrics.cache.labels("stale").inc()
            return key, None
        self._metrics.cache.labels("hit").inc()
        prepared.deployment = producer
        prepared.decision.attempts.append({"model": producer.alias, "outcome": "cache_hit"})
        outcome = _Outcome()
        outcome.usage = Usage(0, 0)  # nothing was sent upstream: no tokens billed
        outcome.ttft = time.perf_counter() - prepared.started
        self._finish(prepared, outcome)
        headers = _headers(prepared) | {"x-nexus-cost-usd": f"{0:.9f}", "x-nexus-cache": "hit"}
        return key, CompletionResult(body=entry.body, headers=headers)

    async def complete(self, prepared: Prepared) -> CompletionResult:
        cache_key, cached = await self._cache_lookup(prepared)
        if cached is not None:
            return cached
        outcome = _Outcome()
        with tracing.tracer().start_as_current_span("nexus.chat") as span:
            outcome.span = span
            _span_request(span, prepared)
            began = time.perf_counter()
            try:
                completion = await self._attempts(
                    prepared,
                    lambda d, p, b: self._adapter(d).complete(p, b),
                    timeout=self._total_timeout,
                )
                _span_request(span, prepared)  # the deployment that answered
            except UpstreamError as error:
                outcome.upstream_seconds = time.perf_counter() - began
                mapped = _map_upstream(error)
                outcome.status, outcome.http_status, outcome.error_code = (
                    "upstream_error",
                    mapped.status,
                    mapped.code,
                )
                outcome.usage = Usage(0, 0, estimated=True)
                self._finish(prepared, outcome)
                raise mapped from error
            except GatewayError as error:
                outcome.status, outcome.http_status, outcome.error_code = (
                    "rejected",
                    error.status,
                    error.code,
                )
                self._finish(prepared, outcome)
                raise
            except asyncio.CancelledError:
                outcome.upstream_seconds = time.perf_counter() - began
                outcome.status, outcome.http_status, outcome.error_code = (
                    "cancelled",
                    499,
                    "client_disconnected",
                )
                outcome.usage = Usage(
                    estimate_text_tokens(prepared.input_characters), 0, estimated=True
                )
                self._finish(prepared, outcome)
                raise
            outcome.upstream_seconds = time.perf_counter() - began
            outcome.usage = completion.usage or _estimate_completion(prepared, completion.body)
            outcome.ttft = time.perf_counter() - prepared.started
            cost = self._finish(prepared, outcome)
        headers = _headers(prepared) | {"x-nexus-cost-usd": f"{cost:.9f}"}
        if cache_key is not None and self._cache is not None and completion.usage is not None:
            headers["x-nexus-cache"] = "miss"
            choice = (completion.body.get("choices") or [{}])[0]
            # A reply cut by the request's own max_tokens (part of the key) is that request's
            # exact answer; one cut by a deployment's limit is not. Filtered or tool-call
            # output is never cached.
            capped = prepared.request.requested_output_tokens > 0
            finish = choice.get("finish_reason")
            if finish == "stop" or (finish == "length" and capped):
                deployment = prepared.deployment
                entry = CachedResponse(
                    body=completion.body, deployment=deployment.alias,
                    tier=str(deployment.privacy_tier), region=deployment.region,
                    input_tokens=completion.usage.input_tokens,
                    output_tokens=completion.usage.output_tokens,
                )  # fmt: skip
                self._spawn(
                    self._cache.put(
                        prepared.principal.tenant_id, cache_key, entry, retention_days=None
                    )
                )
        return CompletionResult(body=completion.body, headers=headers)

    # Stage 7b: streaming -------------------------------------------------------------------
    async def open_stream(self, prepared: Prepared) -> StreamResult:
        """Open the upstream stream; errors before the first byte become HTTP errors.

        The span starts here and ends when the relay finishes (``_finish``), so it covers the
        whole stream although the relay runs after this method has returned.
        """
        outcome = _Outcome(stream_span=True)
        outcome.span = tracing.tracer().start_span("nexus.chat")
        _span_request(outcome.span, prepared)
        began = time.perf_counter()
        try:
            upstream = await self._attempts(
                prepared,
                lambda d, p, b: self._adapter(d).open_stream(p, b),
                timeout=self._ttft_timeout,
            )
            _span_request(outcome.span, prepared)
        except UpstreamError as error:
            outcome.upstream_seconds = time.perf_counter() - began
            mapped = _map_upstream(error)
            outcome.status, outcome.http_status, outcome.error_code = (
                "upstream_error",
                mapped.status,
                mapped.code,
            )
            outcome.usage = Usage(0, 0, estimated=True)
            self._finish(prepared, outcome)
            raise mapped from error
        except GatewayError as error:
            outcome.status, outcome.http_status, outcome.error_code = (
                "rejected",
                error.status,
                error.code,
            )
            self._finish(prepared, outcome)
            raise
        except asyncio.CancelledError:
            outcome.status, outcome.http_status, outcome.error_code = (
                "cancelled",
                499,
                "client_disconnected",
            )
            outcome.usage = Usage(
                estimate_text_tokens(prepared.input_characters), 0, estimated=True
            )
            self._finish(prepared, outcome)
            raise
        outcome.upstream_seconds = time.perf_counter() - began

        async def abandon() -> None:  # the relay never started: close and settle here
            with anyio.CancelScope(shield=True):
                await upstream.aclose()
            outcome.status, outcome.http_status, outcome.error_code = (
                "cancelled",
                499,
                "client_disconnected",
            )
            outcome.usage = Usage(
                estimate_text_tokens(prepared.input_characters), 0, estimated=True
            )
            self._finish(prepared, outcome)

        return StreamResult(
            headers=_headers(prepared),
            events=RelayEvents(self._relay(prepared, upstream, outcome), abandon),
        )

    async def _relay(  # noqa: PLR0912, PLR0915 (one linear relay loop reads best in one place)
        self, prepared: Prepared, upstream: UpstreamStream, outcome: _Outcome
    ) -> AsyncGenerator[StreamEvent, None]:
        reader = _UpstreamReader(upstream)
        deadline = prepared.started + self._total_timeout  # RL-4: total time, mid-stream too
        content_chunks = 0
        finished = False
        wants_usage = prepared.request.client_wants_usage
        try:
            while True:
                began = time.perf_counter()
                items: list[StreamChunk | _Ended] = []
                if reader.queue.empty():
                    # Every wait for the upstream is bounded: while it is silent (before the
                    # first token, or mid-stream while a model reasons) heartbeat comments keep
                    # proxies from timing out the connection (GW-10), and a shutdown deadline is
                    # noticed on time rather than at the next chunk (RL-7).
                    while True:
                        remaining = deadline - time.perf_counter()
                        if remaining <= 0:
                            raise UpstreamError(UpstreamErrorKind.TIMEOUT)
                        try:
                            async with asyncio.timeout(min(self._wait_timeout(), remaining)):
                                items.append(await reader.queue.get())
                            break
                        except TimeoutError:
                            outcome.upstream_seconds += time.perf_counter() - began
                            if self._drain.expired():
                                raise _DrainTimeoutError from None
                            yield Heartbeat()
                            began = time.perf_counter()
                # Everything already received goes out in one write: one event-loop round trip
                # and one socket send per batch instead of per chunk.
                while not reader.queue.empty():
                    items.append(reader.queue.get_nowait())
                now = time.perf_counter()
                outcome.upstream_seconds += now - began
                payloads: list[bytes] = []
                ended: _Ended | None = None
                for item in items:
                    if isinstance(item, _Ended):
                        ended = item
                        break
                    if item.usage is not None:
                        outcome.usage = item.usage
                    if item.has_content:
                        content_chunks += 1
                    if outcome.ttft is None and (item.has_content or not item.is_usage_only):
                        outcome.ttft = now - prepared.started
                        self._metrics.ttft.labels(prepared.deployment.alias).observe(outcome.ttft)
                    payload = item.raw
                    if item.usage is not None and not wants_usage:
                        if item.is_usage_only:
                            continue  # GW-9: requested upstream for metering, not for the client
                        payload = _without_usage(payload)
                    payloads.append(payload)
                if payloads:
                    handed = time.perf_counter()
                    yield Batch(tuple(payloads))
                    outcome.client_seconds += time.perf_counter() - handed
                if ended is not None:
                    if ended.error is not None:
                        raise ended.error
                    break
                if self._drain.expired():
                    raise _DrainTimeoutError
            finished = True
            yield Done()
        except UpstreamError as error:
            # RL-5: after the first byte there is no retry or fallback; the client gets a
            # structured error event and is billed for what was produced (GW-9).
            if error.kind is not UpstreamErrorKind.RATE_LIMITED:
                self._health.record_failure(prepared.deployment.alias)
            self._metrics.attempts.labels(
                prepared.deployment.alias, "stream_" + error.kind.value
            ).inc()
            outcome.status, outcome.http_status = "upstream_error", 200
            outcome.error_code = "upstream_stream_failed"
            yield Data(_stream_error("upstream_stream_failed", error.kind))
            yield Done()
        except _DrainTimeoutError:
            outcome.status, outcome.http_status, outcome.error_code = (
                "upstream_error",
                200,
                "server_shutting_down",
            )
            yield Data(_stream_error("server_shutting_down", None))
            yield Done()
        except Exception:  # a defect, not a client disconnect: record it and end the stream
            log.exception("stream relay failed")
            outcome.status, outcome.http_status, outcome.error_code = (
                "upstream_error",
                200,
                "internal_error",
            )
            yield Data(_stream_error("internal_error", None))
            yield Done()
        finally:
            with anyio.CancelScope(shield=True):
                await reader.close()
            if not finished and outcome.status == "ok":
                outcome.status, outcome.http_status, outcome.error_code = (
                    "cancelled",
                    499,
                    "client_disconnected",
                )
            if outcome.usage is None:  # no provider usage (cancel, failure, or not sent)
                outcome.usage = Usage(
                    estimate_text_tokens(prepared.input_characters),
                    content_chunks,
                    estimated=True,
                )
            self._finish(prepared, outcome)

    def _wait_timeout(self) -> float:
        remaining = self._drain.remaining()
        if remaining is None:
            return self._heartbeat
        return max(min(self._heartbeat, remaining), 0.0)

    # Accounting ----------------------------------------------------------------------------
    def _finish(self, prepared: Prepared, outcome: _Outcome) -> Decimal:
        usage = outcome.usage or Usage(0, 0, estimated=True)
        price = prepared.deployment.price
        cost = (
            cost_usd(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                input_per_mtok=price.input_per_mtok,
                output_per_mtok=price.output_per_mtok,
                reasoning_per_mtok=price.reasoning_per_mtok,
            )
            if price is not None
            else Decimal(0)
        )
        reservation, prepared.reservation = prepared.reservation, None
        slot, prepared.slot = prepared.slot, None
        deployment_slot, prepared.deployment_slot = prepared.deployment_slot, None
        if reservation is not None or slot is not None or deployment_slot is not None:
            # Without provider usage (cancel, mid-stream failure) the provider may still bill
            # the whole completion, so the budget is charged the reserved worst case; the usage
            # record keeps the GW-9 estimate (ADR-022).
            charge = cost
            if reservation is not None and usage.estimated:
                charge = max(cost, reservation.amount)
            elif reservation is not None and cost > reservation.amount:
                # The provider billed more than the worst case the gateway sent it (it ignored
                # max_tokens, or its usage disagrees with the price sheet). The full cost is
                # still settled as spend, so the next reservation sees it (ADR-022 addendum).
                self._metrics.budget.labels("overrun").inc()
                log.warning(
                    "provider usage exceeded the reserved worst case",
                    extra={"nexus": {"request_id": str(prepared.request_id),
                                     "model": prepared.deployment.alias,
                                     "excess_usd": str(cost - reservation.amount)}},
                )  # fmt: skip
            self._spawn(self._close_request(reservation, charge, slot, deployment_slot))
        latency = time.perf_counter() - prepared.started
        overhead = max(latency - outcome.upstream_seconds - outcome.client_seconds, 0.0)
        alias = prepared.deployment.alias
        stream = "true" if prepared.request.stream else "false"
        self._metrics.requests.labels(alias, outcome.status, stream).inc()
        self._metrics.latency.labels(stream).observe(latency)
        self._metrics.overhead.labels(stream).observe(overhead)
        self._metrics.tokens.labels(alias, "input").inc(usage.input_tokens)
        self._metrics.tokens.labels(alias, "output").inc(usage.output_tokens)
        self._metrics.cost.labels(alias).inc(float(cost))
        principal = prepared.principal
        self._ledger.submit(
            UsageRecord(
                id=prepared.request_id,
                ts=prepared.ts,
                tenant_id=principal.tenant_id,
                project_id=principal.project_id,
                api_key_id=principal.api_key_id,
                model_alias=alias,
                deployment_id=prepared.deployment.id,
                stream=prepared.request.stream,
                status=outcome.status,
                http_status=outcome.http_status,
                error_code=outcome.error_code,
                in_tokens=usage.input_tokens,
                out_tokens=usage.output_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                usage_estimated=usage.estimated,
                cost_usd=cost,
                ttft_ms=None if outcome.ttft is None else outcome.ttft * 1000,
                latency_ms=latency * 1000,
                upstream_ms=outcome.upstream_seconds * 1000,
                trace_id=_trace_id(outcome.span),
                decision=prepared.decision,
            )
        )
        log.info(
            "request",
            extra={
                "nexus": {
                    "request_id": str(prepared.request_id),
                    "tenant_id": str(principal.tenant_id),
                    "model": alias,
                    "stream": prepared.request.stream,
                    "status": outcome.status,
                    "http_status": outcome.http_status,
                    "error_code": outcome.error_code,
                    "latency_ms": round(latency * 1000, 3),
                    "overhead_ms": round(overhead * 1000, 3),
                }
            },
        )
        _close_span(outcome, usage)
        return cost

    def _record_rejection(
        self,
        *,
        principal: Principal,
        request_id: uuid.UUID,
        started: float,
        ts: datetime,
        model: str,
        stream: bool,
        error: GatewayError,
        decision: DecisionRecord | None,
    ) -> None:
        latency = time.perf_counter() - started
        self._metrics.requests.labels("", "rejected", "true" if stream else "false").inc()
        self._ledger.submit(
            UsageRecord(
                id=request_id,
                ts=ts,
                tenant_id=principal.tenant_id,
                project_id=principal.project_id,
                api_key_id=principal.api_key_id,
                model_alias=model,
                deployment_id=None,
                stream=stream,
                status="rejected",
                http_status=error.status,
                error_code=error.code,
                in_tokens=0,
                out_tokens=0,
                reasoning_tokens=None,
                usage_estimated=False,
                cost_usd=Decimal(0),
                ttft_ms=None,
                latency_ms=latency * 1000,
                upstream_ms=None,
                trace_id=_trace_id(trace.get_current_span()),
                decision=decision,
            )
        )


@dataclass(frozen=True)
class _Ended:
    """The upstream finished (``error`` is None) or failed."""

    error: Exception | None


class _UpstreamReader:
    """Pumps upstream chunks into a bounded queue from one task per stream.

    The relay can then forward every chunk that has already arrived in a single write, and wait
    with a timeout (heartbeats, drain) without creating a task per chunk. The bound gives
    backpressure: a slow client stops the reader, which stops reading the upstream socket.
    The pump never raises: failures travel through the queue, so none goes unretrieved.
    """

    def __init__(self, upstream: UpstreamStream, *, max_buffered: int = 64) -> None:
        self.queue: asyncio.Queue[StreamChunk | _Ended] = asyncio.Queue(maxsize=max_buffered)
        self._upstream = upstream
        self._iterator = upstream.__aiter__()
        self._task = asyncio.create_task(self._pump(), name="nexus-upstream-reader")

    async def _pump(self) -> None:
        try:
            async for chunk in self._iterator:
                await self.queue.put(chunk)
        except UpstreamError as error:
            await self.queue.put(_Ended(error))
        except Exception as error:  # a defect: the relay reports it as internal_error
            await self.queue.put(_Ended(error))
        else:
            await self.queue.put(_Ended(None))

    async def close(self) -> None:
        """Stop reading and release the upstream connection; closing cancels it (GW-8)."""
        if not self._task.done():
            self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        closer = getattr(self._iterator, "aclose", None)
        if closer is not None:
            # Already closed, or failed while closing: the response is closed below regardless.
            with contextlib.suppress(RuntimeError, UpstreamError):
                await closer()
        await self._upstream.aclose()


class _DrainTimeoutError(Exception):
    """The shutdown grace period ended while the stream was still running."""


def _decision_record(
    selection: Selection,
    principal: Principal,
    request: ChatRequest,
    inputs: dict[str, Any],
) -> DecisionRecord:
    routed = selection.decision
    candidates: list[dict[str, Any]] = []
    for name in selection.considered:
        status = selection.excluded.get(name, "eligible")
        entry: dict[str, Any] = {"model": name, "status": status}
        if status == "eligible":
            entry["rank"] = routed.ranked.index(name) + 1 if name in routed.ranked else None
        candidates.append(entry)
    top = [{"model": name, "status": "eligible"} for name in routed.ranked[:5]]
    if request.model in selection.excluded:  # why the requested alias was not usable
        top.append({"model": request.model, "status": selection.excluded[request.model]})
    route = selection.route
    return DecisionRecord(
        strategy=routed.strategy,
        policy_version=routed.policy_version,
        chosen=routed.chosen,
        reason_code=routed.reason_code,
        classification_inputs={
            "floor": str(principal.classification_floor),
            "requested": str(request.requested_classification or ""),
            "effective": str(selection.requirements.classification),
        },
        top_candidates=top,
        route=None if route is None else route.name,
        route_version=None if route is None else route.version,
        candidates=candidates,
        inputs=inputs,
    )


def _effective_regions(tenant: tuple[str, ...], selection: Selection) -> tuple[str, ...]:
    """The regions the egress permit re-checks: the tenant's, narrowed by the route's.

    An empty tuple means "unrestricted", so an empty intersection of two non-empty lists must
    never be passed on; it cannot occur for a chosen model (the filter checked both), and if it
    does the request fails closed.
    """
    route = selection.requirements.route_regions
    if not route:
        return tenant
    if not tenant:
        return route
    narrowed = tuple(r for r in tenant if r in route)
    if not narrowed:
        raise errors.no_eligible_model()
    return narrowed


def _headers(prepared: Prepared) -> dict[str, str]:
    return {
        "x-nexus-request-id": str(prepared.request_id),
        "x-nexus-model": prepared.deployment.alias,
        "x-nexus-route-reason": prepared.decision.reason_code,
        "x-nexus-policy-version": prepared.decision.policy_version,
    }


def _map_upstream(error: UpstreamError) -> GatewayError:
    if error.kind is UpstreamErrorKind.RATE_LIMITED:
        return errors.rate_limited(error.retry_after)
    if error.kind in {UpstreamErrorKind.UNAVAILABLE, UpstreamErrorKind.TIMEOUT}:
        return errors.upstream_unavailable(error.retry_after)
    if error.kind is UpstreamErrorKind.REJECTED:
        return errors.upstream_rejected()
    if error.kind is UpstreamErrorKind.MISCONFIGURED:
        log.error(
            "upstream refused the gateway's credential or model; check the deployment",
            extra={"nexus": {"upstream_status": error.status}},
        )
    return errors.bad_upstream_response()


def _stream_error(code: str, kind: UpstreamErrorKind | None) -> bytes:
    message = {
        "server_shutting_down": "The gateway is shutting down.",
        "internal_error": "The gateway failed while relaying the stream.",
    }.get(code, "The upstream stream failed.")
    body: dict[str, dict[str, str | None]] = {
        "error": {
            "type": "server_error",
            "code": code,
            "message": message,
            "param": None,
        }
    }
    if kind is not None:
        body["error"]["upstream_kind"] = kind.value
    return json.dumps(body, separators=(",", ":")).encode()


def _without_usage(raw: bytes) -> bytes:
    payload = json.loads(raw)
    payload.pop("usage", None)
    return json.dumps(payload, separators=(",", ":")).encode()


def _estimate_completion(prepared: Prepared, body: Mapping[str, Any]) -> Usage:
    characters = 0
    for choice in body.get("choices") or []:
        message = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            characters += len(message["content"])
    return Usage(
        estimate_text_tokens(prepared.input_characters),
        estimate_text_tokens(characters),
        estimated=True,
    )


def _span_request(span: trace.Span, prepared: Prepared) -> None:
    span.set_attribute(tracing.GEN_AI_OPERATION, "chat")
    span.set_attribute(tracing.GEN_AI_PROVIDER, prepared.deployment.provider)
    span.set_attribute(tracing.GEN_AI_REQUEST_MODEL, prepared.request.model)
    span.set_attribute(tracing.GEN_AI_RESPONSE_MODEL, prepared.deployment.alias)
    span.set_attribute("nexus.request_id", str(prepared.request_id))


def _trace_id(span: trace.Span | None) -> str | None:
    if span is None:
        return None
    context = span.get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def _close_span(outcome: _Outcome, usage: Usage) -> None:
    """Annotate the request span with outcome metadata only (never content, ADR-012).

    A span opened with ``start_span`` (streaming) is ended here; the non-streaming span is
    ended by its ``with`` block.
    """
    span = outcome.span
    if span is None:
        return
    span.set_attribute(tracing.GEN_AI_INPUT_TOKENS, usage.input_tokens)
    span.set_attribute(tracing.GEN_AI_OUTPUT_TOKENS, usage.output_tokens)
    span.set_attribute("nexus.status", outcome.status)
    span.set_attribute("http.response.status_code", outcome.http_status)
    span.set_attribute("nexus.usage_estimated", usage.estimated)
    if outcome.ttft is not None:
        span.set_attribute("nexus.ttft_ms", round(outcome.ttft * 1000, 3))
    if outcome.error_code is not None:
        span.set_attribute("error.type", outcome.error_code)
        span.set_status(trace.StatusCode.ERROR)
    if outcome.stream_span:
        span.end()
