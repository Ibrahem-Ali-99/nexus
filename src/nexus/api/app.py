"""HTTP surfaces: the OpenAI-compatible data plane and the admin API on a separate port.

The data plane handles bodies itself (size limit, JSON parsing, validation in the pipeline)
rather than through response/request models, to keep per-request overhead low and to return
OpenAI-style errors for every failure.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from nexus.api.sse import ClientDisconnectedError, SseResponse, until_disconnect
from nexus.auth.admin import (
    AdminAuthenticator,
    KeyNotFoundError,
    KeyService,
    TenantNotFoundError,
)
from nexus.auth.principal import AuthenticationError, Authenticator, Principal
from nexus.metering.budget import BudgetLedger, BudgetMode
from nexus.metering.limits import Limits, LimitStore, UnknownKeyError
from nexus.pipeline import errors
from nexus.pipeline.chat import ChatPipeline
from nexus.pipeline.drain import Drain
from nexus.pipeline.errors import GatewayError
from nexus.policy.routes_store import RouteConflictError, RouteNotFoundError, RouteStore
from nexus.routing.routes import NAME_PATTERN, PolicyError
from nexus.store.db import StoreUnavailableError
from nexus.store.decisions import MAX_PAGE, DecisionReader
from nexus.telemetry.metrics import GatewayMetrics
from nexus.tiers import PrivacyTier

log = logging.getLogger("nexus.api")

# A JSON escape for a UTF-16 surrogate; raw UTF-8 input cannot otherwise produce one.
_SURROGATE_ESCAPE = re.compile(rb"\\u[dD][89a-fA-F]")


def _reject_constant(name: str) -> None:
    msg = f"{name} is not valid JSON"
    raise ValueError(msg)


def parse_body(raw: bytes) -> object:
    """Parse a request body into values the gateway can always re-encode upstream.

    Python's parser accepts NaN/Infinity and lone surrogates, which the upstream encoder then
    refuses; both are rejected here as client errors, as is pathological nesting.
    """
    try:
        body = json.loads(raw, parse_constant=_reject_constant)
        if _SURROGATE_ESCAPE.search(raw):
            json.dumps(body, ensure_ascii=False).encode("utf-8")  # lone surrogates raise
    except (ValueError, RecursionError) as error:
        raise errors.invalid_request("The request body is not valid JSON.") from error
    return body


Readiness = Callable[[], Awaitable[bool]]


@dataclass
class GatewayServices:
    authenticator: Authenticator
    pipeline: ChatPipeline
    metrics: GatewayMetrics
    drain: Drain
    ready: Readiness
    max_request_bytes: int


def error_response(error: GatewayError, request_id: uuid.UUID | None = None) -> JSONResponse:
    headers = dict(error.headers)
    if request_id is not None:
        headers["x-nexus-request-id"] = str(request_id)
    return JSONResponse(error.envelope(), status_code=error.status, headers=headers)


async def _read_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise errors.request_too_large()
        except ValueError as error:
            raise errors.invalid_request("Invalid Content-Length header.") from error
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise errors.request_too_large()
        chunks.append(chunk)
    return b"".join(chunks)


def create_gateway_app(services: GatewayServices) -> FastAPI:
    app = FastAPI(title="NEXUS gateway", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/livez", include_in_schema=False)
    async def livez() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> PlainTextResponse:
        if services.drain.draining:
            return PlainTextResponse("draining", status_code=503)
        if not await services.ready():
            return PlainTextResponse("not ready", status_code=503)
        return PlainTextResponse("ok")

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        started = time.perf_counter()
        request_id = uuid.uuid4()
        if services.drain.draining:
            return error_response(errors.service_unavailable(), request_id)
        services.drain.enter()
        services.metrics.in_flight.inc()
        handed_off = False
        try:
            try:
                principal = await _authenticate(services, request)
                raw = await _read_body(request, services.max_request_bytes)
                body = parse_body(raw)
                response = await until_disconnect(
                    request.receive,
                    lambda: _handle(services, principal, body, request_id, started),
                )
            except GatewayError as error:
                return error_response(error, request_id)
            except (ClientDisconnectedError, ClientDisconnect):
                return Response(status_code=499)
            if isinstance(response, SseResponse):
                handed_off = True
                return _ReleasingSse(response, services)
            return response
        finally:
            if not handed_off:
                services.drain.exit()
                services.metrics.in_flight.dec()

    @app.exception_handler(StoreUnavailableError)
    async def store_unavailable(_: Request, error: StoreUnavailableError) -> JSONResponse:
        log.warning("store unavailable", extra={"nexus": {"error": str(error)}})
        return JSONResponse(
            errors.service_unavailable().envelope(), status_code=503, headers={"retry-after": "1"}
        )

    @app.exception_handler(Exception)
    async def unhandled(_: Request, error: Exception) -> JSONResponse:
        log.error("unhandled error", exc_info=error)
        return JSONResponse(
            {
                "error": {
                    "type": "server_error",
                    "code": "internal_error",
                    "message": "Internal error.",
                    "param": None,
                }
            },
            status_code=500,
        )

    return app


async def _authenticate(services: GatewayServices, request: Request) -> Principal:
    try:
        return await services.authenticator.authenticate(request.headers.get("authorization"))
    except AuthenticationError as error:
        raise errors.authentication_failed() from error
    except StoreUnavailableError as error:
        log.warning("authentication backend unavailable")
        raise errors.service_unavailable() from error


async def _handle(
    services: GatewayServices,
    principal: Principal,
    body: object,
    request_id: uuid.UUID,
    started: float,
) -> Response:
    pipeline = services.pipeline
    try:
        prepared = await pipeline.prepare(principal, body, request_id=request_id, started=started)
    except StoreUnavailableError as error:
        log.warning("registry backend unavailable")
        raise errors.service_unavailable() from error
    if prepared.request.stream:
        result = await pipeline.open_stream(prepared)
        return SseResponse(result.events, result.headers)
    completion = await pipeline.complete(prepared)
    return JSONResponse(completion.body, headers=completion.headers)


class _ReleasingSse(Response):
    """Keeps the request counted as in flight (for drain) until the stream has finished."""

    def __init__(self, inner: SseResponse, services: GatewayServices) -> None:
        self._inner = inner
        self._services = services
        self.background = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self._inner(scope, receive, send)
        finally:
            self._services.drain.exit()
            self._services.metrics.in_flight.dec()


# Admin API ---------------------------------------------------------------------------------


class CreateKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID | None = None
    classification_floor: PrivacyTier = PrivacyTier.PUBLIC
    allowed_models: list[str] = Field(default_factory=list, max_length=256)
    expires_at: datetime | None = None


class CreateRouteRequest(BaseModel):
    """A route version. ``definition`` is validated by ``nexus.routing.routes.parse_policy``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    definition: dict[str, Any]
    activate: bool = False


class ActivateRouteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1, le=2**31 - 1)


class AllowedModelsRequest(BaseModel):
    """An empty list lifts the restriction, so it must be asked for explicitly."""

    model_config = ConfigDict(extra="forbid")

    allowed_models: list[str] = Field(default_factory=list, max_length=256)
    unrestricted: bool = False

    @model_validator(mode="after")
    def _explicit_unrestricted(self) -> AllowedModelsRequest:
        if self.unrestricted == bool(self.allowed_models):
            msg = "give a non-empty allowed_models, or unrestricted=true with no models"
            raise ValueError(msg)
        return self


class BudgetRequest(BaseModel):
    """A monthly (UTC) budget; ``hard`` rejects, ``soft`` alerts (AC-3)."""

    model_config = ConfigDict(extra="forbid")

    limit_usd: Decimal = Field(ge=0, le=Decimal("1e9"), decimal_places=9)
    mode: BudgetMode = BudgetMode.HARD
    soft_alert_ratio: Decimal = Field(default=Decimal("0.8"), ge=0, le=1, decimal_places=4)


class LimitsRequest(BaseModel):
    """Per-minute request and token limits and maximum concurrency; null removes one."""

    model_config = ConfigDict(extra="forbid")

    requests_per_minute: int | None = Field(default=None, ge=1, le=10_000_000)
    tokens_per_minute: int | None = Field(default=None, ge=1, le=2_000_000_000)
    max_concurrency: int | None = Field(default=None, ge=1, le=100_000)


class CreatedKeyResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    project_id: uuid.UUID | None
    prefix: str
    key: str  # shown once


@dataclass
class AdminServices:
    admin: AdminAuthenticator
    keys: KeyService | None
    authenticator: Authenticator
    metrics: GatewayMetrics
    drain: Drain
    ready: Readiness
    routes: RouteStore | None = None
    decisions: DecisionReader | None = None
    visible_aliases: Callable[[uuid.UUID], Awaitable[frozenset[str]]] | None = None
    budgets: BudgetLedger | None = None
    limits: LimitStore | None = None


def create_admin_app(services: AdminServices) -> FastAPI:
    app = FastAPI(title="NEXUS admin", docs_url=None, redoc_url=None)

    def require_admin(request: Request) -> None:
        if not services.admin.check(request.headers.get("authorization")):
            raise HTTPException(status_code=401, detail="admin authentication required")

    def key_service() -> KeyService:
        if services.keys is None:
            raise HTTPException(status_code=503, detail="key service not configured")
        return services.keys

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(services.metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/livez", include_in_schema=False)
    async def livez() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> PlainTextResponse:
        ok = not services.drain.draining and await services.ready()
        return PlainTextResponse("ok" if ok else "not ready", status_code=200 if ok else 503)

    @app.post(
        "/admin/v1/tenants/{tenant_id}/keys",
        status_code=201,
        dependencies=[Depends(require_admin)],
    )
    async def create_key(tenant_id: uuid.UUID, body: CreateKeyRequest) -> CreatedKeyResponse:
        try:
            created = await key_service().create(
                tenant_id,
                project_id=body.project_id,
                classification_floor=body.classification_floor,
                allowed_models=tuple(body.allowed_models),
                expires_at=body.expires_at,
            )
        except TenantNotFoundError as error:
            raise HTTPException(status_code=404, detail="tenant or project not found") from error
        log.info(
            "api key created",
            extra={"nexus": {"tenant_id": str(tenant_id), "api_key_id": str(created.id)}},
        )
        return CreatedKeyResponse(
            id=created.id,
            tenant_id=created.tenant_id,
            project_id=created.project_id,
            prefix=created.prefix,
            key=created.plaintext,
        )

    @app.post(
        "/admin/v1/tenants/{tenant_id}/keys/{key_id}/revoke",
        status_code=204,
        dependencies=[Depends(require_admin)],
    )
    async def revoke_key(tenant_id: uuid.UUID, key_id: uuid.UUID) -> Response:
        try:
            await key_service().revoke(tenant_id, key_id)
        except KeyNotFoundError as error:
            raise HTTPException(status_code=404, detail="key not found") from error
        services.authenticator.invalidate_key(key_id)
        log.info(
            "api key revoked",
            extra={"nexus": {"tenant_id": str(tenant_id), "api_key_id": str(key_id)}},
        )
        return Response(status_code=204)

    _add_routing_endpoints(app, services, require_admin)
    return app


def _add_routing_endpoints(  # noqa: PLR0915 (endpoint definitions only)
    app: FastAPI, services: AdminServices, require_admin: Callable[[Request], None]
) -> None:
    """Routes, tenant allow-list and decision retrieval (M3a). All tenant-scoped through RLS."""
    admin = [Depends(require_admin)]

    def route_store() -> RouteStore:
        if services.routes is None:
            raise HTTPException(status_code=503, detail="route store not configured")
        return services.routes

    def route_name(name: str) -> str:
        if not NAME_PATTERN.fullmatch(name):
            raise HTTPException(status_code=404, detail="route not found")
        return name

    async def aliases_of(tenant_id: uuid.UUID) -> frozenset[str]:
        if services.visible_aliases is None:
            return frozenset()
        return await services.visible_aliases(tenant_id)

    def decision_reader() -> DecisionReader:
        if services.decisions is None:
            raise HTTPException(status_code=503, detail="decision store not configured")
        return services.decisions

    @app.post("/admin/v1/tenants/{tenant_id}/routes", status_code=201, dependencies=admin)
    async def create_route(tenant_id: uuid.UUID, body: CreateRouteRequest) -> dict[str, Any]:
        if body.name.endswith(("/activate", "/deactivate")):  # would be ambiguous in paths
            raise HTTPException(status_code=422, detail="route name has a reserved suffix")
        aliases = await aliases_of(tenant_id)
        try:
            policy = await route_store().create(
                tenant_id,
                body.name,
                body.definition,
                visible_aliases=aliases,
                activate=body.activate,
            )
        except PolicyError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RouteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        log.info(
            "route version created",
            extra={
                "nexus": {
                    "tenant_id": str(tenant_id),
                    "policy_version": policy.policy_version,
                    "activated": body.activate,
                }
            },
        )
        return {"name": policy.name, "version": policy.version, "active": body.activate}

    # ``:path`` because route names may contain "/" (NAME_PATTERN); the suffixed paths below
    # are matched by method, so they do not collide with this GET.
    @app.get("/admin/v1/tenants/{tenant_id}/routes/{name:path}", dependencies=admin)
    async def get_route(tenant_id: uuid.UUID, name: str) -> dict[str, Any]:
        name = route_name(name)
        try:
            versions = await route_store().versions(tenant_id, name)
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="route not found") from error
        return {
            "name": name,
            "versions": [
                {
                    "version": v.version,
                    "definition": v.definition,
                    "created_at": v.created_at.isoformat(),
                    "active": v.active,
                }
                for v in versions
            ],
        }

    @app.post(
        "/admin/v1/tenants/{tenant_id}/routes/{name:path}/activate",
        status_code=204,
        dependencies=admin,
    )
    async def activate_route(
        tenant_id: uuid.UUID, name: str, body: ActivateRouteRequest
    ) -> Response:
        name = route_name(name)
        aliases = await aliases_of(tenant_id)
        try:
            await route_store().activate(tenant_id, name, body.version, visible_aliases=aliases)
        except RouteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="route version not found") from error
        log.info(
            "route activated",
            extra={
                "nexus": {"tenant_id": str(tenant_id), "policy_version": f"{name}@v{body.version}"}
            },
        )
        return Response(status_code=204)

    @app.post(
        "/admin/v1/tenants/{tenant_id}/routes/{name:path}/deactivate",
        status_code=204,
        dependencies=admin,
    )
    async def deactivate_route(tenant_id: uuid.UUID, name: str) -> Response:
        name = route_name(name)
        try:
            await route_store().deactivate(tenant_id, name)
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="route not active") from error
        log.info("route deactivated", extra={"nexus": {"tenant_id": str(tenant_id), "route": name}})
        return Response(status_code=204)

    @app.put("/admin/v1/tenants/{tenant_id}/allowed-models", status_code=204, dependencies=admin)
    async def set_allowed_models(tenant_id: uuid.UUID, body: AllowedModelsRequest) -> Response:
        try:
            await route_store().set_tenant_allowed_models(tenant_id, tuple(body.allowed_models))
        except PolicyError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        services.authenticator.invalidate_tenant(tenant_id)
        log.info(
            "tenant allow-list updated",
            extra={
                "nexus": {
                    "tenant_id": str(tenant_id),
                    "allowed_models": len(body.allowed_models),
                    "unrestricted": body.unrestricted,
                }
            },
        )
        return Response(status_code=204)

    def budget_ledger() -> BudgetLedger:
        if services.budgets is None:
            raise HTTPException(status_code=503, detail="budget ledger not configured")
        return services.budgets

    def limit_store() -> LimitStore:
        if services.limits is None:
            raise HTTPException(status_code=503, detail="limit store not configured")
        return services.limits

    @app.put("/admin/v1/tenants/{tenant_id}/budget", status_code=204, dependencies=admin)
    async def set_budget(tenant_id: uuid.UUID, body: BudgetRequest) -> Response:
        try:
            await budget_ledger().set_budget(
                tenant_id, limit_usd=body.limit_usd, mode=body.mode, ratio=body.soft_alert_ratio
            )
        except asyncpg.ForeignKeyViolationError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        log.info(
            "tenant budget set",
            extra={"nexus": {"tenant_id": str(tenant_id), "mode": body.mode.value}},
        )
        return Response(status_code=204)

    @app.get("/admin/v1/tenants/{tenant_id}/budget", dependencies=admin)
    async def get_budget(tenant_id: uuid.UUID) -> dict[str, Any]:
        view = await budget_ledger().view(tenant_id)
        if view is None:
            raise HTTPException(status_code=404, detail="no budget")
        return {
            "period_start": view.period_start.isoformat(),
            "limit_usd": str(view.limit_usd),
            "mode": view.mode.value,
            "soft_alert_ratio": str(view.soft_alert_ratio),
            "reserved_usd": str(view.reserved),
            "spent_usd": str(view.spent),
            "headroom_usd": str(max(view.limit_usd - view.spent - view.reserved, Decimal(0))),
        }

    async def put_limits(
        tenant_id: uuid.UUID, api_key_id: uuid.UUID | None, body: LimitsRequest
    ) -> Response:
        try:
            await limit_store().set(
                tenant_id,
                api_key_id,
                Limits(body.requests_per_minute, body.tokens_per_minute, body.max_concurrency),
            )
        except UnknownKeyError as error:
            raise HTTPException(status_code=404, detail="key not found") from error
        except asyncpg.ForeignKeyViolationError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        services.authenticator.invalidate_tenant(tenant_id)
        log.info(
            "rate limits set",
            extra={"nexus": {"tenant_id": str(tenant_id), "key": api_key_id is not None}},
        )
        return Response(status_code=204)

    @app.put("/admin/v1/tenants/{tenant_id}/limits", status_code=204, dependencies=admin)
    async def set_tenant_limits(tenant_id: uuid.UUID, body: LimitsRequest) -> Response:
        return await put_limits(tenant_id, None, body)

    @app.put(
        "/admin/v1/tenants/{tenant_id}/keys/{key_id}/limits", status_code=204, dependencies=admin
    )
    async def set_key_limits(
        tenant_id: uuid.UUID, key_id: uuid.UUID, body: LimitsRequest
    ) -> Response:
        return await put_limits(tenant_id, key_id, body)

    @app.get("/admin/v1/tenants/{tenant_id}/decisions/{request_id}", dependencies=admin)
    async def get_decision(tenant_id: uuid.UUID, request_id: uuid.UUID) -> dict[str, Any]:
        record = await decision_reader().get(tenant_id, request_id)
        if record is None:
            raise HTTPException(status_code=404, detail="decision not found (or not yet flushed)")
        return record

    @app.get("/admin/v1/tenants/{tenant_id}/decisions", dependencies=admin)
    async def list_decisions(
        tenant_id: uuid.UUID,
        limit: int = 50,
        before: datetime | None = None,
        before_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        if not 1 <= limit <= MAX_PAGE:
            raise HTTPException(status_code=422, detail=f"limit must be 1-{MAX_PAGE}")
        if before_id is not None and before is None:
            raise HTTPException(status_code=422, detail="before_id requires before")
        records = await decision_reader().recent(
            tenant_id, limit=limit, before=before, before_id=before_id
        )
        return {"decisions": records}
