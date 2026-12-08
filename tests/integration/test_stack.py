"""Full stack (M1 acceptance A1, A3, A4, A8, A9): the real runtime from ``nexus.serve`` against
Postgres through PgBouncer and the mock provider, driven by the unmodified OpenAI SDK."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import anyio
import asyncpg
import httpx
import openai
import pytest

from nexus.api.app import create_admin_app, create_gateway_app
from nexus.config import Settings
from nexus.evaluation import replay
from nexus.metering.ledger import SpillFiles
from nexus.providers import mock
from nexus.serve import Runtime, build_runtime
from tests.integration.conftest import Tenants
from tests.test_gateway import Observed, _free_port, _serve

pytestmark = pytest.mark.anyio

ADMIN_TOKEN = "a" * 40


@dataclass
class Live:
    gateway: str
    admin: str
    runtime: Runtime
    observed: Observed
    tenant: uuid.UUID
    owner: asyncpg.Connection
    clients: list[openai.AsyncOpenAI] = field(default_factory=list)

    def admin_headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {ADMIN_TOKEN}"}

    async def new_key(self, **body: object) -> dict[str, str]:
        async with httpx.AsyncClient() as client:
            r = await client.post(
                f"{self.admin}/admin/v1/tenants/{self.tenant}/keys",
                headers=self.admin_headers(),
                json=body,
            )
        assert r.status_code == 201, r.text
        return dict(r.json())

    def sdk(self, key: str) -> openai.AsyncOpenAI:
        client = openai.AsyncOpenAI(base_url=f"{self.gateway}/v1", api_key=key, max_retries=0)
        self.clients.append(client)
        return client

    async def row(self, request_id: str, timeout: float = 5.0) -> asyncpg.Record:
        with anyio.fail_after(timeout):
            while True:
                row = await self.owner.fetchrow(
                    "SELECT * FROM nexus.request_log WHERE id = $1", uuid.UUID(request_id)
                )
                if row is not None:
                    return row
                await anyio.sleep(0.05)


@pytest.fixture
async def live(owner: asyncpg.Connection, tenants: Tenants, tmp_path: Path) -> AsyncIterator[Live]:
    mock_port, gateway_port, admin_port = _free_port(), _free_port(), _free_port()
    observed = Observed(mock.create_app())
    mock_server, mock_task = await _serve(observed, mock_port)
    deployments = {
        "t/echo": "mock-echo",
        "t/429": "mock-echo:status=429,retry_after=3",
        "t/long": "mock-echo:tokens=200,tpot=20",
    }
    # Operator-owned (global) rows: only those may reach a private network (the mock on
    # loopback); tenant-owned rows are refused by a CHECK constraint.
    await _remove_deployments(owner, list(deployments))
    for alias, upstream in deployments.items():
        deployment_id = uuid.uuid4()
        await owner.execute(
            "INSERT INTO nexus.model_deployment (id, tenant_id, alias, provider, upstream_model, "
            "endpoint, privacy_tier, region, context_window, max_output_tokens, "
            "allow_private_network) VALUES ($1, NULL, $2, 'openai_compatible', $3, $4, "
            "'restricted', 'local', 32000, 4096, true)",
            deployment_id,
            alias,
            upstream,
            f"http://127.0.0.1:{mock_port}/v1",
        )
        await owner.execute(
            "INSERT INTO nexus.price (deployment_id, effective_from, input_per_mtok, "
            "output_per_mtok) VALUES ($1, now() - interval '1 day', 1.0, 2.0)",
            deployment_id,
        )
    settings = Settings(
        env="test",
        database_url=os.environ["NEXUS_DATABASE_URL"],
        key_peppers=os.environ.get("NEXUS_KEY_PEPPERS", '{"1": "' + "cA==" * 11 + '"}'),
        admin_token=ADMIN_TOKEN,
        usage_spill_dir=tmp_path / "spill",
        usage_flush_interval_seconds=0.05,
        auth_cache_ttl_seconds=60,  # revocation must invalidate the cache, not rely on TTL
        registry_cache_ttl_seconds=0,
    )
    runtime = await build_runtime(settings)
    runtime.ledger.start()
    gateway_server, gateway_task = await _serve(create_gateway_app(runtime.gateway), gateway_port)
    admin_server, admin_task = await _serve(create_admin_app(runtime.admin), admin_port)
    state = Live(
        gateway=f"http://127.0.0.1:{gateway_port}",
        admin=f"http://127.0.0.1:{admin_port}",
        runtime=runtime,
        observed=observed,
        tenant=tenants.a,
        owner=owner,
    )
    try:
        yield state
    finally:
        for client in state.clients:
            await client.close()
        for server in (gateway_server, admin_server, mock_server):
            server.should_exit = True
        await asyncio.gather(gateway_task, admin_task, mock_task)
        await runtime.close()
        await _remove_deployments(owner, list(deployments))


async def _remove_deployments(owner: asyncpg.Connection, aliases: list[str]) -> None:
    await owner.execute(
        "DELETE FROM nexus.price WHERE deployment_id IN (SELECT id FROM nexus.model_deployment "
        "WHERE tenant_id IS NULL AND alias = ANY($1))",
        aliases,
    )
    await owner.execute(
        "DELETE FROM nexus.model_deployment WHERE tenant_id IS NULL AND alias = ANY($1)", aliases
    )


async def test_openai_sdk_non_stream_and_stream(live: Live) -> None:
    key = (await live.new_key())["key"]
    client = live.sdk(key)
    raw = await client.chat.completions.with_raw_response.create(
        model="t/echo", messages=[{"role": "user", "content": "hello world!"}], max_tokens=3
    )
    completion = raw.parse()
    assert completion.choices[0].message.content == "tok0 tok1 tok2"
    assert completion.usage is not None
    assert completion.usage.completion_tokens == 3
    row = await live.row(raw.headers["x-nexus-request-id"])
    assert (row["status"], row["out_tokens"], row["usage_estimated"]) == ("ok", 3, False)
    assert row["cost_usd"] == Decimal("0.000009000")
    decision = await live.owner.fetchrow(
        "SELECT * FROM nexus.routing_decision WHERE request_id = $1", row["id"]
    )
    assert decision is not None
    assert decision["chosen"] == "t/echo"

    # Stream without include_usage: no usage downstream, provider usage still recorded (GW-9).
    stream_raw = await client.chat.completions.with_raw_response.create(
        model="t/echo",
        messages=[{"role": "user", "content": "hello world!"}],
        max_tokens=4,
        stream=True,
    )
    chunks = [chunk async for chunk in stream_raw.parse()]
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == (
        "tok0 tok1 tok2 tok3"
    )
    assert all(c.usage is None for c in chunks)
    row = await live.row(stream_raw.headers["x-nexus-request-id"])
    assert (row["stream"], row["out_tokens"], row["usage_estimated"]) == (True, 4, False)

    # Stream with include_usage: the SDK sees the usage chunk.
    stream = await client.chat.completions.create(
        model="t/echo",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=2,
        stream=True,
        stream_options={"include_usage": True},
    )
    usages = [c.usage for c in [chunk async for chunk in stream] if c.usage]
    assert len(usages) == 1
    assert usages[0].completion_tokens == 2


async def test_openai_sdk_errors(live: Live) -> None:
    client = live.sdk((await live.new_key())["key"])
    with pytest.raises(openai.RateLimitError) as limited:
        await client.chat.completions.create(
            model="t/429", messages=[{"role": "user", "content": "x"}]
        )
    assert limited.value.response.headers["retry-after"] == "3"
    with pytest.raises(openai.UnprocessableEntityError) as unknown:
        await client.chat.completions.create(
            model="mock/public-eu-nope", messages=[{"role": "user", "content": "x"}]
        )
    assert unknown.value.code == "no_eligible_model"
    with pytest.raises(openai.AuthenticationError):
        await live.sdk("nx-test-0000000000000000-" + "A" * 43).chat.completions.create(
            model="t/echo", messages=[{"role": "user", "content": "x"}]
        )


async def test_cancel_propagates_and_is_billed_as_estimate(live: Live) -> None:
    client = live.sdk((await live.new_key())["key"])
    raw = await client.chat.completions.with_raw_response.create(
        model="t/long", messages=[{"role": "user", "content": "x"}], stream=True
    )
    stream = raw.parse()
    seen = 0
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            seen += 1
            if seen == 3:
                break
    await stream.close()
    row = await live.row(raw.headers["x-nexus-request-id"], timeout=3.0)
    assert row["status"] == "cancelled"
    assert row["usage_estimated"]
    assert row["out_tokens"] >= 3
    with anyio.fail_after(2):
        while not live.observed.finished:
            await anyio.sleep(0.02)
    assert live.observed.finished == [False]  # upstream response cut off, not completed


async def test_key_scoping_revocation_and_admin_auth(live: Live, tenants: Tenants) -> None:
    async with httpx.AsyncClient() as http:
        r = await http.post(f"{live.admin}/admin/v1/tenants/{live.tenant}/keys", json={})
        assert r.status_code == 401
        r = await http.post(
            f"{live.admin}/admin/v1/tenants/{live.tenant}/keys",
            headers={"authorization": "Bearer " + "b" * 40},
            json={},
        )
        assert r.status_code == 401
        r = await http.post(
            f"{live.admin}/admin/v1/tenants/{uuid.uuid4()}/keys",
            headers=live.admin_headers(),
            json={},
        )
        assert r.status_code == 404
    restricted = await live.new_key(allowed_models=["t/echo"])
    client = live.sdk(restricted["key"])
    with pytest.raises(openai.UnprocessableEntityError):
        await client.chat.completions.create(
            model="t/long", messages=[{"role": "user", "content": "x"}]
        )
    await client.chat.completions.create(
        model="t/echo", messages=[{"role": "user", "content": "x"}], max_tokens=1
    )
    # Tenant B's admin path cannot revoke tenant A's key (invisible under RLS).
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{live.admin}/admin/v1/tenants/{tenants.b}/keys/{restricted['id']}/revoke",
            headers=live.admin_headers(),
        )
        assert r.status_code == 404
        r = await http.post(
            f"{live.admin}/admin/v1/tenants/{live.tenant}/keys/{restricted['id']}/revoke",
            headers=live.admin_headers(),
        )
        assert r.status_code == 204
    with pytest.raises(openai.AuthenticationError):
        await client.chat.completions.create(
            model="t/echo", messages=[{"role": "user", "content": "x"}]
        )


async def test_ledger_spills_while_database_is_unreachable_and_replays(
    live: Live, tmp_path: Path
) -> None:
    """A9: rows written while the store fails are spilled and replayed exactly once."""
    ledger = live.runtime.ledger
    original = ledger._store

    class Broken:
        async def write(self, tenant_id: uuid.UUID, records: list[object]) -> None:
            msg = "database unreachable"
            raise OSError(msg)

    client = live.sdk((await live.new_key())["key"])
    ledger._store = Broken()  # type: ignore[assignment]
    raw = await client.chat.completions.with_raw_response.create(
        model="t/echo", messages=[{"role": "user", "content": "x"}], max_tokens=1
    )
    request_id = uuid.UUID(raw.headers["x-nexus-request-id"])
    spill = SpillFiles(tmp_path / "spill")
    with anyio.fail_after(3):
        while not spill.pending():
            await anyio.sleep(0.05)
    spilled = [r for path in spill.pending() for r in spill.read(path)]
    ledger._store = original
    assert await ledger.replay() >= 1
    # Replaying the same records again inserts nothing new (ON CONFLICT DO NOTHING).
    await original.write(live.tenant, [r for r in spilled if r.tenant_id == live.tenant])
    row = await live.row(str(request_id))
    assert row["status"] == "ok"
    count = await live.owner.fetchval(
        "SELECT count(*) FROM nexus.request_log WHERE id = $1", request_id
    )
    assert count == 1


async def test_route_lifecycle_decision_retrieval_and_replay(live: Live, tenants: Tenants) -> None:
    """M3a end to end: versioned route via the admin API, routed request, persisted decision
    retrieved through the admin API and replayed offline to the same choice."""
    headers = live.admin_headers()
    base = f"{live.admin}/admin/v1/tenants/{live.tenant}"
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{base}/routes",
            headers=headers,
            json={"name": "t/echo", "definition": {"strategy": "static", "candidates": ["t/echo"]}},
        )
        assert r.status_code == 409  # a route must not shadow a model alias
        r = await http.post(
            f"{base}/routes",
            headers=headers,
            json={"name": "chat", "definition": {"strategy": "knn", "candidates": ["t/echo"]}},
        )
        assert r.status_code == 422  # learned routing is not a production strategy
        definition = {
            "strategy": "rule",
            "candidates": ["t/echo", "t/long"],
            "default_model": "t/echo",
            "rules": [{"name": "long", "when": {"min_input_tokens": 50}, "targets": ["t/long"]}],
        }
        r = await http.post(
            f"{base}/routes", headers=headers, json={"name": "chat", "definition": definition}
        )
        assert (r.status_code, r.json()) == (201, {"name": "chat", "version": 1, "active": False})
        client = live.sdk((await live.new_key())["key"])
        with pytest.raises(openai.UnprocessableEntityError):  # not active yet: unknown model
            await client.chat.completions.create(
                model="chat", messages=[{"role": "user", "content": "x"}]
            )
        r = await http.post(f"{base}/routes/chat/activate", headers=headers, json={"version": 1})
        assert r.status_code == 204
        raw = await client.chat.completions.with_raw_response.create(
            model="chat", messages=[{"role": "user", "content": "x" * 400}], max_tokens=1
        )
        assert raw.headers["x-nexus-model"] == "t/long"
        assert raw.headers["x-nexus-route-reason"] == "rule_match"
        assert raw.headers["x-nexus-policy-version"] == "chat@v1"
        request_id = raw.headers["x-nexus-request-id"]
        await live.row(request_id)  # flushed by the ledger
        r = await http.get(f"{base}/decisions/{request_id}", headers=headers)
        assert r.status_code == 200
        record = r.json()
        assert (record["route"], record["route_version"], record["chosen"]) == ("chat", 1, "t/long")
        assert {c["model"] for c in record["candidates"]} == {"t/echo", "t/long"}
        assert replay.mismatches(record) == []
        # Tenant B cannot read tenant A's decision.
        r = await http.get(
            f"{live.admin}/admin/v1/tenants/{tenants.b}/decisions/{request_id}", headers=headers
        )
        assert r.status_code == 404
        # The tenant allow-list narrows the route; with no candidate left it fails closed.
        r = await http.put(
            f"{base}/allowed-models", headers=headers, json={"allowed_models": ["t/429"]}
        )
        assert r.status_code == 204
        with pytest.raises(openai.UnprocessableEntityError) as rejected:
            await client.chat.completions.create(
                model="chat", messages=[{"role": "user", "content": "x"}]
            )
        rejected_id = rejected.value.response.headers["x-nexus-request-id"]
        await live.row(rejected_id)
        r = await http.get(f"{base}/decisions?limit=1", headers=headers)
        [latest] = r.json()["decisions"]
        assert latest["request_id"] == rejected_id
        assert latest["chosen"] is None
        assert {c["status"] for c in latest["candidates"]} == {"not_allowed_for_tenant"}
        r = await http.put(f"{base}/allowed-models", headers=headers, json={"allowed_models": []})
        assert r.status_code == 422  # an empty list must be explicit (unrestricted=true)
        r = await http.put(f"{base}/allowed-models", headers=headers, json={"unrestricted": True})
        assert r.status_code == 204
        r = await http.get(f"{base}/routes/chat", headers=headers)
        assert [v["active"] for v in r.json()["versions"]] == [True]
