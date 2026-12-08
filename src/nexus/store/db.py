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
