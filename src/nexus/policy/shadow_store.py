"""Shadow policies in Postgres (M7, ADR-024).

Written by the admin API (``nexus_admin``, the tenant's RLS context); the gateway reads them
with the active routes (``nexus.policy.routes_store``) and only advances their decision counter.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import asyncpg

from nexus.routing.routes import parse_policy, policy_definition
from nexus.store.db import Database, unavailable_as_error

MAX_SHADOW_DAYS = 30


class ShadowNotFoundError(Exception):
    pass


class ShadowConflictError(Exception):
    """The name exists, or the target route already has an enabled shadow."""


@dataclass(frozen=True)
class ShadowPolicy:
    name: str
    target_route: str
    definition: dict[str, Any]
    sample_rate: float
    max_decisions: int
    decisions_recorded: int
    enabled: bool
    created_at: datetime
    expires_at: datetime

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target_route": self.target_route,
            "definition": self.definition,
            "sample_rate": self.sample_rate,
            "max_decisions": self.max_decisions,
            "decisions_recorded": self.decisions_recorded,
            "enabled": self.enabled,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


_SHADOW_COLUMNS = (
    "name, target_route, definition, sample_rate, max_decisions, decisions_recorded, enabled, "
    "created_at, expires_at"
)


def _shadow(row: Any) -> ShadowPolicy:  # noqa: ANN401 (asyncpg.Record)
    definition = row["definition"]
    return ShadowPolicy(
        name=row["name"],
        target_route=row["target_route"],
        definition=json.loads(definition) if isinstance(definition, str) else dict(definition),
        sample_rate=float(row["sample_rate"]),
        max_decisions=row["max_decisions"],
        decisions_recorded=row["decisions_recorded"],
        enabled=row["enabled"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


class ShadowStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def create(
        self,
        tenant_id: uuid.UUID,
        *,
        name: str,
        target_route: str,
        definition: Mapping[str, Any],
        sample_rate: float,
        max_decisions: int,
        days: int,
        enabled: bool,
    ) -> ShadowPolicy:
        """Validate (``parse_policy``: no learned strategies) and insert a shadow policy for an
        existing route of the tenant. Raises ``PolicyError`` for an invalid definition."""
        canonical = policy_definition(parse_policy(f"shadow:{name}", 1, definition))
        if not 1 <= days <= MAX_SHADOW_DAYS:
            msg = f"a shadow policy expires within 1..{MAX_SHADOW_DAYS} days"
            raise ValueError(msg)
        try:
            async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
                if (
                    await conn.fetchval(
                        "SELECT 1 FROM nexus.route WHERE name = $1 LIMIT 1", target_route
                    )
                    is None
                ):
                    raise ShadowNotFoundError("target route")
                row = await conn.fetchrow(
                    "INSERT INTO nexus.shadow_policy (tenant_id, name, target_route, definition, "
                    "sample_rate, max_decisions, enabled, expires_at) "
                    "VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, now() + $8::interval) "
                    "RETURNING name, target_route, definition, sample_rate, max_decisions, "
                    "decisions_recorded, enabled, created_at, expires_at",
                    tenant_id,
                    name,
                    target_route,
                    json.dumps(canonical, sort_keys=True),
                    sample_rate,
                    max_decisions,
                    enabled,
                    timedelta(days=days),
                )
        except asyncpg.UniqueViolationError as error:
            msg = "the name exists or the route already has an enabled shadow policy"
            raise ShadowConflictError(msg) from error
        return _shadow(row)

    async def list(self, tenant_id: uuid.UUID) -> list[ShadowPolicy]:
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            rows = await conn.fetch(
                f"SELECT {_SHADOW_COLUMNS} FROM nexus.shadow_policy ORDER BY name"  # noqa: S608
            )
        return [_shadow(r) for r in rows]

    async def set_enabled(self, tenant_id: uuid.UUID, name: str, *, enabled: bool) -> None:
        try:
            async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
                result = await conn.execute(
                    "UPDATE nexus.shadow_policy SET enabled = $2 WHERE name = $1", name, enabled
                )
        except asyncpg.UniqueViolationError as error:
            msg = "the route already has an enabled shadow policy"
            raise ShadowConflictError(msg) from error
        if result != "UPDATE 1":
            raise ShadowNotFoundError(name)

    async def delete(self, tenant_id: uuid.UUID, name: str) -> None:
        """Removes the policy; its recorded decisions stay with their requests (retention)."""
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            result = await conn.execute("DELETE FROM nexus.shadow_policy WHERE name = $1", name)
        if result != "DELETE 1":
            raise ShadowNotFoundError(name)

    async def report(self, tenant_id: uuid.UUID, name: str) -> dict[str, Any]:
        """Aggregates of the decisions recorded since the policy was created."""
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            # Bounded: a report scans the policy's window of decisions (indexed, 0008).
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            policy = await conn.fetchrow(
                f"SELECT {_SHADOW_COLUMNS} FROM nexus.shadow_policy WHERE name = $1",  # noqa: S608
                name,
            )
            if policy is None:
                raise ShadowNotFoundError(name)
            row = await conn.fetchrow(
                "SELECT count(*) AS decisions, "
                "count(*) FILTER (WHERE (shadow ->> 'agreement')::boolean) AS agreed, "
                "count(*) FILTER (WHERE shadow ->> 'chosen' IS NULL) AS no_eligible, "
                "count(*) FILTER (WHERE status = 'ok') AS live_ok, "
                "sum((shadow ->> 'predicted_cost_delta_usd')::numeric) AS cost_delta, "
                "count(shadow ->> 'predicted_cost_delta_usd') AS priced, "
                "min(d.ts) AS first, max(d.ts) AS last "
                "FROM nexus.routing_decision AS d "
                "LEFT JOIN nexus.request_log AS r ON r.id = d.request_id AND r.ts = d.ts "
                "WHERE d.ts >= $2 AND d.shadow ->> 'name' = $1",
                name,
                policy["created_at"],
            )
            chosen = await conn.fetch(
                "SELECT coalesce(shadow ->> 'chosen', '(none)') AS model, count(*) AS n "
                "FROM nexus.routing_decision WHERE ts >= $2 AND shadow ->> 'name' = $1 "
                "GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 32",
                name,
                policy["created_at"],
            )
        if row is None:  # an aggregate always returns one row
            raise ShadowNotFoundError(name)
        return {
            "policy": _shadow(policy).as_json(),
            "decisions": row["decisions"],
            "agreed": row["agreed"],
            "no_eligible": row["no_eligible"],
            "live_ok": row["live_ok"],
            "predicted_cost_delta_usd": (
                None if row["cost_delta"] is None else float(row["cost_delta"])
            ),
            "priced_decisions": row["priced"],
            "first": None if row["first"] is None else row["first"].isoformat(),
            "last": None if row["last"] is None else row["last"].isoformat(),
            "shadow_models": {r["model"]: r["n"] for r in chosen},
        }
