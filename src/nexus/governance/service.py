"""Admin authentication, audited changes and the governance operations (M6, ADR-023).

Runs on the ``nexus_admin`` database role. Every change is one transaction that holds the store
writes and the audit record (``Database.joined``); invalidation events are published only after
it commits. Authorisation decisions are made by :mod:`nexus.governance.rbac` before a change
starts; refusals are audited as ``denied``.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

import asyncpg

from nexus.auth.keys import InvalidKeyFormatError, Peppers, issue_key, parse_key, verify_secret
from nexus.governance import audit
from nexus.governance.invalidation import Event, InvalidationBus, Kind
from nexus.governance.rbac import (
    MAX_CREDENTIAL_DAYS,
    Actor,
    ActorKind,
    Permission,
    Role,
    authorize,
    policy_change_permission,
)
from nexus.store.db import Connection, Database, unavailable_as_error
from nexus.tiers import PrivacyTier

log = logging.getLogger(__name__)


class AdminAuthenticationError(Exception):
    pass


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


class RefusedError(Exception):
    """An authorisation decided inside a change's transaction failed (audited as denied)."""

    def __init__(self, permission: Permission) -> None:
        super().__init__(permission.value)
        self.permission = permission


class TenantStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"
    PURGED = "purged"


# Lifecycle transitions offered by the admin API (the database guard enforces the same).
TRANSITIONS: dict[str, tuple[frozenset[TenantStatus], TenantStatus]] = {
    "suspend": (frozenset({TenantStatus.ACTIVE}), TenantStatus.SUSPENDED),
    "resume": (frozenset({TenantStatus.SUSPENDED}), TenantStatus.ACTIVE),
    "delete": (frozenset({TenantStatus.ACTIVE, TenantStatus.SUSPENDED}), TenantStatus.DELETED),
}

USAGE_GROUPS = {  # report dimension -> SQL expression (fixed strings only)
    "project": "project_id::text",
    "key": "api_key_id::text",
    "model": "model_alias",
    "day": "to_char(date_trunc('day', ts AT TIME ZONE 'UTC'), 'YYYY-MM-DD')",
}
MAX_REPORT_DAYS = 400
AUTH_FAILURE_AUDITS_PER_MINUTE = 30


@dataclass
class Change:
    connection: Connection
    details: dict[str, Any] = field(default_factory=dict)
    target_id: str | None = None
    events: list[Event] = field(default_factory=list)


@dataclass(frozen=True)
class IssuedCredential:
    id: uuid.UUID
    role: Role
    tenant_id: uuid.UUID | None
    expires_at: datetime
    token: str  # shown once


