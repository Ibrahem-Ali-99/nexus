"""Versioned route policies and tenant allow-lists in Postgres (M3a, RT-2).

All access runs as ``nexus_app`` inside the tenant's RLS context. Versions are immutable: a
change inserts version n+1, and activation points the route name at one version. The gateway
reads active routes through a short per-tenant TTL cache; writes through this process
invalidate it at once, other replicas within the TTL (the same documented limitation as key
revocation until pub/sub arrives).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import asyncpg

from nexus.routing.routes import (
    NAME_PATTERN,
    PolicyError,
    RoutePolicy,
    parse_policy,
    policy_definition,
)
from nexus.store.db import Connection, Database, unavailable_as_error

log = logging.getLogger("nexus.policy.routes")

ACTIVE_QUERY = """
SELECT r.name, r.version, r.definition
FROM nexus.route_active AS a
JOIN nexus.route AS r USING (tenant_id, name, version)
"""

# Shadow policies that may still record (M7): enabled, unexpired and under their decision cap.
# The cap is checked against the cached count, so a replica may record up to one cache TTL of
# decisions past it (documented; the count itself is exact).
SHADOW_QUERY = """
SELECT name, target_route, definition, sample_rate
FROM nexus.shadow_policy
WHERE enabled AND expires_at > now() AND decisions_recorded < max_decisions
"""


@dataclass(frozen=True)
class Shadow:
    """A candidate route evaluated beside a live route on a sample of its requests (M7).

    It never serves a request: the gateway records what it would have chosen, under the same
    constraint filter, in the request's decision record."""

    name: str
    target_route: str
    policy: RoutePolicy
    sample_rate: float


@dataclass(frozen=True)
class ActiveRoute:
    """An active route version. ``policy`` is None when the stored definition no longer
    parses (an older or hand-edited row): requests for that route fail closed with 503, and
    every other model of the tenant keeps working."""

    name: str
    version: int
    definition: dict[str, Any]  # canonical form; recorded with each decision for replay
    policy: RoutePolicy | None
    error: str | None = None
    shadow: Shadow | None = None


@dataclass(frozen=True)
class RouteVersion:
    version: int
    definition: dict[str, Any]
    created_at: datetime
    active: bool


class RouteNotFoundError(Exception):
    pass


class RouteConflictError(Exception):
    """The route name is also a model alias visible to the tenant, or a version raced."""


