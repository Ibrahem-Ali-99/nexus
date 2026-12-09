"""Per-tenant and per-key rate and concurrency limits (AC-2, RL-6).

Requests per minute and tokens per minute are fixed one-minute windows; concurrency is a set of
leased slots (a sorted set scored by lease expiry, so a crashed replica's slots free themselves).
All scopes of one request are checked and taken in a single Lua script, so a request either
takes every counter or none, atomically across replicas.

When Redis is unreachable the limiter degrades to an in-process limiter whose limits are the
configured ones divided by the replica count (RL-6), and retries Redis after a short pause
instead of paying a connection timeout on every request. Rate limits protect capacity; they are
not the budget (hard budgets are enforced by the Postgres ledger and never degrade open).

Known approximation: a fixed window admits up to twice the per-minute limit across a window
boundary. Tokens are counted at admission from the input bound plus the requested output cap.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from nexus.store.db import Database, unavailable_as_error

log = logging.getLogger(__name__)

WINDOW_SECONDS = 60


@dataclass(frozen=True)
class Limits:
    requests_per_minute: int | None = None
    tokens_per_minute: int | None = None
    max_concurrency: int | None = None

    @property
    def empty(self) -> bool:
        return (
            self.requests_per_minute is None
            and self.tokens_per_minute is None
            and self.max_concurrency is None
        )


class LimitKind(StrEnum):
    REQUESTS = "requests"
    TOKENS = "tokens"
    CONCURRENCY = "concurrency"
    TOO_LARGE = "too_large"  # one request needs more tokens than the per-minute limit allows
    UNAVAILABLE = "unavailable"  # strict mode: the shared limiter is unreachable


@dataclass(frozen=True)
class Scope:
    name: str  # "tenant" or "key" (metrics label)
    ident: str  # tenant id or "<tenant id>:<key id>" (keys are namespaced by tenant)
    limits: Limits


@dataclass(frozen=True)
class Admission:
    allowed: bool
    scope: str | None = None
    kind: LimitKind | None = None
    retry_after: float = 0.0
    slot: Slot | None = None
    degraded: bool = False


@dataclass(frozen=True)
class Slot:
    """Concurrency slots held by one request; release them when it ends."""

    member: str
    keys: tuple[str, ...]
    local: bool


# Redis EVAL runs only the two constant scripts below; every request-derived value (scope ids
# are UUIDs, the member is random) is passed as KEYS/ARGV data, never spliced into script text.
class RedisLike(Protocol):
    def eval(self, script: str, numkeys: int, *args: Any) -> Any: ...  # noqa: ANN401 (awaitable)


# KEYS: for each scope, three keys (requests window, tokens window, concurrency zset).
# ARGV: now_ms, window_end_ms, lease_ms, member, tokens, then per scope rpm tpm conc (0 = none).
_ADMIT = """
local now = tonumber(ARGV[1])
local window_end = tonumber(ARGV[2])
local lease = tonumber(ARGV[3])
local member = ARGV[4]
local tokens = tonumber(ARGV[5])
local n = #KEYS / 3
for i = 0, n - 1 do
  local rpm = tonumber(ARGV[6 + i * 3])
  local tpm = tonumber(ARGV[7 + i * 3])
  local conc = tonumber(ARGV[8 + i * 3])
  if tpm > 0 and tokens > tpm then
    return {0, i, 4, 0}
  end
  if rpm > 0 and (tonumber(redis.call('GET', KEYS[i * 3 + 1]) or '0') + 1) > rpm then
    return {0, i, 1, window_end - now}
  end
  if tpm > 0 and (tonumber(redis.call('GET', KEYS[i * 3 + 2]) or '0') + tokens) > tpm then
    return {0, i, 2, window_end - now}
  end
  if conc > 0 then
    redis.call('ZREMRANGEBYSCORE', KEYS[i * 3 + 3], '-inf', now)
    if redis.call('ZCARD', KEYS[i * 3 + 3]) >= conc then
      return {0, i, 3, 1000}
    end
  end
end
local ttl = math.max(window_end - now, 1) + 1000
for i = 0, n - 1 do
  if tonumber(ARGV[6 + i * 3]) > 0 then
    redis.call('INCR', KEYS[i * 3 + 1]); redis.call('PEXPIRE', KEYS[i * 3 + 1], ttl)
  end
  if tonumber(ARGV[7 + i * 3]) > 0 then
    redis.call('INCRBY', KEYS[i * 3 + 2], tokens); redis.call('PEXPIRE', KEYS[i * 3 + 2], ttl)
  end
  if tonumber(ARGV[8 + i * 3]) > 0 then
    redis.call('ZADD', KEYS[i * 3 + 3], now + lease, member)
    redis.call('PEXPIRE', KEYS[i * 3 + 3], lease + 1000)
  end
