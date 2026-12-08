"""Resolve a bearer key to a principal (AC-1). Every failure looks the same to the caller."""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from nexus.auth.keys import InvalidKeyFormatError, Peppers, parse_key, verify_secret
from nexus.metering.limits import Limits
from nexus.store.db import KeyRecord
from nexus.tiers import PrivacyTier, max_tier


class AuthenticationError(Exception):
    """Missing, malformed, unknown, revoked or expired key (deliberately indistinguishable)."""


@dataclass(frozen=True)
class Principal:
    tenant_id: uuid.UUID
    project_id: uuid.UUID | None
    api_key_id: uuid.UUID
    classification_floor: PrivacyTier  # max(tenant floor, key floor)
    allowed_regions: tuple[str, ...]
    allowed_models: tuple[str, ...]  # the key's allow-list
    tenant_allowed_models: tuple[str, ...] = ()  # the tenant's allow-list (M3a)
    tenant_limits: Limits = field(default_factory=Limits)  # M4 rate/concurrency limits (AC-2)
    key_limits: Limits = field(default_factory=Limits)
    strict_limits: bool = False  # RL-6 opt-out: refuse while the shared limiter is down


KeyLookup = Callable[[str], Awaitable[KeyRecord | None]]


class Authenticator:
    """Verifies keys against ``auth_lookup`` with a short in-process cache.

    The cache is keyed by a SHA-256 of the presented key (never the key itself) and holds
    only successful verifications. Its TTL bounds how long a revoked key stays usable on other
    replicas until pub/sub revocation arrives with Redis (documented M1 limitation); revocation
    through this process is applied immediately via :meth:`invalidate_key`.
    """

    def __init__(
        self,
        lookup: KeyLookup,
        peppers: Peppers,
        *,
        env: str,
        ttl_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        fresh: Callable[[], bool] = lambda: True,
    ) -> None:
        self._lookup = lookup
        self._peppers = peppers
        self._env = env
        self._ttl = ttl_seconds
        self._clock = clock
        self._cache: dict[bytes, tuple[float, Principal, datetime | None]] = {}
        # False while cross-replica revocation is not guaranteed (ADR-023): bypass the cache.
        self._fresh = fresh
        # Bumped by every invalidation; a read that started before one is not cached (it may
        # hold the state the invalidation was about).
        self._generation = 0

    async def authenticate(self, authorization: str | None) -> Principal:
        if authorization is None or not authorization.startswith("Bearer "):
            raise AuthenticationError
        presented = authorization.removeprefix("Bearer ").strip()
        cache_key = hashlib.sha256(presented.encode("utf-8", "surrogatepass")).digest()
        now = self._clock()
        cached = self._cache.get(cache_key) if self._fresh() else None
        if cached is not None:
            expires, principal, key_expiry = cached
            if now < expires and not _expired(key_expiry):
                return principal
            del self._cache[cache_key]
        try:
            parsed = parse_key(presented)
        except InvalidKeyFormatError as error:
            raise AuthenticationError from error
        if parsed.env != self._env:
            raise AuthenticationError
        generation = self._generation
        record = await self._lookup(parsed.prefix)
        if record is None:
            raise AuthenticationError
        if not verify_secret(self._peppers, record.pepper_id, parsed.secret, record.hash):
            raise AuthenticationError
        if record.revoked_at is not None or _expired(record.expires_at):
            raise AuthenticationError
        principal = Principal(
            tenant_id=record.tenant_id,
            project_id=record.project_id,
            api_key_id=record.api_key_id,
            classification_floor=max_tier(
                PrivacyTier(record.tenant_floor), PrivacyTier(record.key_floor)
            ),
            allowed_regions=record.allowed_regions,
            allowed_models=record.allowed_models,
            tenant_allowed_models=record.tenant_allowed_models,
            tenant_limits=Limits(*record.tenant_limits),
            key_limits=Limits(*record.key_limits),
            strict_limits=record.strict_limits,
        )
        if self._ttl > 0 and generation == self._generation:
            self._cache[cache_key] = (now + self._ttl, principal, record.expires_at)
        return principal

    def invalidate_tenant(self, tenant_id: uuid.UUID) -> None:
        """Drop cached principals of a tenant whose allow-list or floors changed."""
        self._generation += 1
        for cache_key in [k for k, v in self._cache.items() if v[1].tenant_id == tenant_id]:
            del self._cache[cache_key]

    def invalidate_all(self) -> None:
        self._generation += 1
        self._cache.clear()

    def invalidate_key(self, api_key_id: uuid.UUID) -> None:
        self._generation += 1
        for cache_key in [k for k, v in self._cache.items() if v[1].api_key_id == api_key_id]:
            del self._cache[cache_key]


def _expired(expires_at: datetime | None) -> bool:
    return expires_at is not None and expires_at <= datetime.now(UTC)