class Governance:
    def __init__(
        self,
        database: Database,
        peppers: Peppers,
        *,
        env: str,
        static_check: Any,  # noqa: ANN401 (nexus.auth.admin.AdminAuthenticator)
        bus: InvalidationBus | None,
        clock: Any = None,  # noqa: ANN401
    ) -> None:
        self._database = database
        self._peppers = peppers
        self._env = env
        self._static = static_check
        self._bus = bus
        self._clock = clock or (lambda: datetime.now(UTC))
        self._failure_window = (0.0, 0)

    @property
    def database(self) -> Database:
        return self._database

    # Authentication -----------------------------------------------------------------------
    async def authenticate(self, authorization: str | None) -> Actor:
        if authorization is None or not authorization.startswith("Bearer "):
            raise AdminAuthenticationError
        presented = authorization.removeprefix("Bearer ").strip()
        if presented.startswith("nxa-"):
            return await self._credential_actor(presented)
        bootstrap = self._static.bootstrap_token is not None
        if self._static.check(authorization):
            kind = ActorKind.BOOTSTRAP if bootstrap else ActorKind.STATIC
            return Actor(kind, Role.OPERATOR, None)
        raise AdminAuthenticationError

    async def _credential_actor(self, presented: str) -> Actor:
        try:
            parsed = parse_key(presented, admin=True)
        except InvalidKeyFormatError as error:
            raise AdminAuthenticationError from error
        if parsed.env != self._env:
            raise AdminAuthenticationError
        async with unavailable_as_error(), self._database.no_tenant_transaction() as conn:
            row = await conn.fetchrow("SELECT * FROM nexus.admin_auth_lookup($1)", parsed.prefix)
        now = self._clock()
        valid = (
            row is not None
            and verify_secret(self._peppers, row["pepper_id"], parsed.secret, bytes(row["hash"]))
            and row["revoked_at"] is None
            and row["expires_at"] > now
        )
        if not valid or row is None:
            await self._audit_auth_failure(parsed.prefix)
            raise AdminAuthenticationError
        return Actor(
            ActorKind.CREDENTIAL,
            Role(row["role"]),
            row["tenant_id"],
            credential_id=row["id"],
            expires_at=row["expires_at"],
        )

    async def _audit_auth_failure(self, prefix: str) -> None:
        """Failed well-formed credentials are audited, at most a few per minute (so guessing
        cannot flood the trail); the rest are logged."""
        started, count = self._failure_window
        now = time.monotonic()
        if now - started >= 60:
            started, count = now, 0
        self._failure_window = (started, count + 1)
        if count >= AUTH_FAILURE_AUDITS_PER_MINUTE:
            log.warning("admin authentication failed (audit throttled)")
            return
        try:
            async with self._database.operator_transaction() as conn:
                await audit.append(
                    conn, None, action="admin.auth_failed", tenant_id=None, outcome="denied",
                    target_type="credential", target_id=prefix,
                )  # fmt: skip
        except Exception:
            log.warning("could not audit a failed admin authentication", exc_info=True)

    # Audited changes ----------------------------------------------------------------------
    @asynccontextmanager
    async def change(
        self,
        actor: Actor,
        *,
        action: str,
        tenant_id: uuid.UUID | None,
        target_type: str | None = None,
        target_id: str | None = None,
        lifecycle: bool = False,
    ) -> AsyncIterator[Change]:
        """One transaction for the writes and their audit record; events after commit.

        Tenant-scoped changes need an existing tenant; a deleted or purged tenant accepts only
        lifecycle changes."""
        operator = actor.role is Role.OPERATOR
        try:
            async with (
                unavailable_as_error(),
                self._database.joined(tenant_id, operator=operator) as conn,
            ):
                if tenant_id is not None:
                    status = await _tenant_status(conn, tenant_id)
                    if status is None:
                        raise NotFoundError("tenant")
                    if status in {TenantStatus.DELETED, TenantStatus.PURGED} and not lifecycle:
                        raise ConflictError("tenant is deleted")
                current = Change(conn, target_id=target_id)
                yield current
                if current.events:
                    # The Postgres backstop for invalidation (migration 0007): replicas that
                    # miss the pub/sub event see the epoch move within one poll interval.
                    await conn.execute(
                        "UPDATE nexus.control_epoch SET epoch = epoch + 1, changed_at = now()"
                    )
                await audit.append(
                    conn, actor, action=action, tenant_id=tenant_id, outcome="ok",
                    target_type=target_type, target_id=current.target_id,
                    details=current.details,
                )  # fmt: skip
        except RefusedError as error:
            await self.deny(actor, error.permission, tenant_id)
            raise
        except Exception as error:
            await self.record(
                actor, action=action, tenant_id=tenant_id, outcome="error",
                target_type=target_type, target_id=target_id,
                details={"error": type(error).__name__},
            )  # fmt: skip
            raise
        for event in current.events:
            await self.publish(event)

    async def record(
        self,
        actor: Actor | None,
        *,
        action: str,
        tenant_id: uuid.UUID | None,
        outcome: str,
        target_type: str | None = None,
        target_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """A standalone audit record (refusals and failed changes). Best effort: a failure to
        record is logged, and the caller's outcome stands."""
        try:
            async with self._database.operator_transaction() as conn:
                await audit.append(
                    conn, actor, action=action, tenant_id=tenant_id, outcome=outcome,
                    target_type=target_type, target_id=target_id, details=details,
                )  # fmt: skip
        except Exception:
            log.warning("could not write an audit record", extra={"nexus": {"action": action}})

    async def deny(self, actor: Actor, permission: Permission, tenant_id: uuid.UUID | None) -> None:
        await self.record(
            actor, action="admin.denied", tenant_id=tenant_id, outcome="denied",
            details={"permission": permission.value},
        )  # fmt: skip

    async def publish(self, event: Event) -> None:
        if self._bus is not None:
            await self._bus.publish(event)

    # Credentials --------------------------------------------------------------------------
    async def mint(
        self,
        actor: Actor,
        *,
        role: Role,
        tenant_id: uuid.UUID | None,
        name: str,
        expires_at: datetime,
    ) -> IssuedCredential:
        now = self._clock()
        if not now < expires_at <= now + timedelta(days=MAX_CREDENTIAL_DAYS):
            msg = f"expires_at must be within {MAX_CREDENTIAL_DAYS} days"
            raise ValueError(msg)
        issued = issue_key(self._env, self._peppers, admin=True)
        credential_id = uuid.uuid4()
        async with self.change(
            actor, action="credential.create", tenant_id=tenant_id,
            target_type="credential", target_id=str(credential_id),
        ) as change:  # fmt: skip
            await change.connection.execute(
                "INSERT INTO nexus.admin_credential (id, tenant_id, role, name, prefix, hash, "
                "pepper_id, created_by, created_at, expires_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
                credential_id, tenant_id, role.value, name, issued.prefix, issued.hash,
                issued.pepper_id, actor.credential_id, now, expires_at,
            )  # fmt: skip
            change.details |= {"role": role.value, "expires_at": expires_at.isoformat()}
        return IssuedCredential(credential_id, role, tenant_id, expires_at, issued.plaintext)

    async def credentials(self, actor: Actor, tenant_id: uuid.UUID | None) -> list[dict[str, Any]]:
        async with self._reader(actor, tenant_id) as conn:
            rows = await conn.fetch(
                "SELECT id, tenant_id, role, name, prefix, created_by, created_at, expires_at, "
                "revoked_at FROM nexus.admin_credential WHERE tenant_id IS NOT DISTINCT FROM $1 "
                "ORDER BY created_at DESC LIMIT 500",
                tenant_id,
            )
        return [_jsonable(dict(r)) for r in rows]

    async def credential_tenant(self, credential_id: uuid.UUID) -> tuple[bool, uuid.UUID | None]:
        """(exists, tenant) of a credential, looked up in operator context for the RBAC check."""
        async with unavailable_as_error(), self._database.operator_transaction() as conn:
            row = await conn.fetchrow(
                "SELECT tenant_id FROM nexus.admin_credential WHERE id = $1", credential_id
            )
        return (row is not None, None if row is None else row["tenant_id"])

    async def revoke_credential(
        self, actor: Actor, credential_id: uuid.UUID, tenant_id: uuid.UUID | None
    ) -> None:
        async with self.change(
            actor, action="credential.revoke", tenant_id=tenant_id,
            target_type="credential", target_id=str(credential_id),
        ) as change:  # fmt: skip
            # Credentials minted by this one, transitively, go with it: a stolen credential
            # cannot outlive its revocation through a successor it created.
            revoked = await change.connection.fetch(
                "WITH RECURSIVE lineage(id) AS ("
                " SELECT id FROM nexus.admin_credential WHERE id = $1"
                "  AND tenant_id IS NOT DISTINCT FROM $2"
                " UNION SELECT c.id FROM nexus.admin_credential c JOIN lineage l"
                "  ON c.created_by = l.id) "
                "UPDATE nexus.admin_credential SET revoked_at = now() "
                "WHERE id IN (SELECT id FROM lineage) AND revoked_at IS NULL RETURNING id",
                credential_id,
                tenant_id,
            )
            if credential_id not in {r["id"] for r in revoked}:
                raise NotFoundError("credential")
            change.details["revoked"] = len(revoked)

    # Tenants and projects -----------------------------------------------------------------
    async def create_tenant(
        self,
        actor: Actor,
        *,
        name: str,
        classification_floor: PrivacyTier,
        allowed_regions: tuple[str, ...],
    ) -> uuid.UUID:
        tenant_id = uuid.uuid4()
        try:
            async with self.change(
                actor, action="tenant.create", tenant_id=None,
                target_type="tenant", target_id=str(tenant_id),
            ) as change:  # fmt: skip
                await change.connection.execute(
                    "INSERT INTO nexus.tenant (id, name, classification_floor, allowed_regions) "
                    "VALUES ($1, $2, $3, $4)",
                    tenant_id, name, classification_floor.value, list(allowed_regions),
                )  # fmt: skip
                change.details |= {
                    "classification_floor": classification_floor.value,
                    "allowed_regions": list(allowed_regions),
                }
        except asyncpg.UniqueViolationError as error:
            raise ConflictError("tenant name exists") from error
        return tenant_id

    async def tenants(self, *, limit: int, offset: int) -> list[dict[str, Any]]:
        async with unavailable_as_error(), self._database.operator_transaction() as conn:
            rows = await conn.fetch(
                "SELECT id, name, status, classification_floor, allowed_regions, created_at "
                "FROM nexus.tenant ORDER BY created_at, id LIMIT $1 OFFSET $2",
                limit,
                offset,
            )
        return [_jsonable(dict(r)) for r in rows]

    async def tenant(self, actor: Actor, tenant_id: uuid.UUID) -> dict[str, Any]:
        async with self._reader(actor, tenant_id) as conn:
            row = await conn.fetchrow(
                "SELECT id, name, status, status_changed_at, classification_floor, "
                "allowed_regions, allowed_models, usage_retention_days, rate_limit_mode, "
                "created_at FROM nexus.tenant WHERE id = $1",
                tenant_id,
            )
            if row is None:
                raise NotFoundError("tenant")
            summary = await conn.fetchrow(
                "SELECT "
                "(SELECT count(*) FROM nexus.project WHERE tenant_id = $1 "
                " AND status = 'active') AS projects, "
                "(SELECT count(*) FROM nexus.api_key WHERE tenant_id = $1 AND revoked_at IS NULL "
                " AND (expires_at IS NULL OR expires_at > now())) AS active_keys, "
                "(SELECT count(*) FROM nexus.api_key WHERE tenant_id = $1 "
                " AND revoked_at IS NOT NULL) AS revoked_keys, "
                "(SELECT count(*) FROM nexus.admin_credential WHERE tenant_id = $1 "
                " AND revoked_at IS NULL AND expires_at > now()) AS active_credentials, "
                "(SELECT count(*) FROM nexus.route_active WHERE tenant_id = $1) AS active_routes, "
                "(SELECT count(DISTINCT (scope, scope_id)) FROM nexus.budget "
                " WHERE tenant_id = $1) AS budgets, "
                "(SELECT count(*) FROM nexus.rate_limit WHERE tenant_id = $1) AS limit_rows",
                tenant_id,
            )
        if summary is None:  # an aggregate always returns one row
            msg = "governance summary returned no row"
            raise RuntimeError(msg)
        return _jsonable(dict(row)) | {"governance": _jsonable(dict(summary))}

    async def transition(self, actor: Actor, tenant_id: uuid.UUID, verb: str) -> TenantStatus:
        allowed_from, target = TRANSITIONS[verb]
        async with self.change(
            actor, action=f"tenant.{verb}", tenant_id=tenant_id,
            target_type="tenant", target_id=str(tenant_id), lifecycle=True,
        ) as change:  # fmt: skip
            result = await change.connection.execute(
                "UPDATE nexus.tenant SET status = $2, status_changed_at = now() "
                "WHERE id = $1 AND status = ANY($3::text[])",
                tenant_id,
                target.value,
                [s.value for s in allowed_from],
            )
            if result != "UPDATE 1":
                raise ConflictError(f"tenant cannot {verb} from its current status")
            change.details["status"] = target.value
            change.events.append(Event(Kind.TENANT, tenant_id))
        return target

    async def update_tenant(
        self, actor: Actor, tenant_id: uuid.UUID, action: str, values: Mapping[str, Any]
    ) -> None:
        """Set tenant columns (fixed allow-list; the caller authorised each change)."""
        columns = {
            "classification_floor", "allowed_regions", "usage_retention_days", "rate_limit_mode",
        }  # fmt: skip
        if not values or not set(values) <= columns:
            msg = "no or unknown tenant settings"
            raise ValueError(msg)
        names = sorted(values)
        assignments = ", ".join(f"{name} = ${i + 2}" for i, name in enumerate(names))
        async with self.change(
            actor, action=action, tenant_id=tenant_id, target_type="tenant",
            target_id=str(tenant_id),
        ) as change:  # fmt: skip
            await change.connection.execute(
                f"UPDATE nexus.tenant SET {assignments} WHERE id = $1",  # noqa: S608 (allow-listed column names)
                tenant_id,
                *[_db_value(values[n]) for n in names],
            )
            change.details |= {n: _db_value(values[n]) for n in names}
            change.events.append(Event(Kind.TENANT, tenant_id))

    async def change_policy(
        self,
        actor: Actor,
        tenant_id: uuid.UUID,
        *,
        floor: PrivacyTier | None,
        regions: tuple[str, ...] | None,
    ) -> None:
        """Set the privacy floor and/or residency (TN-2, TN-6). Whether this tightens or relaxes
        is decided against the row locked in the same transaction, so a concurrent change cannot
        turn a tenant admin's tightening into a relaxation; relaxing needs the operator."""
        async with self.change(
            actor, action="tenant.policy", tenant_id=tenant_id, target_type="tenant",
            target_id=str(tenant_id),
        ) as change:  # fmt: skip
            row = await change.connection.fetchrow(
                "SELECT classification_floor, allowed_regions FROM nexus.tenant "
                "WHERE id = $1 FOR UPDATE",
                tenant_id,
            )
            if row is None:
                raise NotFoundError("tenant")
            permission = policy_change_permission(
                current_floor=PrivacyTier(row["classification_floor"]),
                new_floor=floor,
                current_regions=tuple(row["allowed_regions"]),
                new_regions=regions,
            )
            if not authorize(actor, permission, tenant_id):
                raise RefusedError(permission)
            values: dict[str, Any] = {}
            if floor is not None:
                values["classification_floor"] = floor.value
            if regions is not None:
                values["allowed_regions"] = list(regions)
            names = sorted(values)
            assignments = ", ".join(f"{name} = ${i + 2}" for i, name in enumerate(names))
            await change.connection.execute(
                f"UPDATE nexus.tenant SET {assignments} WHERE id = $1",  # noqa: S608 (fixed names)
                tenant_id,
                *[values[n] for n in names],
            )
            change.details |= values | {"permission": permission.value}
            change.events.append(Event(Kind.TENANT, tenant_id))

    async def create_project(self, actor: Actor, tenant_id: uuid.UUID, name: str) -> uuid.UUID:
        project_id = uuid.uuid4()
        try:
            async with self.change(
                actor, action="project.create", tenant_id=tenant_id,
                target_type="project", target_id=str(project_id),
            ) as change:  # fmt: skip
                await change.connection.execute(
                    "INSERT INTO nexus.project (id, tenant_id, name) VALUES ($1, $2, $3)",
                    project_id,
                    tenant_id,
                    name,
                )
        except asyncpg.UniqueViolationError as error:
            raise ConflictError("project name exists") from error
        return project_id

    async def archive_project(
        self, actor: Actor, tenant_id: uuid.UUID, project_id: uuid.UUID
    ) -> None:
        async with self.change(
            actor, action="project.archive", tenant_id=tenant_id,
            target_type="project", target_id=str(project_id),
        ) as change:  # fmt: skip
            result = await change.connection.execute(
                "UPDATE nexus.project SET status = 'archived', archived_at = now() "
                "WHERE id = $1 AND status = 'active'",
                project_id,
            )
            if result != "UPDATE 1":
                raise NotFoundError("project")
            change.events.append(Event(Kind.TENANT, tenant_id))  # its keys stop working

    async def projects(self, actor: Actor, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
        async with self._reader(actor, tenant_id) as conn:
            rows = await conn.fetch(
                "SELECT id, name, status, created_at, archived_at FROM nexus.project "
                "ORDER BY created_at, id LIMIT 1000"
            )
        return [_jsonable(dict(r)) for r in rows]

    async def owns(self, tenant_id: uuid.UUID, kind: str, ident: uuid.UUID) -> bool:
        """Whether a project or key exists in the tenant (RLS makes others invisible)."""
        table = {"project": "nexus.project", "key": "nexus.api_key"}[kind]
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            found = await conn.fetchval(f"SELECT 1 FROM {table} WHERE id = $1", ident)  # noqa: S608 (fixed table names)
        return found is not None

    # Keys ---------------------------------------------------------------------------------
    async def keys(self, actor: Actor, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
        async with self._reader(actor, tenant_id) as conn:
            rows = await conn.fetch(
                "SELECT id, project_id, prefix, classification_floor, allowed_models, "
                "expires_at, revoked_at, created_at FROM nexus.api_key "
                "ORDER BY created_at DESC, id LIMIT 1000"
            )
        return [_jsonable(dict(r)) for r in rows]

    async def rotate_key(
        self,
        actor: Actor,
        tenant_id: uuid.UUID,
        key_id: uuid.UUID,
        *,
        keys: Any,  # noqa: ANN401 (nexus.auth.admin.KeyService on this database)
        grace: timedelta,
    ) -> Any:  # noqa: ANN401 (nexus.auth.admin.CreatedKey)
        """Issue a successor with the same scope, floor, allow-list, expiry, limits and key
        budget limit, and bring the old key's expiry forward to now + grace (one transaction).
        The key budget's limit is split, not copied: the old key keeps what it has already
        used or reserved (it can spend no more), the successor gets the remainder, so the pair
        never exceeds the limit; both stay under the tenant and project budgets."""
        now = self._clock()
        async with self.change(
            actor, action="key.rotate", tenant_id=tenant_id, target_type="key",
            target_id=str(key_id),
        ) as change:  # fmt: skip
            conn = change.connection
            old = await conn.fetchrow(
                "SELECT project_id, classification_floor, allowed_models, expires_at, revoked_at "
                "FROM nexus.api_key WHERE id = $1 FOR UPDATE",
                key_id,
            )
            if old is None or old["revoked_at"] is not None:
                raise NotFoundError("key")
            if old["expires_at"] is not None and old["expires_at"] <= now:
                raise ConflictError("key already expired")
            created = await keys.create(
                tenant_id,
                project_id=old["project_id"],
                classification_floor=PrivacyTier(old["classification_floor"]),
                allowed_models=tuple(old["allowed_models"]),
                expires_at=old["expires_at"],
            )
            cutoff = now + grace
            if old["expires_at"] is None or old["expires_at"] > cutoff:
                await conn.execute(
                    "UPDATE nexus.api_key SET expires_at = $2 WHERE id = $1", key_id, cutoff
                )
            await conn.execute(
                "INSERT INTO nexus.rate_limit (tenant_id, api_key_id, requests_per_minute, "
                "tokens_per_minute, max_concurrency) SELECT tenant_id, $2, requests_per_minute, "
                "tokens_per_minute, max_concurrency FROM nexus.rate_limit WHERE api_key_id = $1",
                key_id,
                created.id,
            )
            await conn.execute("SELECT nexus.budget_roll_over($1, $2)", tenant_id, now.date())
            split = await conn.fetchrow(
                "SELECT period_start, limit_usd, spent + reserved AS used, mode, "
                "soft_alert_ratio FROM nexus.budget WHERE scope = 'key' AND scope_id = $1 "
                "AND period_start = date_trunc('month', $2::timestamptz AT TIME ZONE 'UTC')::date "
                "FOR UPDATE",
                key_id,
                now,
            )
            if split is not None:
                await conn.execute(
                    "UPDATE nexus.budget SET limit_usd = $3, updated_at = now() "
                    "WHERE scope = 'key' AND scope_id = $1 AND period_start = $2",
                    key_id, split["period_start"], min(split["used"], split["limit_usd"]),
                )  # fmt: skip
            if split is not None:
                await conn.execute(
                    "INSERT INTO nexus.budget (tenant_id, period_start, scope, scope_id, "
                    "limit_usd, mode, soft_alert_ratio) VALUES ($1, $2, 'key', $3, "
                    "GREATEST($4::numeric - $5::numeric, 0), $6, $7)",
                    tenant_id, split["period_start"], created.id, split["limit_usd"],
                    split["used"], split["mode"], split["soft_alert_ratio"],
                )  # fmt: skip
                # Next period the successor has the configured limit again (rollover copies
                # the latest row, which would otherwise carry the remainder forward).
                await conn.execute(
                    "INSERT INTO nexus.budget (tenant_id, period_start, scope, scope_id, "
                    "limit_usd, mode, soft_alert_ratio) VALUES ($1, ($2::date + interval "
                    "'1 month')::date, 'key', $3, $4, $5, $6)",
                    tenant_id, split["period_start"], created.id, split["limit_usd"],
                    split["mode"], split["soft_alert_ratio"],
                )  # fmt: skip
            change.details |= {"successor": str(created.id), "old_expires_at": cutoff.isoformat()}
            change.events.append(Event(Kind.KEY, key_id))
            change.events.append(Event(Kind.TENANT, tenant_id))
        return created

    async def deployment_capacity(
        self, actor: Actor, alias: str, values: Mapping[str, Any]
    ) -> None:
        columns = {"max_concurrency", "tokens_per_minute", "enabled"}
        if not values or not set(values) <= columns:
            msg = "no or unknown deployment settings"
            raise ValueError(msg)
        names = sorted(values)
        assignments = ", ".join(f"{name} = ${i + 2}" for i, name in enumerate(names))
        async with self.change(
            actor, action="deployment.capacity", tenant_id=None, target_type="deployment",
            target_id=alias,
        ) as change:  # fmt: skip
            result = await change.connection.execute(
                f"UPDATE nexus.model_deployment SET {assignments} "  # noqa: S608 (allow-listed columns)
                "WHERE tenant_id IS NULL AND alias = $1",
                alias,
                *[values[n] for n in names],
            )
            if result != "UPDATE 1":
                raise NotFoundError("deployment")
            change.details |= {n: values[n] for n in names}
            change.events.append(Event(Kind.DEPLOYMENT))

    # Reports ------------------------------------------------------------------------------
    async def usage(
        self, actor: Actor, tenant_id: uuid.UUID, *, since: date, until: date, group: str
    ) -> list[dict[str, Any]]:
        if group not in USAGE_GROUPS:
            msg = f"group must be one of {sorted(USAGE_GROUPS)}"
            raise ValueError(msg)
        if not since < until or (until - since).days > MAX_REPORT_DAYS:
            msg = f"need since < until, at most {MAX_REPORT_DAYS} days apart"
            raise ValueError(msg)
        expression = USAGE_GROUPS[group]
        async with self._reader(actor, tenant_id) as conn:
            rows = await conn.fetch(
                f"SELECT {expression} AS key, count(*) AS requests, "  # noqa: S608 (allow-listed expression)
                "count(*) FILTER (WHERE status <> 'ok') AS errors, "
                "coalesce(sum(in_tokens), 0) AS input_tokens, "
                "coalesce(sum(out_tokens), 0) AS output_tokens, "
                "coalesce(sum(cost_usd), 0) AS cost_usd, "
                "count(*) FILTER (WHERE usage_estimated) AS estimated, "
                # Latency of successful requests only: refusals and upstream errors return
                # early and would flatter the percentiles.
                "percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) "
                "FILTER (WHERE status = 'ok') AS latency_p50_ms, "
                "percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) "
                "FILTER (WHERE status = 'ok') AS latency_p95_ms "
                "FROM nexus.request_log WHERE tenant_id = $1 AND ts >= $2 AND ts < $3 "
                "GROUP BY 1 ORDER BY 1 LIMIT 1000",
                tenant_id,
                datetime(since.year, since.month, since.day, tzinfo=UTC),
                datetime(until.year, until.month, until.day, tzinfo=UTC),
            )
        return [_jsonable(dict(r)) for r in rows]

    async def audit_records(
        self, actor: Actor, tenant_id: uuid.UUID | None, *, after: int, limit: int
    ) -> list[dict[str, Any]]:
        async with self._reader(actor, tenant_id) as conn:
            rows = await conn.fetch(
                audit.SELECT_RECORDS + " WHERE seq > $1 AND ($2::uuid IS NULL OR tenant_id = $2) "
                "ORDER BY seq LIMIT $3",
                after,
                tenant_id,
                limit,
            )
        return [audit.as_view(audit.record_of(r)) for r in rows]

    async def verify_audit(self, *, batch: int = 5000) -> dict[str, Any]:
        """Recompute the whole chain (operator). Returns the first broken sequence, if any."""
        async with unavailable_as_error(), self._database.operator_transaction() as conn:
            anchor = await conn.fetchrow("SELECT first_seq, prev_hash FROM nexus.audit_anchor")
            if anchor is None:  # the migration seeds exactly one anchor row
                return {"ok": False, "first_broken_seq": None, "checked": 0, "anchor": "missing"}
            first, previous = anchor["first_seq"], bytes(anchor["prev_hash"])
            expected, checked = first, 0
            while True:
                rows = await conn.fetch(
                    audit.SELECT_RECORDS + " WHERE seq >= $1 ORDER BY seq LIMIT $2",
                    expected,
                    batch,
                )
                if not rows:
                    break
                records = [audit.record_of(r) for r in rows]
                broken = audit.verify_chain(expected, previous, records)
                if broken is not None:
                    return {"ok": False, "first_broken_seq": broken, "checked": checked}
                checked += len(records)
                expected, previous = records[-1].seq + 1, records[-1].hash
        return {"ok": True, "first_seq": first, "checked": checked}

    @asynccontextmanager
    async def _reader(self, actor: Actor, tenant_id: uuid.UUID | None) -> AsyncIterator[Connection]:
        if tenant_id is None:
            async with unavailable_as_error(), self._database.operator_transaction() as conn:
                yield conn
            return
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            if actor.role is Role.OPERATOR:
                await conn.execute("SELECT set_config('nexus.operator', 'on', true)")
            yield conn


async def _tenant_status(conn: Connection, tenant_id: uuid.UUID) -> TenantStatus | None:
    status = await conn.fetchval("SELECT status FROM nexus.tenant WHERE id = $1", tenant_id)
    return None if status is None else TenantStatus(status)


def _db_value(value: object) -> object:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, tuple):
        return list(value)
    return value


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, uuid.UUID):
            out[key] = str(value)
        elif isinstance(value, datetime | date):
            out[key] = value.isoformat()
        elif isinstance(value, Decimal):
            out[key] = str(value)
        elif isinstance(value, list):
            out[key] = [str(v) if isinstance(v, uuid.UUID) else v for v in value]
        else:
            out[key] = value
    return out
