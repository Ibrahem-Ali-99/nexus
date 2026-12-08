"""Postgres access for request-serving code (SECURITY §5).

The gateway connects as the non-owner role ``nexus_app`` through the connection pooler. Every
query on tenant data runs inside :meth:`Database.tenant_transaction`, which sets the tenant
context transaction-locally, so a pooled connection never carries one tenant's context into
another tenant's transaction. Queries are parameterised; no SQL is built from input.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import asyncpg
from asyncpg.pool import PoolConnectionProxy

if TYPE_CHECKING:  # the proxy is generic only in the type stubs
    Connection = PoolConnectionProxy[asyncpg.Record]
else:
    Connection = PoolConnectionProxy

PRIVACY_TIERS: tuple[str, ...] = ("public", "zdr", "restricted")


class StoreUnavailableError(Exception):
    """Postgres (or the pooler) could not serve a read needed for request handling."""


@asynccontextmanager
async def unavailable_as_error() -> AsyncIterator[None]:
    """Translate driver and network failures into :class:`StoreUnavailableError`."""
    try:
        yield
    except asyncpg.IntegrityConstraintViolationError:
        # A data conflict (unique, foreign key, check) is the caller's to handle, not an outage.
        raise
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
        raise StoreUnavailableError(type(error).__name__) from error


@dataclass(frozen=True)
class KeyRecord:
    """Principal fields returned by ``nexus.auth_lookup`` (no other tenant data)."""

    api_key_id: uuid.UUID
    tenant_id: uuid.UUID
    project_id: uuid.UUID | None
    hash: bytes
    pepper_id: int
    key_floor: str
    tenant_floor: str
    allowed_regions: tuple[str, ...]
    allowed_models: tuple[str, ...]
    expires_at: datetime | None
    revoked_at: datetime | None
    tenant_allowed_models: tuple[str, ...] = ()
    # M4 rate limits (None = no limit): requests/min, tokens/min, max concurrency.
    tenant_limits: tuple[int | None, int | None, int | None] = (None, None, None)
    key_limits: tuple[int | None, int | None, int | None] = (None, None, None)
    strict_limits: bool = False  # tenant refuses (503) rather than degrade while Valkey is down


# An admin change (nexus.governance) runs its store calls and its audit record in one
# transaction: inside ``Database.joined``, ``tenant_transaction`` on the same database and tenant
# yields that transaction's connection instead of opening another. Any other tenant raises.
_JOINED: ContextVar[tuple[int, uuid.UUID | None, Connection] | None] = ContextVar(
    "nexus_joined_transaction", default=None
)


class CrossTenantWriteError(RuntimeError):
    """A store call inside a tenant's change addressed another tenant: a defect, refused."""


class Database:
    """Pool of ``nexus_app`` connections. Prepared-statement caching is disabled because the
    transaction-mode pooler may hand each transaction a different server connection."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str, *, min_size: int = 2, max_size: int = 20) -> Database:
        pool = await asyncpg.create_pool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            statement_cache_size=0,
            command_timeout=10,
        )
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def tenant_transaction(self, tenant_id: uuid.UUID) -> AsyncIterator[Connection]:
        """A transaction whose row-level security context is exactly ``tenant_id``.

        BEGIN and the tenant context go to the server in one simple-query round trip (with the
        statement cache off, a parameterised ``set_config`` would cost two more). This is the
        only interpolated value: it must be a ``uuid.UUID``, whose text form is hex digits and
        dashes, so it cannot carry SQL.
        """
        # Rebuilt from its integer (anything but a UUID fails here), so no subclass or string
        # controls the text that is interpolated.
        canonical = uuid.UUID(int=tenant_id.int)
        joined = _JOINED.get()
        if joined is not None and joined[0] == id(self):
            if joined[1] != canonical:
                raise CrossTenantWriteError
            yield joined[2]
            return
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"BEGIN; SELECT set_config('nexus.tenant_id', '{canonical}', true)"
            )
            try:
                yield connection
            except BaseException:
                with contextlib.suppress(Exception):
                    await connection.execute("ROLLBACK")
                raise
            await connection.execute("COMMIT")

    @asynccontextmanager
    async def joined(
        self, tenant_id: uuid.UUID | None, *, operator: bool = False
    ) -> AsyncIterator[Connection]:
        """One transaction (tenant context, operator context, or both) that store calls on
        this database for the same tenant join (see ``_JOINED``)."""
        if tenant_id is not None:
            opener = self.tenant_transaction(tenant_id)
        elif operator:
            opener = self.operator_transaction()
        else:
            msg = "a joined transaction needs a tenant or the operator context"
            raise ValueError(msg)
        async with opener as connection:
            if operator and tenant_id is not None:
                await connection.execute("SELECT set_config('nexus.operator', 'on', true)")
            tenant = None if tenant_id is None else uuid.UUID(int=tenant_id.int)
            token = _JOINED.set((id(self), tenant, connection))
            try:
                yield connection
            finally:
                _JOINED.reset(token)

    @asynccontextmanager
    async def operator_transaction(self) -> AsyncIterator[Connection]:
        """Admin role only: a transaction marked as an operator's (``nexus.operator_context``),
        for platform-wide control-plane rows. Defence in depth behind the RBAC check."""
        async with self._pool.acquire() as connection:
            await connection.execute("BEGIN; SELECT set_config('nexus.operator', 'on', true)")
            try:
                yield connection
            except BaseException:
                with contextlib.suppress(Exception):
                    await connection.execute("ROLLBACK")
                raise
            await connection.execute("COMMIT")

    @asynccontextmanager
    async def no_tenant_transaction(self) -> AsyncIterator[Connection]:
        """A transaction without tenant context: tenant tables return no rows."""
        async with self._pool.acquire() as connection, connection.transaction():
            yield connection

    async def auth_lookup(self, prefix: str) -> KeyRecord | None:
        async with unavailable_as_error(), self.no_tenant_transaction() as connection:
            row = await connection.fetchrow("SELECT * FROM nexus.auth_lookup($1)", prefix)
        if row is None:
            return None
        return KeyRecord(
            api_key_id=row["api_key_id"],
            tenant_id=row["tenant_id"],
            project_id=row["project_id"],
            hash=bytes(row["hash"]),
            pepper_id=row["pepper_id"],
            key_floor=row["key_floor"],
            tenant_floor=row["tenant_floor"],
            allowed_regions=tuple(row["allowed_regions"]),
            allowed_models=tuple(row["allowed_models"]),
            expires_at=row["expires_at"],
            revoked_at=row["revoked_at"],
            tenant_allowed_models=tuple(row["tenant_allowed_models"]),
            tenant_limits=(row["tenant_rpm"], row["tenant_tpm"], row["tenant_concurrency"]),
            key_limits=(row["key_rpm"], row["key_tpm"], row["key_concurrency"]),
            strict_limits=row["rate_limit_mode"] == "strict",
        )

    async def ping(self) -> bool:
        async with self._pool.acquire() as connection:
            return bool(await connection.fetchval("SELECT true"))