end
return {1, -1, 0, 0}
"""

_RELEASE = """
for i = 1, #KEYS do redis.call('ZREM', KEYS[i], ARGV[1]) end
return 1
"""

_KINDS = {
    1: LimitKind.REQUESTS,
    2: LimitKind.TOKENS,
    3: LimitKind.CONCURRENCY,
    4: LimitKind.TOO_LARGE,
}


class _LocalLimiter:
    """Same semantics in one process; used only while Redis is unreachable."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._windows: dict[str, tuple[int, int]] = {}  # key -> (window, count)
        self._slots: dict[str, dict[str, float]] = {}

    def admit(
        self, scopes: list[Scope], divisor: int, member: str, tokens: int, lease: float
    ) -> Admission:
        now = self._clock()
        window = int(now // WINDOW_SECONDS)
        retry = (window + 1) * WINDOW_SECONDS - now

        def scaled(limit: int | None) -> int:
            return 0 if limit is None else max(1, limit // divisor)

        def count(key: str) -> int:
            stored = self._windows.get(key)
            return stored[1] if stored is not None and stored[0] == window else 0

        for scope in scopes:
            rpm, tpm, conc = (
                scaled(scope.limits.requests_per_minute),
                scaled(scope.limits.tokens_per_minute),
                scaled(scope.limits.max_concurrency),
            )
            if (
                scope.limits.tokens_per_minute is not None
                and tokens > scope.limits.tokens_per_minute
            ):
                return Admission(False, scope.name, LimitKind.TOO_LARGE, 0.0, degraded=True)
            if rpm and count(f"r:{scope.ident}") + 1 > rpm:
                return Admission(False, scope.name, LimitKind.REQUESTS, retry, degraded=True)
            if tpm and count(f"t:{scope.ident}") + tokens > tpm:
                return Admission(False, scope.name, LimitKind.TOKENS, retry, degraded=True)
            if conc:
                slots = self._slots.setdefault(scope.ident, {})
                for held in [m for m, expiry in slots.items() if expiry <= now]:
                    del slots[held]
                if len(slots) >= conc:
                    return Admission(False, scope.name, LimitKind.CONCURRENCY, 1.0, degraded=True)
        keys = []
        for scope in scopes:
            if scope.limits.requests_per_minute is not None:
                self._windows[f"r:{scope.ident}"] = (window, count(f"r:{scope.ident}") + 1)
            if scope.limits.tokens_per_minute is not None:
                self._windows[f"t:{scope.ident}"] = (window, count(f"t:{scope.ident}") + tokens)
            if scope.limits.max_concurrency is not None:
                self._slots.setdefault(scope.ident, {})[member] = now + lease
                keys.append(scope.ident)
        slot = Slot(member, tuple(keys), local=True) if keys else None
        return Admission(True, slot=slot, degraded=True)

    def release(self, slot: Slot) -> None:
        for key in slot.keys:
            self._slots.get(key, {}).pop(slot.member, None)


class RateLimiter:
    def __init__(
        self,
        redis: RedisLike | None,
        *,
        replicas: int,
        lease_seconds: float,
        redis_retry_seconds: float = 1.0,
        clock: Callable[[], float] = time.time,
        on_degraded: Callable[[bool], None] | None = None,
    ) -> None:
        self._redis = redis
        self._replicas = max(1, replicas)
        self._lease = lease_seconds
        self._retry = redis_retry_seconds
        self._clock = clock
        self._local = _LocalLimiter(clock)
        self._redis_down_until = 0.0
        self._on_degraded = on_degraded

    async def admit(self, scopes: list[Scope], *, tokens: int, strict: bool = False) -> Admission:
        """Admit against every scope at once. ``strict``: while a configured Valkey is
        unreachable, refuse instead of falling back to per-replica local limits (RL-6 opt-out
        for tenants whose limits must hold exactly across replicas)."""
        scopes = [s for s in scopes if not s.limits.empty]
        if not scopes:
            return Admission(True)
        member = uuid.uuid4().hex
        now = self._clock()
        if self._redis is not None and now >= self._redis_down_until:
            try:
                admission = await self._admit_redis(scopes, member, tokens, now)
            except Exception as error:
                self._degrade(error)
            else:
                self._recover()
                return admission
        if strict and self._redis is not None:
            return Admission(False, scopes[0].name, LimitKind.UNAVAILABLE, 1.0, degraded=True)
        return self._local.admit(scopes, self._replicas, member, tokens, self._lease)

    async def release(self, slot: Slot | None) -> None:
        if slot is None:
            return
        if slot.local or self._redis is None:
            self._local.release(slot)
            return
        try:
            await self._redis.eval(_RELEASE, len(slot.keys), *slot.keys, slot.member)
        except Exception as error:
            log.warning(
                "concurrency slot release failed", extra={"nexus": {"error": type(error).__name__}}
            )

    async def _admit_redis(
        self, scopes: list[Scope], member: str, tokens: int, now: float
    ) -> Admission:
        if self._redis is None:
            raise RuntimeError("no redis client")
        window = int(now // WINDOW_SECONDS)
        window_end_ms = (window + 1) * WINDOW_SECONDS * 1000
        keys: list[str] = []
        args: list[int | str] = [
            int(now * 1000),
            window_end_ms,
            int(self._lease * 1000),
            member,
            tokens,
        ]
        for scope in scopes:
            # One hash tag per tenant: every key of one admission maps to the same slot, so
            # the script also runs on a Redis/Valkey cluster (no CROSSSLOT).
            tag = scope.ident.split(":", 1)[0]
            keys += [
                f"nexus:rl:{{{tag}}}:{scope.ident}:r:{window}",
                f"nexus:rl:{{{tag}}}:{scope.ident}:t:{window}",
                f"nexus:rl:{{{tag}}}:{scope.ident}:c",
            ]
            args += [
                scope.limits.requests_per_minute or 0,
                scope.limits.tokens_per_minute or 0,
                scope.limits.max_concurrency or 0,
            ]
        allowed, index, kind, retry_ms = await self._redis.eval(_ADMIT, len(keys), *keys, *args)
        if int(allowed) != 1:
            scope = scopes[int(index)]
            return Admission(False, scope.name, _KINDS[int(kind)], max(int(retry_ms), 1) / 1000)
        conc_keys = tuple(
            keys[i * 3 + 2] for i, s in enumerate(scopes) if s.limits.max_concurrency is not None
        )
        return Admission(True, slot=Slot(member, conc_keys, local=False) if conc_keys else None)

    def _degrade(self, error: Exception) -> None:
        first = self._redis_down_until == 0.0
        self._redis_down_until = self._clock() + self._retry
        if first:
            log.warning(
                "rate limiter degraded to local limits",
                extra={"nexus": {"error": type(error).__name__, "replicas": self._replicas}},
            )
            if self._on_degraded is not None:
                self._on_degraded(True)

    def _recover(self) -> None:
        if self._redis_down_until != 0.0:
            self._redis_down_until = 0.0
            log.info("rate limiter recovered")
            if self._on_degraded is not None:
                self._on_degraded(False)


def retry_after_header(seconds: float) -> str:
    return str(max(1, math.ceil(seconds)))


class UnknownKeyError(Exception):
    """The key does not exist in the tenant's context."""


class LimitStore:
    """Admin writes of rate limits (tenant-wide when ``api_key_id`` is None), under tenant RLS.

    Takes effect when the principal cache of each replica refreshes (auth-cache TTL); the
    writing replica invalidates its own cache at once.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    async def configured(self, tenant_id: uuid.UUID) -> list[dict[str, object]]:
        """The tenant's configured limits: the tenant-wide row (``api_key_id`` None) and per key."""
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            rows = await conn.fetch(
                "SELECT api_key_id, requests_per_minute, tokens_per_minute, max_concurrency, "
                "updated_at FROM nexus.rate_limit ORDER BY api_key_id NULLS FIRST LIMIT 1000"
            )
        return [
            {
                "api_key_id": None if r["api_key_id"] is None else str(r["api_key_id"]),
                "requests_per_minute": r["requests_per_minute"],
                "tokens_per_minute": r["tokens_per_minute"],
                "max_concurrency": r["max_concurrency"],
                "updated_at": r["updated_at"].isoformat(),
            }
            for r in rows
        ]

    async def set(self, tenant_id: uuid.UUID, api_key_id: uuid.UUID | None, limits: Limits) -> None:
        async with unavailable_as_error(), self._database.tenant_transaction(tenant_id) as conn:
            if api_key_id is not None:
                owned = await conn.fetchval("SELECT 1 FROM nexus.api_key WHERE id = $1", api_key_id)
                if owned is None:
                    raise UnknownKeyError(str(api_key_id))
            await conn.execute(
                "INSERT INTO nexus.rate_limit (tenant_id, api_key_id, requests_per_minute, "
                "tokens_per_minute, max_concurrency) VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (tenant_id, coalesce(api_key_id, "
                "'00000000-0000-0000-0000-000000000000'::uuid)) DO UPDATE SET "
                "requests_per_minute = $3, tokens_per_minute = $4, max_concurrency = $5, "
                "updated_at = now()",
                tenant_id,
                api_key_id,
                limits.requests_per_minute,
                limits.tokens_per_minute,
                limits.max_concurrency,
            )
