"""Admin API (separate port): authentication, the authorisation matrix, audited control-plane
changes and governance reporting (AC-5, AC-6, M6 / ADR-023).

Every endpoint names one :class:`~nexus.governance.rbac.Permission`. Refusals are 403 and are
audited; unauthenticated calls are 401. Changes go through ``Governance.change`` (one
transaction with their audit record, invalidation published after commit).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nexus.auth.admin import AdminAuthenticator, KeyNotFoundError, KeyService, TenantNotFoundError
from nexus.auth.principal import Authenticator
from nexus.cache.exact import ExactCache
from nexus.evaluation.stats import clopper_pearson
from nexus.governance.invalidation import Event, Kind
from nexus.governance.rbac import (
    Actor,
    Permission,
    Role,
    allow_list_change_permission,
    authorize,
    may_mint,
)
from nexus.governance.service import (
    AdminAuthenticationError,
    ConflictError,
    Governance,
    NotFoundError,
    RefusedError,
)
from nexus.metering.budget import BudgetLedger, BudgetMode, BudgetScope
from nexus.metering.limits import Limits, LimitStore, UnknownKeyError
from nexus.pipeline.drain import Drain
from nexus.policy.activation_gate import GateRejectedError, check_evidence
from nexus.policy.model import Deployment
from nexus.policy.routes_store import RouteConflictError, RouteNotFoundError, RouteStore
from nexus.policy.shadow_store import (
    MAX_SHADOW_DAYS,
    ShadowConflictError,
    ShadowNotFoundError,
    ShadowStore,
)
from nexus.routing.routes import NAME_PATTERN, PolicyError, parse_policy, route_fingerprint
from nexus.store.db import CrossTenantWriteError, StoreUnavailableError
from nexus.store.decisions import MAX_PAGE, DecisionReader
from nexus.store.evaluation import EvalRunConflictError, EvalRunStore
from nexus.telemetry.metrics import GatewayMetrics
from nexus.tiers import PrivacyTier

log = logging.getLogger("nexus.api.admin")

Readiness = Callable[[], Awaitable[bool]]
REGION = r"^[a-z0-9][a-z0-9-]{0,31}$"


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
    governance: Governance | None = None
    key_rotation_grace: timedelta = timedelta(hours=1)
    configuration: Callable[[], dict[str, Any]] | None = None
    shadows: ShadowStore | None = None
    evaluations: EvalRunStore | None = None
    # The evaluation gate on route activation (ADR-025): the oldest evidence accepted, or None
    # when the operator turned the gate off (NEXUS_ROUTE_ACTIVATION_GATE=off).
    route_gate_max_age: timedelta | None = None
    cache: ExactCache | None = None  # CA-1: purged on tenant deletion and on request
    # The deployments a tenant may route to (console model registry; read-only).
    deployments: Callable[[uuid.UUID], Awaitable[dict[str, Deployment]]] | None = None


# Request models -------------------------------------------------------------------------------
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateKeyRequest(_Strict):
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


class CreateRouteRequest(_Strict):
    """A route version. ``definition`` is validated by ``nexus.routing.routes.parse_policy``."""

    name: str = Field(min_length=1, max_length=128)
    definition: dict[str, Any]
    activate: bool = False
    evaluation_run_id: str | None = Field(default=None, max_length=200)


class CreateShadowRequest(_Strict):
    """A shadow policy (M7): a candidate route decided beside ``target_route``, never served."""

    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    target_route: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    definition: dict[str, Any]
    sample_rate: float = Field(gt=0, le=1)
    max_decisions: int = Field(ge=1, le=10_000_000)
    expires_in_days: int = Field(default=7, ge=1, le=MAX_SHADOW_DAYS)
    enabled: bool = True


class ShadowStateRequest(_Strict):
    enabled: bool


class RegisterRunRequest(_Strict):
    """A run produced by ``python -m nexus.evaluation.experiments run`` (report + provenance)."""

    report: dict[str, Any]
    provenance: dict[str, Any]


class ActivateRouteRequest(_Strict):
    version: int = Field(ge=1, le=2**31 - 1)
    # The registered evaluation run approving this exact version (required while the gate is on).
    evaluation_run_id: str | None = Field(default=None, max_length=200)


class AllowedModelsRequest(_Strict):
    """An empty list lifts the restriction, so it must be asked for explicitly."""

    allowed_models: list[str] = Field(default_factory=list, max_length=256)
    unrestricted: bool = False

    @model_validator(mode="after")
    def _explicit_unrestricted(self) -> AllowedModelsRequest:
        if self.unrestricted == bool(self.allowed_models):
            msg = "give a non-empty allowed_models, or unrestricted=true with no models"
            raise ValueError(msg)
        return self


class BudgetRequest(_Strict):
    """A monthly (UTC) budget; ``hard`` rejects, ``soft`` alerts (AC-3)."""

    limit_usd: Decimal = Field(ge=0, le=Decimal("1e9"), decimal_places=9)
    mode: BudgetMode = BudgetMode.HARD
    soft_alert_ratio: Decimal = Field(default=Decimal("0.8"), ge=0, le=1, decimal_places=4)


class LimitsRequest(_Strict):
    """Per-minute request and token limits and maximum concurrency; null removes one."""

    requests_per_minute: int | None = Field(default=None, ge=1, le=10_000_000)
    tokens_per_minute: int | None = Field(default=None, ge=1, le=2_000_000_000)
    max_concurrency: int | None = Field(default=None, ge=1, le=100_000)


class CreateTenantRequest(_Strict):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    classification_floor: PrivacyTier = PrivacyTier.PUBLIC
    allowed_regions: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def _regions(self) -> CreateTenantRequest:
        _check_regions(self.allowed_regions)
        return self


class TenantPolicyRequest(_Strict):
    """Privacy floor and residency (TN-2, TN-6). Tenant admins may only tighten them."""

    classification_floor: PrivacyTier | None = None
    allowed_regions: list[str] | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def _some(self) -> TenantPolicyRequest:
        if self.classification_floor is None and self.allowed_regions is None:
            msg = "give classification_floor and/or allowed_regions"
            raise ValueError(msg)
        if self.allowed_regions is not None:
            _check_regions(self.allowed_regions)
        return self


class TenantSettingsRequest(_Strict):
    """Operator-set envelope: usage retention (days, >= 7) and the rate-limit outage mode."""

    usage_retention_days: int | None = Field(default=None, ge=7, le=3650)
    rate_limit_mode: str | None = Field(default=None, pattern=r"^(degrade|strict)$")
    clear_usage_retention: bool = False

    @model_validator(mode="after")
    def _some(self) -> TenantSettingsRequest:
        if (
            self.usage_retention_days is None
            and self.rate_limit_mode is None
            and not self.clear_usage_retention
        ):
            msg = "nothing to change"
            raise ValueError(msg)
        if self.clear_usage_retention and self.usage_retention_days is not None:
            msg = "either usage_retention_days or clear_usage_retention"
            raise ValueError(msg)
        return self


class CreateProjectRequest(_Strict):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._ -]*$")


class CreateCredentialRequest(_Strict):
    role: Role
    tenant_id: uuid.UUID | None = None
    name: str = Field(min_length=1, max_length=128)
    expires_in_days: int = Field(default=30, ge=1, le=90)


class DeploymentCapacityRequest(_Strict):
    max_concurrency: int | None = Field(default=None, ge=1, le=100_000)
    tokens_per_minute: int | None = Field(default=None, ge=1, le=2_000_000_000)
    enabled: bool | None = None
    clear: list[str] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def _valid(self) -> DeploymentCapacityRequest:
        if not set(self.clear) <= {"max_concurrency", "tokens_per_minute"}:
            msg = "clear may name max_concurrency and tokens_per_minute"
            raise ValueError(msg)
        return self


def _check_regions(regions: list[str]) -> None:
    import re  # noqa: PLC0415

    if len(set(regions)) != len(regions) or not all(re.fullmatch(REGION, r) for r in regions):
        msg = "allowed_regions must be distinct lowercase region names"
        raise ValueError(msg)


# The app ---------------------------------------------------------------------------------------
def create_admin_app(services: AdminServices) -> FastAPI:  # noqa: PLR0915 (endpoint table)
    app = FastAPI(title="NEXUS admin", docs_url=None, redoc_url=None)

    @app.exception_handler(NotFoundError)
    async def _not_found(request: Request, error: NotFoundError) -> JSONResponse:
        return JSONResponse(
            {"detail": f"{error.args[0] if error.args else 'resource'} not found"}, 404
        )

    @app.exception_handler(ConflictError)
    async def _conflict(request: Request, error: ConflictError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 409)

    @app.exception_handler(asyncpg.IntegrityConstraintViolationError)
    async def _integrity(request: Request, error: Exception) -> JSONResponse:
        log.warning(
            "admin change refused by a constraint", extra={"nexus": {"error": type(error).__name__}}
        )
        return JSONResponse({"detail": "conflicts with the current state"}, 409)

    @app.exception_handler(asyncpg.RaiseError)
    async def _guard(request: Request, error: Exception) -> JSONResponse:
        log.warning(
            "admin change refused by a database guard",
            extra={"nexus": {"error": type(error).__name__}},
        )
        # A guard trigger refused the transition (e.g. a race with a purge).
        return JSONResponse({"detail": "conflicts with the current state"}, 409)

    @app.exception_handler(ValueError)
    async def _invalid(request: Request, error: Exception) -> JSONResponse:
        log.warning(
            "admin request rejected as invalid", extra={"nexus": {"error": type(error).__name__}}
        )
        return JSONResponse({"detail": "invalid request"}, 422)

    @app.exception_handler(StoreUnavailableError)
    async def _unavailable(request: Request, error: StoreUnavailableError) -> JSONResponse:
        return JSONResponse({"detail": "admin store unavailable"}, 503, {"retry-after": "1"})

    @app.exception_handler(CrossTenantWriteError)
    async def _defect(request: Request, error: CrossTenantWriteError) -> JSONResponse:
        log.error("cross-tenant write refused inside an admin change")
        return JSONResponse({"detail": "internal error"}, 500)

    def governance() -> Governance:
        if services.governance is None:
            raise HTTPException(status_code=503, detail="admin database not configured")
        return services.governance

    async def current_actor(request: Request) -> Actor:
        try:
            return await governance().authenticate(request.headers.get("authorization"))
        except AdminAuthenticationError as error:
            raise HTTPException(status_code=401, detail="admin authentication required") from error

    async def allow(actor: Actor, permission: Permission, tenant_id: uuid.UUID | None) -> None:
        if not authorize(actor, permission, tenant_id):
            await governance().deny(actor, permission, tenant_id)
            raise HTTPException(status_code=403, detail="not permitted")

    def need[T](value: T | None, what: str) -> T:
        if value is None:
            raise HTTPException(status_code=503, detail=f"{what} not configured")
        return value

    Authenticated = Depends(current_actor)  # noqa: N806 (a dependency marker)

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

    @app.get("/admin/v1/whoami")
    async def whoami(actor: Actor = Authenticated) -> dict[str, Any]:
        return {
            "kind": actor.kind.value,
            "role": actor.role.value,
            "tenant_id": None if actor.tenant_id is None else str(actor.tenant_id),
            "expires_at": None if actor.expires_at is None else actor.expires_at.isoformat(),
        }

    # Platform --------------------------------------------------------------------------------
    @app.post("/admin/v1/tenants", status_code=201)
    async def create_tenant(
        body: CreateTenantRequest, actor: Actor = Authenticated
    ) -> dict[str, str]:
        await allow(actor, Permission.TENANT_CREATE, None)
        tenant_id = await governance().create_tenant(
            actor,
            name=body.name,
            classification_floor=body.classification_floor,
            allowed_regions=tuple(body.allowed_regions),
        )
        return {"id": str(tenant_id)}

    @app.get("/admin/v1/tenants")
    async def list_tenants(
        limit: int = 100, offset: int = 0, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.TENANT_LIST, None)
        if not (1 <= limit <= MAX_PAGE and offset >= 0):
            raise HTTPException(status_code=422, detail=f"limit must be 1-{MAX_PAGE}")
        return {"tenants": await governance().tenants(limit=limit, offset=offset)}

    @app.get("/admin/v1/config")
    async def configuration(actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.PLATFORM_READ, None)
        return need(services.configuration, "configuration view")()

    @app.get("/admin/v1/audit")
    async def platform_audit(
        after: int = 0, limit: int = 100, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.PLATFORM_READ, None)
        _page(limit)
        return {"records": await governance().audit_records(actor, None, after=after, limit=limit)}

    @app.get("/admin/v1/audit/verify")
    async def verify_audit(actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.PLATFORM_READ, None)
        return await governance().verify_audit()

    @app.put("/admin/v1/deployments/{alias:path}/capacity", status_code=204)
    async def deployment_capacity(
        alias: str, body: DeploymentCapacityRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.DEPLOYMENT_WRITE, None)
        values: dict[str, Any] = {
            k: v for k, v in body.model_dump(exclude={"clear"}).items() if v is not None
        }
        values |= dict.fromkeys(body.clear)
        if not values:
            raise HTTPException(status_code=422, detail="nothing to change")
        await governance().deployment_capacity(actor, alias, values)
        return Response(status_code=204)

    # Credentials -----------------------------------------------------------------------------
    @app.post("/admin/v1/credentials", status_code=201)
    async def create_credential(
        body: CreateCredentialRequest, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        expires_at = datetime.now(UTC) + timedelta(days=body.expires_in_days)
        if (body.role is Role.OPERATOR) != (body.tenant_id is None):
            raise HTTPException(status_code=422, detail="operators have no tenant; others need one")
        if not may_mint(actor, body.role, body.tenant_id, expires_at):
            await governance().deny(actor, Permission.CREDENTIAL_WRITE, body.tenant_id)
            raise HTTPException(status_code=403, detail="not permitted")
        issued = await governance().mint(
            actor, role=body.role, tenant_id=body.tenant_id, name=body.name, expires_at=expires_at
        )
        return {
            "id": str(issued.id),
            "role": issued.role.value,
            "tenant_id": None if issued.tenant_id is None else str(issued.tenant_id),
            "expires_at": issued.expires_at.isoformat(),
            "token": issued.token,
        }

    @app.get("/admin/v1/credentials")
    async def list_credentials(
        tenant_id: uuid.UUID | None = None, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.CREDENTIAL_READ, tenant_id)
        if tenant_id is None:
            await allow(actor, Permission.PLATFORM_READ, None)
        return {"credentials": await governance().credentials(actor, tenant_id)}

    @app.post("/admin/v1/credentials/{credential_id}/revoke", status_code=204)
    async def revoke_credential(credential_id: uuid.UUID, actor: Actor = Authenticated) -> Response:
        exists, tenant_id = await governance().credential_tenant(credential_id)
        if not exists:
            # Same answer as a credential of another tenant: no existence oracle.
            await allow(actor, Permission.PLATFORM_READ, None)
            raise HTTPException(status_code=404, detail="credential not found")
        await allow(actor, Permission.CREDENTIAL_WRITE, tenant_id)
        await governance().revoke_credential(actor, credential_id, tenant_id)
        return Response(status_code=204)

    # Tenant lifecycle and policy --------------------------------------------------------------
    @app.get("/admin/v1/tenants/{tenant_id}")
    async def get_tenant(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.TENANT_READ, tenant_id)
        return await governance().tenant(actor, tenant_id)

    async def lifecycle(tenant_id: uuid.UUID, verb: str, actor: Actor) -> dict[str, str]:
        await allow(actor, Permission.TENANT_LIFECYCLE, tenant_id)
        status = await governance().transition(actor, tenant_id, verb)
        if verb == "delete" and services.cache is not None:
            try:  # cached content is tenant data: remove it with the tenant (SECURITY 5)
                await services.cache.purge(tenant_id)
            except Exception:  # the entries still expire by TTL (at most one day)
                log.warning("cache purge failed", exc_info=True)
        return {"status": status.value}

    @app.post("/admin/v1/tenants/{tenant_id}/cache/purge")
    async def purge_cache(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.TENANT_POLICY_TIGHTEN, tenant_id)
        cache = need(services.cache, "response cache")
        async with governance().change(
            actor, action="cache.purge", tenant_id=tenant_id, target_type="cache",
            target_id=str(tenant_id),
        ) as change:  # fmt: skip
            change.details["deleted"] = await cache.purge(tenant_id)
        return {"deleted": change.details["deleted"]}

    # Explicit paths: a "/{verb}" pattern would shadow the tenant's sub-resources.
    @app.post("/admin/v1/tenants/{tenant_id}/suspend")
    async def suspend_tenant(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, str]:
        return await lifecycle(tenant_id, "suspend", actor)

    @app.post("/admin/v1/tenants/{tenant_id}/resume")
    async def resume_tenant(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, str]:
        return await lifecycle(tenant_id, "resume", actor)

    @app.post("/admin/v1/tenants/{tenant_id}/delete")
    async def delete_tenant(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, str]:
        return await lifecycle(tenant_id, "delete", actor)

    @app.put("/admin/v1/tenants/{tenant_id}/policy", status_code=204)
    async def tenant_policy(
        tenant_id: uuid.UUID, body: TenantPolicyRequest, actor: Actor = Authenticated
    ) -> Response:
        # Tighten is the least a policy change needs; relax is decided under the row lock.
        await allow(actor, Permission.TENANT_POLICY_TIGHTEN, tenant_id)
        try:
            await governance().change_policy(
                actor,
                tenant_id,
                floor=body.classification_floor,
                regions=None if body.allowed_regions is None else tuple(body.allowed_regions),
            )
        except RefusedError as error:
            raise HTTPException(status_code=403, detail="not permitted") from error
        return Response(status_code=204)

    @app.put("/admin/v1/tenants/{tenant_id}/settings", status_code=204)
    async def tenant_settings(
        tenant_id: uuid.UUID, body: TenantSettingsRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.TENANT_ENVELOPE, tenant_id)
        values: dict[str, Any] = {}
        if body.usage_retention_days is not None or body.clear_usage_retention:
            values["usage_retention_days"] = body.usage_retention_days
        if body.rate_limit_mode is not None:
            values["rate_limit_mode"] = body.rate_limit_mode
        await governance().update_tenant(actor, tenant_id, "tenant.settings", values)
        return Response(status_code=204)

    @app.put("/admin/v1/tenants/{tenant_id}/allowed-models", status_code=204)
    async def set_allowed_models(
        tenant_id: uuid.UUID, body: AllowedModelsRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.TENANT_POLICY_TIGHTEN, tenant_id)
        routes = need(services.routes, "route store")
        try:
            async with governance().change(
                actor, action="tenant.allowed_models", tenant_id=tenant_id, target_type="tenant",
                target_id=str(tenant_id),
            ) as change:  # fmt: skip
                # Tighten or relax is decided against the locked row (no race can relax it).
                current = await change.connection.fetchval(
                    "SELECT allowed_models FROM nexus.tenant WHERE id = $1 FOR UPDATE", tenant_id
                )
                permission = allow_list_change_permission(
                    tuple(current or ()), tuple(body.allowed_models)
                )
                if not authorize(actor, permission, tenant_id):
                    raise RefusedError(permission)
                await routes.set_tenant_allowed_models(tenant_id, tuple(body.allowed_models))
                change.details |= {
                    "allowed_models": body.allowed_models,
                    "unrestricted": body.unrestricted,
                }
                change.events.append(Event(Kind.TENANT, tenant_id))
        except RefusedError as error:
            raise HTTPException(status_code=403, detail="not permitted") from error
        except PolicyError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        return Response(status_code=204)

    # Projects --------------------------------------------------------------------------------
    @app.post("/admin/v1/tenants/{tenant_id}/projects", status_code=201)
    async def create_project(
        tenant_id: uuid.UUID, body: CreateProjectRequest, actor: Actor = Authenticated
    ) -> dict[str, str]:
        await allow(actor, Permission.PROJECT_WRITE, tenant_id)
        project_id = await governance().create_project(actor, tenant_id, body.name)
        return {"id": str(project_id)}

    @app.get("/admin/v1/tenants/{tenant_id}/projects")
    async def list_projects(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.PROJECT_READ, tenant_id)
        return {"projects": await governance().projects(actor, tenant_id)}

    @app.post("/admin/v1/tenants/{tenant_id}/projects/{project_id}/archive", status_code=204)
    async def archive_project(
        tenant_id: uuid.UUID, project_id: uuid.UUID, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.PROJECT_WRITE, tenant_id)
        await governance().archive_project(actor, tenant_id, project_id)
        return Response(status_code=204)

    # Keys ------------------------------------------------------------------------------------
    @app.post("/admin/v1/tenants/{tenant_id}/keys", status_code=201)
    async def create_key(
        tenant_id: uuid.UUID, body: CreateKeyRequest, actor: Actor = Authenticated
    ) -> CreatedKeyResponse:
        await allow(actor, Permission.KEY_WRITE, tenant_id)
        keys = need(services.keys, "key service")
        try:
            async with governance().change(
                actor, action="key.create", tenant_id=tenant_id, target_type="key"
            ) as change:
                created = await keys.create(
                    tenant_id,
                    project_id=body.project_id,
                    classification_floor=body.classification_floor,
                    allowed_models=tuple(body.allowed_models),
                    expires_at=body.expires_at,
                )
                change.target_id = str(created.id)
                change.details |= {
                    "project_id": None if body.project_id is None else str(body.project_id),
                    "classification_floor": body.classification_floor.value,
                    "allowed_models": body.allowed_models,
                    "prefix": created.prefix,
                }
        except TenantNotFoundError as error:
            raise HTTPException(status_code=404, detail="tenant or project not found") from error
        return CreatedKeyResponse(
            id=created.id,
            tenant_id=created.tenant_id,
            project_id=created.project_id,
            prefix=created.prefix,
            key=created.plaintext,
        )

    @app.get("/admin/v1/tenants/{tenant_id}/keys")
    async def list_keys(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.KEY_READ, tenant_id)
        return {"keys": await governance().keys(actor, tenant_id)}

    @app.post("/admin/v1/tenants/{tenant_id}/keys/{key_id}/revoke", status_code=204)
    async def revoke_key(
        tenant_id: uuid.UUID, key_id: uuid.UUID, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.KEY_WRITE, tenant_id)
        keys = need(services.keys, "key service")
        try:
            async with governance().change(
                actor, action="key.revoke", tenant_id=tenant_id, target_type="key",
                target_id=str(key_id),
            ) as change:  # fmt: skip
                await keys.revoke(tenant_id, key_id)
                change.events.append(Event(Kind.KEY, key_id))
        except KeyNotFoundError as error:
            raise HTTPException(status_code=404, detail="key not found") from error
        return Response(status_code=204)

    @app.post("/admin/v1/tenants/{tenant_id}/keys/{key_id}/rotate", status_code=201)
    async def rotate_key(
        tenant_id: uuid.UUID, key_id: uuid.UUID, actor: Actor = Authenticated
    ) -> CreatedKeyResponse:
        await allow(actor, Permission.KEY_WRITE, tenant_id)
        created = await governance().rotate_key(
            actor,
            tenant_id,
            key_id,
            keys=need(services.keys, "key service"),
            grace=services.key_rotation_grace,
        )
        return CreatedKeyResponse(
            id=created.id,
            tenant_id=created.tenant_id,
            project_id=created.project_id,
            prefix=created.prefix,
            key=created.plaintext,
        )

    # Budgets and limits ----------------------------------------------------------------------
    async def put_budget(
        actor: Actor,
        tenant_id: uuid.UUID,
        scope: BudgetScope,
        scope_id: uuid.UUID | None,
        body: BudgetRequest,
    ) -> Response:
        ledger = need(services.budgets, "budget ledger")
        if scope_id is not None and not await governance().owns(tenant_id, scope.value, scope_id):
            raise HTTPException(status_code=404, detail=f"{scope.value} not found")
        try:
            async with governance().change(
                actor, action=f"budget.{scope.value}", tenant_id=tenant_id, target_type=scope.value,
                target_id=str(scope_id or tenant_id),
            ) as change:  # fmt: skip
                await ledger.set_budget(
                    tenant_id, limit_usd=body.limit_usd, mode=body.mode,
                    ratio=body.soft_alert_ratio, scope=scope, scope_id=scope_id,
                    connection=change.connection,
                )  # fmt: skip
                change.details |= {
                    "limit_usd": str(body.limit_usd),
                    "mode": body.mode.value,
                    "soft_alert_ratio": str(body.soft_alert_ratio),
                }
                change.events.append(Event(Kind.TENANT, tenant_id))
        except asyncpg.ForeignKeyViolationError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        return Response(status_code=204)

    async def get_budget_view(
        tenant_id: uuid.UUID, scope: BudgetScope, scope_id: uuid.UUID | None
    ) -> dict[str, Any]:
        view = await need(services.budgets, "budget ledger").view(tenant_id, scope, scope_id)
        if view is None:
            raise HTTPException(status_code=404, detail="no budget")
        return {
            "scope": scope.value,
            "period_start": view.period_start.isoformat(),
            "limit_usd": str(view.limit_usd),
            "mode": view.mode.value,
            "soft_alert_ratio": str(view.soft_alert_ratio),
            "reserved_usd": str(view.reserved),
            "spent_usd": str(view.spent),
            "headroom_usd": str(max(view.limit_usd - view.spent - view.reserved, Decimal(0))),
        }

    @app.put("/admin/v1/tenants/{tenant_id}/budget", status_code=204)
    async def set_budget(
        tenant_id: uuid.UUID, body: BudgetRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.TENANT_ENVELOPE, tenant_id)
        return await put_budget(actor, tenant_id, BudgetScope.TENANT, None, body)

    @app.get("/admin/v1/tenants/{tenant_id}/models")
    async def list_models(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        """Deployments visible to the tenant, without endpoints or credential names."""
        await allow(actor, Permission.ROUTE_READ, tenant_id)
        visible = await need(services.deployments, "model registry")(tenant_id)
        return {
            "models": [
                {
                    "alias": d.alias,
                    "provider": d.provider,
                    "upstream_model": d.upstream_model,
                    "privacy_tier": d.privacy_tier.value,
                    "region": d.region,
                    "context_window": d.context_window,
                    "max_output_tokens": d.max_output_tokens,
                    "capabilities": sorted(d.capabilities),
                    "enabled": d.enabled,
                    "priced": d.price is not None,
                    "input_per_mtok": None if d.price is None else str(d.price.input_per_mtok),
                    "output_per_mtok": None if d.price is None else str(d.price.output_per_mtok),
                    "max_concurrency": d.max_concurrency,
                    "tokens_per_minute": d.tokens_per_minute,
                }
                for d in sorted(visible.values(), key=lambda d: d.alias)
            ]
        }

    @app.get("/admin/v1/tenants/{tenant_id}/limits")
    async def list_limits(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.BUDGET_READ, tenant_id)
        return {"limits": await need(services.limits, "limit store").configured(tenant_id)}

    @app.get("/admin/v1/tenants/{tenant_id}/budget")
    async def get_budget(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.BUDGET_READ, tenant_id)
        return await get_budget_view(tenant_id, BudgetScope.TENANT, None)

    @app.put("/admin/v1/tenants/{tenant_id}/projects/{project_id}/budget", status_code=204)
    async def set_project_budget(
        tenant_id: uuid.UUID, project_id: uuid.UUID, body: BudgetRequest,
        actor: Actor = Authenticated,
    ) -> Response:  # fmt: skip
        await allow(actor, Permission.SCOPED_BUDGET_WRITE, tenant_id)
        return await put_budget(actor, tenant_id, BudgetScope.PROJECT, project_id, body)

    @app.get("/admin/v1/tenants/{tenant_id}/projects/{project_id}/budget")
    async def get_project_budget(
        tenant_id: uuid.UUID, project_id: uuid.UUID, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.BUDGET_READ, tenant_id)
        return await get_budget_view(tenant_id, BudgetScope.PROJECT, project_id)

    @app.put("/admin/v1/tenants/{tenant_id}/keys/{key_id}/budget", status_code=204)
    async def set_key_budget(
        tenant_id: uuid.UUID, key_id: uuid.UUID, body: BudgetRequest,
        actor: Actor = Authenticated,
    ) -> Response:  # fmt: skip
        await allow(actor, Permission.SCOPED_BUDGET_WRITE, tenant_id)
        return await put_budget(actor, tenant_id, BudgetScope.KEY, key_id, body)

    @app.get("/admin/v1/tenants/{tenant_id}/keys/{key_id}/budget")
    async def get_key_budget(
        tenant_id: uuid.UUID, key_id: uuid.UUID, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.BUDGET_READ, tenant_id)
        return await get_budget_view(tenant_id, BudgetScope.KEY, key_id)

    async def put_limits(
        actor: Actor, tenant_id: uuid.UUID, api_key_id: uuid.UUID | None, body: LimitsRequest
    ) -> Response:
        store = need(services.limits, "limit store")
        try:
            async with governance().change(
                actor, action="limits.key" if api_key_id else "limits.tenant",
                tenant_id=tenant_id, target_type="key" if api_key_id else "tenant",
                target_id=str(api_key_id or tenant_id),
            ) as change:  # fmt: skip
                await store.set(
                    tenant_id,
                    api_key_id,
                    Limits(body.requests_per_minute, body.tokens_per_minute, body.max_concurrency),
                )
                change.details |= body.model_dump()
                change.events.append(Event(Kind.TENANT, tenant_id))
        except UnknownKeyError as error:
            raise HTTPException(status_code=404, detail="key not found") from error
        except asyncpg.ForeignKeyViolationError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        return Response(status_code=204)

    @app.put("/admin/v1/tenants/{tenant_id}/limits", status_code=204)
    async def set_tenant_limits(
        tenant_id: uuid.UUID, body: LimitsRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.TENANT_ENVELOPE, tenant_id)
        return await put_limits(actor, tenant_id, None, body)

    @app.put("/admin/v1/tenants/{tenant_id}/keys/{key_id}/limits", status_code=204)
    async def set_key_limits(
        tenant_id: uuid.UUID, key_id: uuid.UUID, body: LimitsRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.KEY_WRITE, tenant_id)
        return await put_limits(actor, tenant_id, key_id, body)

    # Routes ----------------------------------------------------------------------------------
    def route_name(name: str) -> str:
        if not NAME_PATTERN.fullmatch(name):
            raise HTTPException(status_code=404, detail="route not found")
        return name

    async def aliases_of(tenant_id: uuid.UUID) -> frozenset[str]:
        if services.visible_aliases is None:
            return frozenset()
        return await services.visible_aliases(tenant_id)

    async def gate(
        tenant_id: uuid.UUID, name: str, definition: Mapping[str, Any], run_id: str | None
    ) -> dict[str, str]:
        """The evaluation gate (ADR-025): audit details approving ``definition``, or 409."""
        if services.route_gate_max_age is None:
            return {"evaluation_gate": "off"}
        if not run_id:
            raise HTTPException(
                status_code=409,
                detail="activation needs evaluation_run_id: a registered run that passed",
            )
        run = await need(services.evaluations, "evaluation store").get(run_id)
        if run is None:
            raise HTTPException(status_code=409, detail="evaluation run not registered")
        try:
            candidate = route_fingerprint(parse_policy(name, 1, definition))
        except PolicyError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        active: str | None = None
        try:
            for version in await need(services.routes, "route store").versions(tenant_id, name):
                if version.active:
                    active = route_fingerprint(parse_policy(name, 1, version.definition))
        except RouteNotFoundError:
            active = None  # the route's first version
        try:
            evidence = check_evidence(
                run, candidate_fingerprint=candidate, active_fingerprint=active,
                now=datetime.now(UTC), max_age=services.route_gate_max_age,
            )  # fmt: skip
        except GateRejectedError as error:
            raise HTTPException(
                status_code=409, detail=f"evaluation gate ({error.reason}): {error.detail}"
            ) from error
        return {"evaluation_gate": "pass", **evidence.audit()}

    @app.post("/admin/v1/tenants/{tenant_id}/routes", status_code=201)
    async def create_route(
        tenant_id: uuid.UUID, body: CreateRouteRequest, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.ROUTE_WRITE, tenant_id)
        if body.name.endswith(("/activate", "/deactivate")):  # would be ambiguous in paths
            raise HTTPException(status_code=422, detail="route name has a reserved suffix")
        routes = need(services.routes, "route store")
        aliases = await aliases_of(tenant_id)
        approval = (
            await gate(tenant_id, body.name, body.definition, body.evaluation_run_id)
            if body.activate
            else {}
        )
        try:
            async with governance().change(
                actor, action="route.create", tenant_id=tenant_id, target_type="route",
                target_id=body.name,
            ) as change:  # fmt: skip
                policy = await routes.create(
                    tenant_id, body.name, body.definition, visible_aliases=aliases,
                    activate=body.activate,
                )  # fmt: skip
                change.details |= {
                    "version": policy.version, "activated": body.activate, **approval
                }  # fmt: skip
                change.events.append(Event(Kind.TENANT, tenant_id))
        except PolicyError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except RouteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="tenant not found") from error
        return {"name": policy.name, "version": policy.version, "active": body.activate}

    @app.get("/admin/v1/tenants/{tenant_id}/routes")
    async def list_routes(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.ROUTE_READ, tenant_id)
        return {"routes": await need(services.routes, "route store").names(tenant_id)}

    @app.get("/admin/v1/tenants/{tenant_id}/routes/{name:path}")
    async def get_route(
        tenant_id: uuid.UUID, name: str, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.ROUTE_READ, tenant_id)
        name = route_name(name)
        try:
            versions = await need(services.routes, "route store").versions(tenant_id, name)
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

    @app.post("/admin/v1/tenants/{tenant_id}/routes/{name:path}/activate", status_code=204)
    async def activate_route(
        tenant_id: uuid.UUID, name: str, body: ActivateRouteRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.ROUTE_WRITE, tenant_id)
        name = route_name(name)
        routes = need(services.routes, "route store")
        aliases = await aliases_of(tenant_id)
        try:
            target = [
                v for v in await routes.versions(tenant_id, name) if v.version == body.version
            ]
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="route version not found") from error
        if not target:
            raise HTTPException(status_code=404, detail="route version not found")
        approval = await gate(tenant_id, name, target[0].definition, body.evaluation_run_id)
        try:
            async with governance().change(
                actor, action="route.activate", tenant_id=tenant_id, target_type="route",
                target_id=name,
            ) as change:  # fmt: skip
                await routes.activate(tenant_id, name, body.version, visible_aliases=aliases)
                change.details |= {"version": body.version, **approval}
                change.events.append(Event(Kind.TENANT, tenant_id))
        except RouteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="route version not found") from error
        return Response(status_code=204)

    @app.post("/admin/v1/tenants/{tenant_id}/routes/{name:path}/deactivate", status_code=204)
    async def deactivate_route(
        tenant_id: uuid.UUID, name: str, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.ROUTE_WRITE, tenant_id)
        name = route_name(name)
        routes = need(services.routes, "route store")
        try:
            async with governance().change(
                actor, action="route.deactivate", tenant_id=tenant_id, target_type="route",
                target_id=name,
            ) as change:  # fmt: skip
                await routes.deactivate(tenant_id, name)
                change.events.append(Event(Kind.TENANT, tenant_id))
        except RouteNotFoundError as error:
            raise HTTPException(status_code=404, detail="route not active") from error
        return Response(status_code=204)

    # Shadow policies (M7) ---------------------------------------------------------------------
    def shadow_name(name: str) -> str:
        if not NAME_PATTERN.fullmatch(name):
            raise HTTPException(status_code=404, detail="shadow policy not found")
        return name

    @app.post("/admin/v1/tenants/{tenant_id}/shadow-policies", status_code=201)
    async def create_shadow(
        tenant_id: uuid.UUID, body: CreateShadowRequest, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.ROUTE_WRITE, tenant_id)
        shadows = need(services.shadows, "shadow store")
        try:
            async with governance().change(
                actor, action="shadow.create", tenant_id=tenant_id, target_type="shadow_policy",
                target_id=body.name,
            ) as change:  # fmt: skip
                created = await shadows.create(
                    tenant_id, name=body.name, target_route=body.target_route,
                    definition=body.definition, sample_rate=body.sample_rate,
                    max_decisions=body.max_decisions, days=body.expires_in_days,
                    enabled=body.enabled,
                )  # fmt: skip
                change.details |= {
                    "target_route": body.target_route, "sample_rate": repr(body.sample_rate),
                    "max_decisions": body.max_decisions, "enabled": body.enabled,
                    "expires_at": created.expires_at.isoformat(),
                }  # fmt: skip
                change.events.append(Event(Kind.TENANT, tenant_id))
        except PolicyError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except ShadowNotFoundError as error:
            raise HTTPException(status_code=404, detail="target route not found") from error
        except ShadowConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return created.as_json()

    @app.get("/admin/v1/tenants/{tenant_id}/shadow-policies")
    async def list_shadows(tenant_id: uuid.UUID, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.ROUTE_READ, tenant_id)
        policies = await need(services.shadows, "shadow store").list(tenant_id)
        return {"shadow_policies": [p.as_json() for p in policies]}

    @app.post("/admin/v1/tenants/{tenant_id}/shadow-policies/{name}/state", status_code=204)
    async def shadow_state(
        tenant_id: uuid.UUID, name: str, body: ShadowStateRequest, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.ROUTE_WRITE, tenant_id)
        name = shadow_name(name)
        shadows = need(services.shadows, "shadow store")
        try:
            async with governance().change(
                actor, action="shadow.state", tenant_id=tenant_id, target_type="shadow_policy",
                target_id=name,
            ) as change:  # fmt: skip
                await shadows.set_enabled(tenant_id, name, enabled=body.enabled)
                change.details["enabled"] = body.enabled
                change.events.append(Event(Kind.TENANT, tenant_id))
        except ShadowNotFoundError as error:
            raise HTTPException(status_code=404, detail="shadow policy not found") from error
        except ShadowConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return Response(status_code=204)

    @app.delete("/admin/v1/tenants/{tenant_id}/shadow-policies/{name}", status_code=204)
    async def delete_shadow(
        tenant_id: uuid.UUID, name: str, actor: Actor = Authenticated
    ) -> Response:
        await allow(actor, Permission.ROUTE_WRITE, tenant_id)
        name = shadow_name(name)
        shadows = need(services.shadows, "shadow store")
        try:
            async with governance().change(
                actor, action="shadow.delete", tenant_id=tenant_id, target_type="shadow_policy",
                target_id=name,
            ) as change:  # fmt: skip
                await shadows.delete(tenant_id, name)
                change.events.append(Event(Kind.TENANT, tenant_id))
        except ShadowNotFoundError as error:
            raise HTTPException(status_code=404, detail="shadow policy not found") from error
        return Response(status_code=204)

    @app.get("/admin/v1/tenants/{tenant_id}/shadow-policies/{name}/report")
    async def shadow_report(
        tenant_id: uuid.UUID, name: str, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.DECISION_READ, tenant_id)
        name = shadow_name(name)
        try:
            report = await need(services.shadows, "shadow store").report(tenant_id, name)
        except ShadowNotFoundError as error:
            raise HTTPException(status_code=404, detail="shadow policy not found") from error
        n = report["decisions"]
        report["agreement_rate"] = report["agreed"] / n if n else None
        report["agreement_ci95"] = clopper_pearson(report["agreed"], n) if n else None
        report["label"] = (
            "MEASURED agreement between live and shadow decisions; the cost delta is PREDICTED "
            "from list prices and token estimates, not realised, and says nothing about quality"
        )
        return report

    # Evaluation runs (M7, operator only) -------------------------------------------------------
    @app.post("/admin/v1/evaluations/runs", status_code=201)
    async def register_run(
        body: RegisterRunRequest, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.EVALUATION_WRITE, None)
        store = need(services.evaluations, "evaluation store")
        try:
            async with governance().change(
                actor, action="evaluation.register", tenant_id=None, target_type="eval_run",
                target_id=str(body.provenance.get("run_id", ""))[:200],
            ):  # fmt: skip
                await store.register(body.report, body.provenance)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except EvalRunConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"run_id": body.provenance["run_id"]}

    @app.get("/admin/v1/evaluations/runs")
    async def list_runs(
        experiment: str | None = None, limit: int = 50, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.EVALUATION_READ, None)
        _page(limit)
        store = need(services.evaluations, "evaluation store")
        return {"runs": await store.list(experiment=experiment, limit=limit)}

    @app.get("/admin/v1/evaluations/runs/{run_id}")
    async def get_run(run_id: str, actor: Actor = Authenticated) -> dict[str, Any]:
        await allow(actor, Permission.EVALUATION_READ, None)
        run = await need(services.evaluations, "evaluation store").get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="run not found")
        return run

    @app.get("/admin/v1/evaluations/compare")
    async def compare_registered(
        baseline: str, candidate: str, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        """Per-arm summary deltas of two registered runs on the same dataset. Descriptive: the
        paired, interval-based regression check needs the per-item outcomes and runs offline
        (``python -m nexus.evaluation.experiments compare``)."""
        await allow(actor, Permission.EVALUATION_READ, None)
        store = need(services.evaluations, "evaluation store")
        base, cand = await store.get(baseline), await store.get(candidate)
        if base is None or cand is None:
            raise HTTPException(status_code=404, detail="run not found")
        if base["dataset_fingerprint"] != cand["dataset_fingerprint"]:
            raise HTTPException(status_code=409, detail="runs used different datasets")
        arms = {}
        for name, b in base["report"]["arms"].items():
            c = cand["report"]["arms"].get(name)
            if c is None:
                continue
            arms[name] = {
                "quality_delta": c["quality_mean"] - b["quality_mean"],
                "cost_delta_usd": c["cost_total_usd"] - b["cost_total_usd"],
                "error_rate_delta": c["error_rate"] - b["error_rate"],
            }
        return {
            "baseline": baseline, "candidate": candidate, "arms": arms,
            "candidate_regression": cand["regression"],
            "label": "descriptive deltas of MEASURED offline runs; not production results",
        }  # fmt: skip

    # Reading: decisions, usage, audit ---------------------------------------------------------
    @app.get("/admin/v1/tenants/{tenant_id}/decisions/{request_id}")
    async def get_decision(
        tenant_id: uuid.UUID, request_id: uuid.UUID, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.DECISION_READ, tenant_id)
        record = await need(services.decisions, "decision store").get(tenant_id, request_id)
        if record is None:
            raise HTTPException(status_code=404, detail="decision not found (or not yet flushed)")
        return record

    @app.get("/admin/v1/tenants/{tenant_id}/decisions")
    async def list_decisions(
        tenant_id: uuid.UUID,
        limit: int = 50,
        before: datetime | None = None,
        before_id: uuid.UUID | None = None,
        actor: Actor = Authenticated,
    ) -> dict[str, Any]:
        await allow(actor, Permission.DECISION_READ, tenant_id)
        _page(limit)
        if before_id is not None and before is None:
            raise HTTPException(status_code=422, detail="before_id requires before")
        records = await need(services.decisions, "decision store").recent(
            tenant_id, limit=limit, before=before, before_id=before_id
        )
        return {"decisions": records}

    @app.get("/admin/v1/tenants/{tenant_id}/usage")
    async def usage(
        tenant_id: uuid.UUID,
        since: date,
        until: date,
        group: str = "model",
        actor: Actor = Authenticated,
    ) -> dict[str, Any]:
        await allow(actor, Permission.USAGE_READ, tenant_id)
        try:
            rows = await governance().usage(actor, tenant_id, since=since, until=until, group=group)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return {
            "group": group,
            "since": since.isoformat(),
            "until": until.isoformat(),
            "rows": rows,
        }

    @app.get("/admin/v1/tenants/{tenant_id}/audit")
    async def tenant_audit(
        tenant_id: uuid.UUID, after: int = 0, limit: int = 100, actor: Actor = Authenticated
    ) -> dict[str, Any]:
        await allow(actor, Permission.AUDIT_READ, tenant_id)
        _page(limit)
        return {
            "records": await governance().audit_records(actor, tenant_id, after=after, limit=limit)
        }

    return app


def _page(limit: int) -> None:
    if not 1 <= limit <= MAX_PAGE:
        raise HTTPException(status_code=422, detail=f"limit must be 1-{MAX_PAGE}")
