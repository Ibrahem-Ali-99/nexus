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
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

import anyio
from opentelemetry import trace

from nexus.auth.principal import Principal
from nexus.metering.cost import cost_usd, estimate_text_tokens, message_characters
from nexus.metering.ledger import DecisionRecord, UsageRecord
from nexus.pipeline import errors
from nexus.pipeline.drain import Drain
from nexus.pipeline.errors import GatewayError
from nexus.pipeline.request import ChatRequest, parse_chat_request, recordable_model
from nexus.policy.classification import effective_classification
from nexus.policy.constraints import Requirements
from nexus.policy.model import Deployment
from nexus.policy.routes_store import ActiveRoute
from nexus.policy.selection import IneligibleChoiceError, Selection, select_model, snapshot
from nexus.providers.egress import EgressDeniedError, EgressPermit
from nexus.providers.types import (
    ProviderAdapter,
    StreamChunk,
    UpstreamError,
    UpstreamErrorKind,
    UpstreamStream,
    Usage,
)
from nexus.telemetry import tracing
from nexus.telemetry.metrics import GatewayMetrics
from nexus.tiers import PrivacyTier

log = logging.getLogger("nexus.pipeline")


class DeploymentSource(Protocol):
    async def deployments(self, tenant_id: uuid.UUID) -> dict[str, Deployment]: ...


class RouteSource(Protocol):
    async def active(self, tenant_id: uuid.UUID) -> Mapping[str, ActiveRoute]: ...


class NoRoutes:
    """A route source without routes: every ``model`` is a concrete alias (static)."""

    async def active(self, tenant_id: uuid.UUID) -> Mapping[str, ActiveRoute]:
        return {}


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


@dataclass(frozen=True)
class CompletionResult:
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass(frozen=True)
class StreamResult:
    headers: dict[str, str]
    events: AsyncGenerator[StreamEvent, None]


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
    ) -> None:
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
        try:
            request = parse_chat_request(body)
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
            if routed.chosen is None:
                raise errors.no_eligible_model()
            deployment = deployments[routed.chosen]
            regions = _effective_regions(principal.allowed_regions, selection)
            permit = self._permit(deployment, classification, regions)
        except GatewayError as error:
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
        )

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
    async def complete(self, prepared: Prepared) -> CompletionResult:
        outcome = _Outcome()
        with tracing.tracer().start_as_current_span("nexus.chat") as span:
            outcome.span = span
            _span_request(span, prepared)
            began = time.perf_counter()
            try:
                completion = await self._adapter(prepared.deployment).complete(
                    prepared.permit, prepared.request.upstream_body
                )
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
            upstream = await self._adapter(prepared.deployment).open_stream(
                prepared.permit, prepared.request.upstream_body
            )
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
        return StreamResult(
            headers=_headers(prepared), events=self._relay(prepared, upstream, outcome)
        )

    async def _relay(  # noqa: PLR0912, PLR0915 (one linear relay loop reads best in one place)
        self, prepared: Prepared, upstream: UpstreamStream, outcome: _Outcome
    ) -> AsyncGenerator[StreamEvent, None]:
        reader = _UpstreamReader(upstream)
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
                        try:
                            async with asyncio.timeout(self._wait_timeout()):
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
