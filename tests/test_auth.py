"""API keys and authentication (AC-1, AC-5)."""

from __future__ import annotations

import base64
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import anyio
import pytest

from nexus.auth.admin import AdminAuthenticator
from nexus.auth.keys import (
    KEY_PATTERN,
    InvalidKeyFormatError,
    Peppers,
    issue_key,
    parse_key,
    verify_secret,
)
from nexus.auth.principal import AuthenticationError, Authenticator
from nexus.store.db import KeyRecord
from nexus.tiers import PrivacyTier

TENANT = uuid.UUID("00000000-0000-4000-8000-000000000001")


def _peppers(*ids: int, current: int = 1) -> Peppers:
    return Peppers({i: secrets.token_bytes(32) for i in ids}, current)


def test_issued_key_format_entropy_and_hash() -> None:
    peppers = _peppers(1)
    issued = issue_key("test", peppers)
    assert KEY_PATTERN.fullmatch(issued.plaintext)
    parsed = parse_key(issued.plaintext)
    assert parsed.prefix == issued.prefix
    assert len(base64.urlsafe_b64decode(parsed.secret + "=")) == 32  # 256-bit secret
    assert issued.plaintext not in repr(issued.hash)
    assert verify_secret(peppers, issued.pepper_id, parsed.secret, issued.hash)
    assert not verify_secret(peppers, issued.pepper_id, "x" * 43, issued.hash)
    assert issue_key("test", peppers).plaintext != issued.plaintext


def test_pepper_rotation_keeps_old_keys_valid() -> None:
    old = _peppers(1)
    issued = issue_key("test", old)
    secret = parse_key(issued.plaintext).secret
    raw = {1: old._peppers[1], 2: secrets.token_bytes(32)}
    rotated = Peppers(raw, current=2)
    assert verify_secret(rotated, 1, secret, issued.hash)
    assert issue_key("test", rotated).pepper_id == 2
    assert not verify_secret(rotated, 3, secret, issued.hash)  # unknown pepper id


def test_peppers_validation_and_repr_hides_secrets() -> None:
    value = base64.b64encode(b"k" * 32).decode()
    peppers = Peppers.from_json(json.dumps({"1": value}), 1)
    assert value not in repr(peppers)
    with pytest.raises(ValueError, match="shorter"):
        Peppers({1: b"short"}, 1)
    with pytest.raises(ValueError, match="current"):
        Peppers({1: b"k" * 32}, 2)
    with pytest.raises(ValueError, match="JSON"):
        Peppers.from_json("not json", 1)


@pytest.mark.parametrize("text", ["", "nx-test-abc", "sk-123", "nx-test-" + "0" * 16 + "-short"])
def test_parse_key_rejects_malformed(text: str) -> None:
    with pytest.raises(InvalidKeyFormatError):
        parse_key(text)


class _Store:
    def __init__(self, peppers: Peppers) -> None:
        self.peppers = peppers
        self.records: dict[str, KeyRecord] = {}
        self.lookups = 0

    def add(
        self,
        *,
        revoked: bool = False,
        expires_at: datetime | None = None,
        key_floor: str = "public",
    ) -> tuple[str, KeyRecord]:
        issued = issue_key("test", self.peppers)
        record = KeyRecord(
            api_key_id=uuid.uuid4(),
            tenant_id=TENANT,
            project_id=None,
            hash=issued.hash,
            pepper_id=issued.pepper_id,
            key_floor=key_floor,
            tenant_floor="zdr",
            allowed_regions=("eu",),
            allowed_models=(),
            expires_at=expires_at,
            revoked_at=datetime.now(UTC) if revoked else None,
        )
        self.records[issued.prefix] = record
        return issued.plaintext, record

    async def lookup(self, prefix: str) -> KeyRecord | None:
        self.lookups += 1
        return self.records.get(prefix)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.anyio
async def test_authenticate_success_and_floor_is_maximum() -> None:
    store = _Store(_peppers(1))
    key, record = store.add(key_floor="restricted")
    auth = Authenticator(store.lookup, store.peppers, env="test", ttl_seconds=10)
    principal = await auth.authenticate(f"Bearer {key}")
    assert principal.tenant_id == TENANT
    assert principal.api_key_id == record.api_key_id
    assert principal.classification_floor is PrivacyTier.RESTRICTED
    assert principal.allowed_regions == ("eu",)


@pytest.mark.anyio
async def test_every_failure_is_the_same_error() -> None:
    store = _Store(_peppers(1))
    revoked, _ = store.add(revoked=True)
    expired, _ = store.add(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    valid, _ = store.add()
    wrong_secret = valid[:-43] + ("A" if valid[-43] != "A" else "B") + valid[-42:]
    unknown = issue_key("test", store.peppers).plaintext
    other_env = valid.replace("nx-test-", "nx-prod-")
    auth = Authenticator(store.lookup, store.peppers, env="test", ttl_seconds=10)
    messages = set()
    for header in [
        None,
        "",
        "Basic abc",
        "Bearer ",
        "Bearer garbage",
        f"Bearer {revoked}",
        f"Bearer {expired}",
        f"Bearer {wrong_secret}",
        f"Bearer {unknown}",
        f"Bearer {other_env}",
    ]:
        with pytest.raises(AuthenticationError) as caught:
            await auth.authenticate(header)
        messages.add(str(caught.value))
    assert messages == {""}


@pytest.mark.anyio
async def test_cache_ttl_and_invalidation() -> None:
    store = _Store(_peppers(1))
    key, record = store.add()
    clock = _Clock()
    auth = Authenticator(store.lookup, store.peppers, env="test", ttl_seconds=10, clock=clock)
    await auth.authenticate(f"Bearer {key}")
    await auth.authenticate(f"Bearer {key}")
    assert store.lookups == 1
    clock.now = 11
    await auth.authenticate(f"Bearer {key}")
    assert store.lookups == 2
    auth.invalidate_key(record.api_key_id)
    store.records.clear()  # revoked and gone: the next request must hit the store and fail
    with pytest.raises(AuthenticationError):
        await auth.authenticate(f"Bearer {key}")


@pytest.mark.anyio
async def test_cached_key_stops_working_at_expiry() -> None:
    store = _Store(_peppers(1))
    key, _ = store.add(expires_at=datetime.now(UTC) + timedelta(milliseconds=50))
    auth = Authenticator(store.lookup, store.peppers, env="test", ttl_seconds=60)
    await auth.authenticate(f"Bearer {key}")
    await anyio.sleep(0.1)
    with pytest.raises(AuthenticationError):
        await auth.authenticate(f"Bearer {key}")


def test_admin_static_token() -> None:
    token = "t" * 40
    admin = AdminAuthenticator(token, bootstrap=True)
    assert admin.bootstrap_token is None  # a static token disables bootstrap
    assert admin.check(f"Bearer {token}")
    assert admin.check(f"Bearer {token}")
    assert not admin.check("Bearer " + "x" * 40)
    assert not admin.check(None)
    assert not admin.check(token)


def test_admin_bootstrap_token_is_single_use() -> None:
    admin = AdminAuthenticator(None, bootstrap=True)
    token = admin.bootstrap_token
    assert token is not None
    assert admin.check(f"Bearer {token}")
    assert not admin.check(f"Bearer {token}")
    assert not admin.enabled


def test_admin_disabled_without_credentials() -> None:
    admin = AdminAuthenticator(None, bootstrap=False)
    assert not admin.enabled
    assert not admin.check("Bearer anything")