class RouteStore:
    def __init__(
        self,
        database: Database,
        *,
        ttl_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        fresh: Callable[[], bool] = lambda: True,
    ) -> None:
        self._database = database
        self._ttl = ttl_seconds
        self._clock = clock
        # ``fresh``: False while cross-replica invalidation is not guaranteed (ADR-023); the
        # cache is then bypassed and every call reads Postgres.
        self._fresh = fresh
        # Bumped by every invalidation; a read that started before one is not cached (it may
        # hold the state the invalidation was about).
        self._generation = 0
        self._cache: dict[uuid.UUID, tuple[float, dict[str, ActiveRoute]]] = {}

    async def active(self, tenant_id: uuid.UUID) -> dict[str, ActiveRoute]:
        now = self._clock()
        cached = self._cache.get(tenant_id) if self._fresh() else None
        if cached is not None and now < cached[0]:
            return cached[1]
        generation = self._generation
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            rows = await conn.fetch(ACTIVE_QUERY)
            shadow_rows = await conn.fetch(SHADOW_QUERY)
        routes: dict[str, ActiveRoute] = {}
        for row in rows:
            name, version = row["name"], row["version"]
            # Stored definitions were validated on insert; parsing again keeps a hand-edited or
            # older row from reaching a strategy unchecked. A row that fails is isolated: only
            # its own route becomes unusable (cached like the others, so no retry storm).
            try:
                definition = _json(row["definition"])
                routes[name] = ActiveRoute(
                    name, version, definition, parse_policy(name, version, definition)
                )
            except PolicyError as error:
                log.error(
                    "active route definition is invalid",
                    extra={
                        "nexus": {
                            "tenant_id": str(tenant_id),
                            "policy_version": f"{name}@v{version}",
                            "error": str(error)[:200],
                        }
                    },
                )
                routes[name] = ActiveRoute(name, version, {}, None, str(error)[:200])
        for row in shadow_rows:
            target = routes.get(row["target_route"])
            if target is None or target.policy is None:
                continue  # its live route is inactive or unusable: nothing to shadow
            try:
                policy = parse_policy(f"shadow:{row['name']}", 1, _json(row["definition"]))
            except PolicyError as error:
                log.error(
                    "shadow policy definition is invalid",
                    extra={
                        "nexus": {
                            "tenant_id": str(tenant_id),
                            "shadow": row["name"],
                            "error": str(error)[:200],
                        }
                    },
                )
                continue
            routes[target.name] = replace(
                target, shadow=Shadow(row["name"], target.name, policy, float(row["sample_rate"]))
            )
        if generation == self._generation:
            self._cache[tenant_id] = (now + self._ttl, routes)
        return routes

    def invalidate(self, tenant_id: uuid.UUID | None = None) -> None:
        self._generation += 1
        if tenant_id is None:
            self._cache.clear()
        else:
            self._cache.pop(tenant_id, None)

    async def create(
        self,
        tenant_id: uuid.UUID,
        name: str,
        definition: Mapping[str, Any],
        *,
        visible_aliases: frozenset[str],
        activate: bool,
    ) -> RoutePolicy:
        """Validate and insert the next version of ``name``; optionally activate it."""
        if name in visible_aliases:
            msg = "a route name must not shadow a model alias"
            raise RouteConflictError(msg)
        # Validates before any write; the canonical form is what gets stored, so later changes
        # to parse defaults cannot change how an existing version is interpreted or replayed.
        canonical = policy_definition(parse_policy(name, 1, definition))
        try:
            async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
                version = await conn.fetchval(
                    "SELECT coalesce(max(version), 0) + 1 FROM nexus.route WHERE name = $1",
                    name,
                )
                policy = parse_policy(name, version, canonical)
                await conn.execute(
                    "INSERT INTO nexus.route (tenant_id, name, version, definition) "
                    "VALUES ($1, $2, $3, $4::jsonb)",
                    tenant_id,
                    name,
                    version,
                    json.dumps(canonical, sort_keys=True),
                )
                if activate:
                    await _activate(conn, tenant_id, name, version)
        except asyncpg.UniqueViolationError as error:
            msg = "a concurrent change created this version; retry"
            raise RouteConflictError(msg) from error
        except asyncpg.ForeignKeyViolationError as error:
            msg = "tenant not found"
            raise RouteNotFoundError(msg) from error
        self.invalidate(tenant_id)
        return policy

    async def activate(
        self,
        tenant_id: uuid.UUID,
        name: str,
        version: int,
        *,
        visible_aliases: frozenset[str],
    ) -> None:
        if name in visible_aliases:  # an alias may have appeared since the route was created
            msg = "a route name must not shadow a model alias"
            raise RouteConflictError(msg)
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            exists = await conn.fetchval(
                "SELECT 1 FROM nexus.route WHERE name = $1 AND version = $2", name, version
            )
            if exists is None:
                raise RouteNotFoundError(name)
            await _activate(conn, tenant_id, name, version)
        self.invalidate(tenant_id)

    async def deactivate(self, tenant_id: uuid.UUID, name: str) -> None:
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            result = await conn.execute("DELETE FROM nexus.route_active WHERE name = $1", name)
        if result != "DELETE 1":
            raise RouteNotFoundError(name)
        self.invalidate(tenant_id)

    async def versions(self, tenant_id: uuid.UUID, name: str) -> list[RouteVersion]:
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            rows = await conn.fetch(
                "SELECT r.version, r.definition, r.created_at, (a.version IS NOT NULL) AS active "
                "FROM nexus.route AS r LEFT JOIN nexus.route_active AS a "
                "ON a.tenant_id = r.tenant_id AND a.name = r.name AND a.version = r.version "
                "WHERE r.name = $1 ORDER BY r.version",
                name,
            )
        if not rows:
            raise RouteNotFoundError(name)
        return [
            RouteVersion(r["version"], _json(r["definition"]), r["created_at"], r["active"])
            for r in rows
        ]

    async def set_tenant_allowed_models(
        self, tenant_id: uuid.UUID, models: tuple[str, ...]
    ) -> None:
        if len(models) > 256 or not all(NAME_PATTERN.fullmatch(m) for m in models):
            msg = "allowed_models must be at most 256 names of [A-Za-z0-9._:/-]"
            raise PolicyError(msg)
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            result = await conn.execute(
                "UPDATE nexus.tenant SET allowed_models = $2 WHERE id = $1",
                tenant_id,
                list(models),
            )
        if result != "UPDATE 1":
            raise RouteNotFoundError("tenant")


async def _activate(conn: Connection, tenant_id: uuid.UUID, name: str, version: int) -> None:
    await conn.execute(
        "INSERT INTO nexus.route_active (tenant_id, name, version) VALUES ($1, $2, $3) "
        "ON CONFLICT (tenant_id, name) DO UPDATE SET version = EXCLUDED.version, "
        "activated_at = now()",
        tenant_id,
        name,
        version,
    )


def _json(value: object) -> dict[str, Any]:
    data = json.loads(value) if isinstance(value, str) else value
    if not isinstance(data, dict):
        msg = "stored route definition is not an object"
        raise PolicyError(msg)
    return data
