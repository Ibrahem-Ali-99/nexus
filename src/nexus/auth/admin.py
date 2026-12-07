"""Admin authentication (AC-5) and API-key lifecycle (AC-1).

* A static operator token (``NEXUS_ADMIN_TOKEN``, >= 32 characters) authorises the admin API.
* With ``NEXUS_DEV_BOOTSTRAP=1`` (development only, loopback admin bind enforced by settings)
  and no static token, a random bootstrap token is generated at start-up and accepted for
  exactly one successful admin request.
"""

from __future__ import annotations

import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime

import asyncpg

from nexus.auth.keys import Peppers, issue_key
from nexus.store.db import Database
from nexus.tiers import PrivacyTier


class AdminAuthenticator:
    def __init__(self, static_token: str | None, *, bootstrap: bool) -> None:
        self._static = static_token
        self._bootstrap: str | None = None
        if static_token is None and bootstrap:
            self._bootstrap = secrets.token_urlsafe(32)

    @property
    def bootstrap_token(self) -> str | None:
        return self._bootstrap

    @property
    def enabled(self) -> bool:
        return self._static is not None or self._bootstrap is not None

    def check(self, authorization: str | None) -> bool:
        if authorization is None or not authorization.startswith("Bearer "):
            return False
        presented = authorization.removeprefix("Bearer ").strip().encode()
        if self._static is not None:
            return hmac.compare_digest(presented, self._static.encode())
        if self._bootstrap is not None and hmac.compare_digest(presented, self._bootstrap.encode()):
            self._bootstrap = None  # single use
            return True
        return False


@dataclass(frozen=True)
class CreatedKey:
    id: uuid.UUID
    tenant_id: uuid.UUID
    project_id: uuid.UUID | None
    prefix: str
    plaintext: str  # returned once to the admin caller, never stored


class TenantNotFoundError(Exception):
    pass


class KeyNotFoundError(Exception):
    pass


class KeyService:
    """Writes run as ``nexus_app`` inside the target tenant's RLS context (WITH CHECK)."""

    def __init__(self, database: Database, peppers: Peppers, *, env: str) -> None:
        self._database = database
        self._peppers = peppers
        self._env = env

    async def create(
        self,
        tenant_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        classification_floor: PrivacyTier,
        allowed_models: tuple[str, ...],
        expires_at: datetime | None,
    ) -> CreatedKey:
        issued = issue_key(self._env, self._peppers)
        key_id = uuid.uuid4()
        try:
            async with self._database.tenant_transaction(tenant_id) as connection:
                await connection.execute(
                    """
                    INSERT INTO nexus.api_key (id, tenant_id, project_id, prefix, hash, pepper_id,
                        classification_floor, allowed_models, expires_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    """,
                    key_id,
                    tenant_id,
                    project_id,
                    issued.prefix,
                    issued.hash,
                    issued.pepper_id,
                    classification_floor.value,
                    list(allowed_models),
                    expires_at,
                )
        except asyncpg.ForeignKeyViolationError as error:
            raise TenantNotFoundError from error
        return CreatedKey(key_id, tenant_id, project_id, issued.prefix, issued.plaintext)

    async def revoke(self, tenant_id: uuid.UUID, key_id: uuid.UUID) -> None:
        async with self._database.tenant_transaction(tenant_id) as connection:
            result = await connection.execute(
                "UPDATE nexus.api_key SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL",
                key_id,
            )
        if result != "UPDATE 1":
            # Unknown key, another tenant's key (invisible under RLS), or already revoked.
            raise KeyNotFoundError
