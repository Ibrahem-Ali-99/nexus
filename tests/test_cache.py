"""Exact response cache (CA-1, ADR-026): eligibility, keyed HMAC, tenant-bound encryption,
generations and purge. An in-memory backend stands in for Valkey (the integration suite uses
the real one)."""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import uuid
from typing import Any

import pytest

from nexus.cache.exact import CachedResponse, ExactCache, cache_eligible

SECRET = base64.b64encode(b"k" * 32).decode()
A, B = uuid.uuid4(), uuid.uuid4()
BODY = {"messages": [{"role": "user", "content": "2+2?"}], "temperature": 0}
ENTRY = CachedResponse({"choices": [{"message": {"content": "4"}}]}, "m", "public", "eu", 3, 1)


class FakeValkey:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.ttl: dict[str, int] = {}

    async def get(self, name: str) -> bytes | None:
        return self.data.get(name)

    async def set(self, name: str, value: bytes, ex: int) -> bool:
        self.data[name], self.ttl[name] = value, ex
        return True

    async def incr(self, name: str) -> int:
        value = int(self.data.get(name, b"0")) + 1
        self.data[name] = str(value).encode()
        return value

    async def scan(self, cursor: int, match: str, count: int) -> tuple[int, list[bytes]]:
        return 0, [k.encode() for k in self.data if fnmatch.fnmatch(k, match)]

    async def delete(self, *names: Any) -> int:
        return sum(
            self.data.pop(n.decode() if isinstance(n, bytes) else n, None) is not None
            for n in names
        )


def cache(store: FakeValkey) -> ExactCache:
    return ExactCache.from_base64(store, SECRET, max_ttl_seconds=600)  # type: ignore[arg-type]


async def key(c: ExactCache, tenant: uuid.UUID, **over: Any) -> str:
    args: dict[str, Any] = {
        "tenant_id": tenant, "project_id": None, "classification": "public",
        "requested": "chat", "body": BODY,
    } | over  # fmt: skip
    result = await c.key(**args)
    assert result is not None
    return result


@pytest.mark.parametrize(
    ("body", "stream", "bypass", "ok"),
    [
        (BODY, False, False, True),
        (BODY, True, False, False),  # streamed requests are not cached
        (BODY, False, True, False),  # x-nexus-cache: bypass
        ({**BODY, "temperature": 0.7}, False, False, False),
        ({"messages": []}, False, False, False),  # temperature must be explicit
        ({**BODY, "temperature": False}, False, False, False),
        ({**BODY, "tools": [{"type": "function"}]}, False, False, False),
        ({**BODY, "n": 2}, False, False, False),
    ],
)
def test_eligibility(body: dict[str, Any], stream: bool, bypass: bool, ok: bool) -> None:
    assert cache_eligible(body, stream=stream, bypass=bypass) is ok


def test_round_trip_and_ciphertext_hides_content() -> None:
    store = FakeValkey()
    c = cache(store)

    async def go() -> CachedResponse | None:
        k = await key(c, A)
        await c.put(A, k, ENTRY, retention_days=None)
        assert b'"4"' not in store.data[k]  # encrypted at rest
        assert store.ttl[k] == 600
        return await c.get(A, k)

    assert asyncio.run(go()) == ENTRY


def test_keys_are_tenant_project_classification_and_model_scoped() -> None:
    c = cache(FakeValkey())

    async def go() -> set[str]:
        return {
            await key(c, A),
            await key(c, B),
            await key(c, A, project_id=uuid.uuid4()),
            await key(c, A, classification="restricted"),
            await key(c, A, requested="other"),
            await key(c, A, body={**BODY, "max_tokens": 5}),
        }

    assert len(asyncio.run(go())) == 6


def test_the_key_is_keyed_not_a_plain_hash_of_the_prompt() -> None:
    other = ExactCache.from_base64(  # same tenant, different secret
        FakeValkey(),
        base64.b64encode(b"z" * 32).decode(),
        max_ttl_seconds=60,  # type: ignore[arg-type]
    )

    async def go() -> tuple[str, str]:
        return await key(cache(FakeValkey()), A), await key(other, A)

    first, second = asyncio.run(go())
    assert first != second


def test_an_entry_copied_to_another_tenant_or_key_does_not_decrypt() -> None:
    store = FakeValkey()
    c = cache(store)

    async def go() -> tuple[Any, Any]:
        ka, kb = await key(c, A), await key(c, B)
        await c.put(A, ka, ENTRY, retention_days=None)
        store.data[kb] = store.data[ka]  # an attacker with Valkey write access
        tampered = bytearray(store.data[ka])
        tampered[-1] ^= 1
        store.data[ka] = bytes(tampered)
        return await c.get(B, kb), await c.get(A, ka)

    assert asyncio.run(go()) == (None, None)


def test_invalidate_orphans_entries_and_purge_deletes_the_namespace() -> None:
    store = FakeValkey()
    c = cache(store)

    async def go() -> tuple[Any, int, int]:
        k = await key(c, A)
        await c.put(A, k, ENTRY, retention_days=None)
        await c.put(B, await key(c, B), ENTRY, retention_days=None)
        await c.invalidate(A)
        after = await key(c, A)
        assert after != k
        orphaned = await c.get(A, after)
        deleted = await c.purge(A)
        remaining_b = sum(name.startswith(f"nx:c:{B}") for name in store.data)
        return orphaned, deleted, remaining_b

    orphaned, deleted, remaining_b = asyncio.run(go())
    assert orphaned is None
    assert deleted == 1
    assert remaining_b == 1  # the other tenant is untouched


def test_retention_bounds_the_ttl_and_short_secrets_are_refused() -> None:
    store = FakeValkey()
    c = ExactCache.from_base64(store, SECRET, max_ttl_seconds=10**9)  # type: ignore[arg-type]

    async def go() -> None:
        k = await key(c, A)
        await c.put(A, k, ENTRY, retention_days=7)
        assert store.ttl[k] == 7 * 86400

    asyncio.run(go())
    with pytest.raises(ValueError, match="32 bytes"):
        ExactCache(store, b"short", max_ttl_seconds=60)  # type: ignore[arg-type]


def test_backend_failures_are_misses_never_errors() -> None:
    class Down(FakeValkey):
        async def get(self, name: str) -> bytes | None:
            raise ConnectionError

    c = cache(Down())

    async def go() -> tuple[Any, Any]:
        return await c.key(
            tenant_id=A, project_id=None, classification="public", requested="m", body=BODY
        ), await c.get(A, "nx:c:x")

    assert asyncio.run(go()) == (None, None)
