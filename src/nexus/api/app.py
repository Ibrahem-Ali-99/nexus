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

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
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
from nexus.pipeline import errors
from nexus.pipeline.chat import ChatPipeline
from nexus.pipeline.drain import Drain
from nexus.pipeline.errors import GatewayError
from nexus.store.db import StoreUnavailableError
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

    return app
