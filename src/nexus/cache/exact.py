"""Exact response cache (CA-1, ADR-026) in Valkey: tenant-scoped, keyed-HMAC, AES-GCM.

* **Eligibility** (decided by :func:`cache_eligible`): non-streaming, ``temperature`` exactly 0,
  no tools, a single choice, and the client did not send ``x-nexus-cache: bypass``.
* **Key**: ``nx:c:<tenant>:<generation>:<HMAC>`` where the HMAC (a per-tenant key derived from
  ``NEXUS_CACHE_KEY``) covers the project, the effective classification, the requested model
  or route, the normalised messages and every other request parameter. Keyed, so someone
  reading Valkey cannot confirm a guessed low-entropy prompt by hashing it.
* **Value**: AES-256-GCM under a per-tenant data key (HKDF from the same secret), with the
  cache key as associated data, so an entry moved to another key or tenant fails to decrypt.
  It stores the producing deployment alias, its privacy tier and region; the gateway serves a
  hit only if that deployment is still in the request's *current* eligible candidate list,
  so every policy constraint is re-checked on every hit (ADR-013).
* **Invalidation**: bumping the tenant's generation (O(1)) orphans every entry, which then
  expires by TTL; tenant deletion also deletes the namespace. TTL is at most the configured
  maximum and never above the tenant's retention.
* **Failure**: any Valkey or decryption failure is a miss (logged and counted), never an error
  to the client: the cache is an optimisation (RL-6).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from nexus.telemetry.metrics import GatewayMetrics

log = logging.getLogger("nexus.cache")

MIN_SECRET_BYTES = 32
MAX_ENTRY_BYTES = 1024 * 1024  # larger responses are not cached
_NONCE = 12


@dataclass(frozen=True)
class CachedResponse:
    body: dict[str, Any]
    deployment: str  # the alias that produced it
    tier: str
    region: str
    input_tokens: int
    output_tokens: int


def cache_eligible(body: Mapping[str, Any], *, stream: bool, bypass: bool) -> bool:
    if stream or bypass:
        return False
    temperature = body.get("temperature")
    if isinstance(temperature, bool) or not isinstance(temperature, int | float):
        return False
    return (
        temperature == 0
        and not body.get("tools")
        and not body.get("functions")
        and body.get("n") in (None, 1)
    )


def _derive(secret: bytes, purpose: str, tenant_id: uuid.UUID) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=f"nexus-cache:{purpose}:{tenant_id}".encode(),
    ).derive(secret)


class ExactCache:
    def __init__(
        self,
        backend: Redis,
        secret: bytes,
        *,
        max_ttl_seconds: int,
        metrics: GatewayMetrics | None = None,
    ) -> None:
        if len(secret) < MIN_SECRET_BYTES:
            raise ValueError("NEXUS_CACHE_KEY must decode to at least 32 bytes")
        self._backend = backend
        self._secret = secret
        self._max_ttl = max_ttl_seconds
        self._metrics = metrics
        self._keys: dict[uuid.UUID, tuple[bytes, AESGCM]] = {}

    @classmethod
    def from_base64(
        cls,
        backend: Redis,
        encoded: str,
        *,
        max_ttl_seconds: int,
        metrics: GatewayMetrics | None = None,
    ) -> ExactCache:
        secret = base64.b64decode(encoded, validate=True)
        return cls(backend, secret, max_ttl_seconds=max_ttl_seconds, metrics=metrics)

    def _tenant(self, tenant_id: uuid.UUID) -> tuple[bytes, AESGCM]:
        keys = self._keys.get(tenant_id)
        if keys is None:
            keys = (
                _derive(self._secret, "hmac", tenant_id),
                AESGCM(_derive(self._secret, "dek", tenant_id)),
            )
            self._keys[tenant_id] = keys
        return keys

    def _count(self, outcome: str) -> None:
        if self._metrics is not None:
            self._metrics.cache.labels(outcome).inc()

    async def key(
        self,
        *,
        tenant_id: uuid.UUID,
        project_id: uuid.UUID | None,
        classification: str,
        requested: str,
        body: Mapping[str, Any],
    ) -> str | None:
        """The cache key for a request, or None when the backend is unavailable."""
        mac_key, _ = self._tenant(tenant_id)
        canonical = json.dumps(
            {
                "project": None if project_id is None else str(project_id),
                "classification": classification,
                "model": requested,
                "body": {k: v for k, v in body.items() if k not in {"model", "user", "stream"}},
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        digest = hmac.new(mac_key, canonical, hashlib.sha256).hexdigest()
        try:
            generation = await self._backend.get(f"nx:cg:{tenant_id}")
        except Exception:
            log.warning("cache unavailable", exc_info=True)
            self._count("error")
            return None
        gen = generation.decode() if isinstance(generation, bytes) else str(generation or 0)
        return f"nx:c:{tenant_id}:{gen}:{digest}"

    async def get(self, tenant_id: uuid.UUID, key: str) -> CachedResponse | None:
        _, aead = self._tenant(tenant_id)
        try:
            blob = await self._backend.get(key)
        except Exception:
            log.warning("cache unavailable", exc_info=True)
            self._count("error")
            return None
        if blob is None:
            self._count("miss")
            return None
        try:
            raw = blob if isinstance(blob, bytes) else str(blob).encode()
            plain = aead.decrypt(raw[:_NONCE], raw[_NONCE:], key.encode())
            data = json.loads(plain)
            entry = CachedResponse(
                body=dict(data["body"]),
                deployment=str(data["deployment"]),
                tier=str(data["tier"]),
                region=str(data["region"]),
                input_tokens=int(data["input_tokens"]),
                output_tokens=int(data["output_tokens"]),
            )
        except Exception:  # tampered, foreign or corrupt: a miss
            log.warning("cache entry rejected", extra={"nexus": {"reason": "decrypt_or_parse"}})
            self._count("rejected")
            return None
        return entry

    async def put(
        self, tenant_id: uuid.UUID, key: str, entry: CachedResponse, *, retention_days: int | None
    ) -> None:
        _, aead = self._tenant(tenant_id)
        ttl = self._max_ttl
        if retention_days is not None:
            ttl = min(ttl, retention_days * 86400)
        if ttl <= 0:
            return
        plain = json.dumps(entry.__dict__, sort_keys=True).encode()
        if len(plain) > MAX_ENTRY_BYTES:
            self._count("too_large")
            return
        nonce = os.urandom(_NONCE)
        try:
            await self._backend.set(key, nonce + aead.encrypt(nonce, plain, key.encode()), ex=ttl)
        except Exception:
            log.warning("cache store failed", exc_info=True)
            self._count("error")
            return
        self._count("store")

    async def invalidate(self, tenant_id: uuid.UUID) -> None:
        """Orphan every entry of the tenant (they expire by TTL)."""
        await self._backend.incr(f"nx:cg:{tenant_id}")

    async def purge(self, tenant_id: uuid.UUID) -> int:
        """Delete the tenant's namespace (tenant deletion)."""
        await self.invalidate(tenant_id)
        deleted, cursor = 0, 0
        while True:
            cursor, names = await self._backend.scan(cursor, match=f"nx:c:{tenant_id}:*", count=500)
            if names:
                deleted += int(await self._backend.delete(*names))
            if cursor == 0:
                return deleted
