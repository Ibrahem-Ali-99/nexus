"""Full stack (M1 acceptance A1, A3, A4, A8, A9): the real runtime from ``nexus.serve`` against
Postgres through PgBouncer and the mock provider, driven by the unmodified OpenAI SDK."""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import anyio
import asyncpg
import httpx
import openai
import pytest

from nexus.api.app import create_admin_app, create_gateway_app
from nexus.config import Settings
from nexus.evaluation import replay
from nexus.metering.ledger import SpillFiles
from nexus.policy.routes_store import RouteStore
from nexus.providers import mock
from nexus.routing.routes import parse_policy, route_fingerprint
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
async def live(
    owner: asyncpg.Connection, tenants: Tenants, tmp_path: Path, request: pytest.FixtureRequest
) -> AsyncIterator[Live]:
    # The evaluation gate (ADR-025) is off here unless a test asks for it (indirect param):
    # these tests are about the request path, and the gate has its own test below.
    param = getattr(request, "param", "off")
    gate = "enforce" if param == "enforce" else "off"
    cache = param == "cache"  # CA-1: the exact cache, in the real Valkey
    mock_port, gateway_port, admin_port = _free_port(), _free_port(), _free_port()
    observed = Observed(mock.create_app())
    mock_server, mock_task = await _serve(observed, mock_port)
    deployments = {
        "t/echo": "mock-echo",
        "t/429": "mock-echo:status=429,retry_after=3",
        "t/long": "mock-echo:tokens=200,tpot=20",
        "t/down": "mock-echo:status=503",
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
        admin_database_url=os.environ["NEXUS_ADMIN_DATABASE_URL"],
        key_peppers=os.environ.get("NEXUS_KEY_PEPPERS", '{"1": "' + "cHBw" * 11 + '"}'),
        admin_token=ADMIN_TOKEN,
        usage_spill_dir=tmp_path / "spill",
        usage_flush_interval_seconds=0.05,
        auth_cache_ttl_seconds=60,  # revocation must invalidate the cache, not rely on TTL
        registry_cache_ttl_seconds=0,
        route_activation_gate=gate,
        redis_url=os.environ.get("NEXUS_REDIS_URL") if cache else None,
        cache_key=base64.b64encode(os.urandom(32)).decode() if cache else None,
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


async def test_admin_route_paths_pagination_and_bounds(live: Live) -> None:
    headers = live.admin_headers()
    base = f"{live.admin}/admin/v1/tenants/{live.tenant}"
    client = live.sdk((await live.new_key())["key"])
    for _ in range(2):
        await client.chat.completions.create(
            model="t/echo", messages=[{"role": "user", "content": "x"}], max_tokens=1
        )
    async with httpx.AsyncClient() as http:
        for _ in range(100):
            r = await http.get(f"{base}/decisions?limit=2", headers=headers)
            if len(r.json()["decisions"]) == 2:
                break
            await anyio.sleep(0.05)
        # Keyset pagination continues past the newest record without skipping or repeating.
        r = await http.get(f"{base}/decisions?limit=2", headers=headers)
        first = r.json()["decisions"]
        r = await http.get(
            f"{base}/decisions",
            headers=headers,
            params={"limit": 1, "before": first[0]["ts"], "before_id": first[0]["request_id"]},
        )
        assert r.json()["decisions"][0]["request_id"] == first[1]["request_id"]
        r = await http.get(f"{base}/decisions?before_id={first[0]['request_id']}", headers=headers)
        assert r.status_code == 422
        # Route names may contain "/"; reserved suffixes and out-of-range versions are refused.
        slash = {"strategy": "static", "candidates": ["t/echo"]}
        r = await http.post(
            f"{base}/routes", headers=headers, json={"name": "team/chat", "definition": slash}
        )
        assert r.status_code == 201
        r = await http.post(
            f"{base}/routes/team/chat/activate", headers=headers, json={"version": 1}
        )
        assert r.status_code == 204
        r = await http.get(f"{base}/routes/team/chat", headers=headers)
        assert [v["active"] for v in r.json()["versions"]] == [True]
        r = await http.post(f"{base}/routes/team/chat/deactivate", headers=headers)
        assert r.status_code == 204
        r = await http.post(
            f"{base}/routes", headers=headers, json={"name": "x/activate", "definition": slash}
        )
        assert r.status_code == 422
        r = await http.post(
            f"{base}/routes/team/chat/activate", headers=headers, json={"version": 2**31}
        )
        assert r.status_code == 422
        r = await http.get(f"{base}/routes/bad name", headers=headers)
        assert r.status_code == 404


def _evidence(name: str, data: dict[str, object]) -> None:
    """With NEXUS_M4_EVIDENCE=<dir>, write the measured values of a fault-injection test as a
    JSON artefact (git SHA, host, Python) so reported numbers link to a run."""
    target = os.environ.get("NEXUS_M4_EVIDENCE")
    if not target:
        return
    import json  # noqa: PLC0415
    import platform  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S607 (developer tool on PATH, fixed arguments)
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    dirty = bool(
        subprocess.run(  # noqa: S603 (fixed git command; the path is the operator-set evidence dir)
            ["git", "status", "--porcelain", "--", ".", f":(exclude){target}"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    )
    path = Path(target)
    path.mkdir(parents=True, exist_ok=True)
    record = {
        "test": name,
        "git_sha": sha,
        "dirty_tree": dirty,
        "host": {
            "system": platform.platform(),
            "processor": platform.processor(),
            "cpus": os.cpu_count(),
            "python": platform.python_version(),
        },
        "measured": data,
    }
    (path / f"{name}.json").write_text(json.dumps(record, indent=2, default=str))


async def test_provider_outage_under_load_falls_back_without_relaxing_constraints(
    live: Live,
) -> None:
    """AC criterion 3 (local, mock providers): one provider fully down; every request has an
    eligible fallback. Success must be >= 99 % and every answer must come from an eligible
    deployment; the breaker should stop sending traffic to the dead provider."""
    headers = live.admin_headers()
    base = f"{live.admin}/admin/v1/tenants/{live.tenant}"
    definition = {"strategy": "static", "candidates": ["t/down", "t/echo"]}
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{base}/routes",
            headers=headers,
            json={"name": "ha", "definition": definition, "activate": True},
        )
        assert r.status_code == 201
    client = live.sdk((await live.new_key())["key"])
    semaphore = asyncio.Semaphore(16)

    async def one(i: int) -> str | None:
        async with semaphore:
            try:
                raw = await client.chat.completions.with_raw_response.create(
                    model="ha",
                    messages=[{"role": "user", "content": f"q{i}"}],
                    max_tokens=2,
                    stream=bool(i % 2),
                )
            except openai.APIError:
                return None
            if i % 2:
                async for _ in raw.parse():
                    pass
            return raw.headers["x-nexus-model"]

    served = await asyncio.gather(*(one(i) for i in range(200)))
    ok = [model for model in served if model is not None]
    assert len(ok) / len(served) >= 0.99
    assert set(ok) == {"t/echo"}  # only eligible deployments ever answered
    dead_attempts = sum(
        1 for body in live.observed.bodies if body.get("model") == "mock-echo:status=503"
    )
    # Without a breaker every request would try t/down twice (400 calls).
    _evidence(
        "provider_outage",
        {
            "requests": len(served),
            "succeeded": len(ok),
            "success_ratio": len(ok) / len(served),
            "served_by": sorted(set(ok)),
            "attempts_to_dead_provider": dead_attempts,
            "attempts_without_breaker_would_be": 2 * len(served),
            "concurrency": 16,
            "streaming_share": 0.5,
        },
    )
    assert dead_attempts < 100
    metrics = live.runtime.gateway.metrics
    assert metrics.breaker.labels("t/down", "open")._value.get() >= 1


async def test_hard_budget_holds_under_concurrency_and_reconciles_exactly(live: Live) -> None:
    """AC criterion 4 (local): concurrent requests compete for one hard budget; after the run
    nothing stays reserved and the ledger's spend equals the sum of the durable usage costs."""
    headers = live.admin_headers()
    base = f"{live.admin}/admin/v1/tenants/{live.tenant}"
    async with httpx.AsyncClient() as http:
        r = await http.put(
            f"{base}/budget", headers=headers, json={"limit_usd": "0.0005", "mode": "hard"}
        )
        assert r.status_code == 204
    client = live.sdk((await live.new_key())["key"])

    async def one(i: int) -> str:
        try:
            raw = await client.chat.completions.with_raw_response.create(
                model="t/echo",
                messages=[{"role": "user", "content": "x" * 40}],
                max_tokens=8,
                stream=bool(i % 2),
            )
            if i % 2:
                async for _ in raw.parse():
                    pass
        except openai.RateLimitError as error:
            return str(error.code)
        return "ok"

    outcomes = await asyncio.gather(*(one(i) for i in range(60)))
    assert {"ok", "budget_exceeded"} == set(outcomes)
    await live.runtime.gateway.pipeline.aclose()
    async with httpx.AsyncClient() as http:
        r = await http.get(f"{base}/budget", headers=headers)
        budget = r.json()
    assert Decimal(budget["reserved_usd"]) == 0
    assert Decimal(budget["spent_usd"]) <= Decimal(budget["limit_usd"])
    with anyio.fail_after(10):
        while True:
            logged = await live.owner.fetchval(
                "SELECT coalesce(sum(cost_usd), 0) FROM nexus.request_log "
                "WHERE tenant_id = $1 AND status = 'ok'",
                live.tenant,
            )
            count = await live.owner.fetchval(
                "SELECT count(*) FROM nexus.request_log WHERE tenant_id = $1", live.tenant
            )
            if count >= len(outcomes):
                break
            await anyio.sleep(0.05)
    _evidence(
        "budget_race",
        {
            "requests": len(outcomes),
            "admitted": outcomes.count("ok"),
            "budget_exceeded": outcomes.count("budget_exceeded"),
            "limit_usd": budget["limit_usd"],
            "spent_usd": budget["spent_usd"],
            "reserved_usd_after": budget["reserved_usd"],
            "sum_request_log_cost_usd": str(logged),
        },
    )
    assert Decimal(budget["spent_usd"]) == logged  # exact reconciliation, no structural drift
    open_rows = await live.owner.fetchval(
        "SELECT count(*) FROM nexus.budget_reservation WHERE tenant_id = $1 AND state = 'reserved'",
        live.tenant,
    )
    assert open_rows == 0


async def test_admin_limits_apply_to_the_key(live: Live) -> None:
    key = await live.new_key()
    async with httpx.AsyncClient() as http:
        r = await http.put(
            f"{live.admin}/admin/v1/tenants/{live.tenant}/keys/{key['id']}/limits",
            headers=live.admin_headers(),
            json={"requests_per_minute": 2},
        )
        assert r.status_code == 204
        r = await http.put(
            f"{live.admin}/admin/v1/tenants/{live.tenant}/keys/{uuid.uuid4()}/limits",
            headers=live.admin_headers(),
            json={"requests_per_minute": 2},
        )
        assert r.status_code == 404
    client = live.sdk(key["key"])
    for _ in range(2):
        await client.chat.completions.create(
            model="t/echo", messages=[{"role": "user", "content": "x"}], max_tokens=1
        )
    with pytest.raises(openai.RateLimitError) as limited:
        await client.chat.completions.create(
            model="t/echo", messages=[{"role": "user", "content": "x"}], max_tokens=1
        )
    assert limited.value.code == "rate_limit_exceeded"
    assert int(limited.value.response.headers["retry-after"]) >= 1


async def test_shadow_policy_records_without_affecting_requests_and_stops_at_its_cap(  # noqa: PLR0915
    live: Live, tenants: Tenants
) -> None:
    """M7 shadow mode end to end: explicit creation (validated, audited), live responses
    unchanged, shadow decisions recorded under RLS in the decision record, the decision cap,
    the report (agreement with an exact interval, predicted cost), disable and delete."""
    headers = live.admin_headers()
    base = f"{live.admin}/admin/v1/tenants/{live.tenant}"
    shadow = {
        "name": "cand",
        "target_route": "chat",
        "definition": {"strategy": "static", "candidates": ["t/long", "t/echo"]},
        "sample_rate": 1.0,
        "max_decisions": 2,
        "expires_in_days": 3,
    }
    async with httpx.AsyncClient() as http:
        r = await http.post(f"{base}/shadow-policies", headers=headers, json=shadow)
        assert r.status_code == 404  # the target route must exist
        r = await http.post(
            f"{base}/routes",
            headers=headers,
            json={
                "name": "chat",
                "activate": True,
                "definition": {"strategy": "static", "candidates": ["t/echo"]},
            },
        )
        assert r.status_code == 201, r.text
        for bad in (
            {"definition": {"strategy": "knn", "candidates": ["t/echo"]}},  # G1 failed
            {"sample_rate": 0},
            {"expires_in_days": 31},
        ):
            r = await http.post(f"{base}/shadow-policies", headers=headers, json=shadow | bad)
            assert r.status_code == 422, (bad, r.text)
        r = await http.post(f"{base}/shadow-policies", headers=headers, json=shadow)
        assert r.status_code == 201, r.text
        assert r.json()["decisions_recorded"] == 0
        r = await http.post(
            f"{base}/shadow-policies", headers=headers, json=shadow | {"name": "two"}
        )
        assert r.status_code == 409  # one enabled shadow per route
        client = live.sdk((await live.new_key())["key"])
        ids = []
        for _ in range(6):  # the first sampled request only fetches a lease (never waits)
            raw = await client.chat.completions.with_raw_response.create(
                model="chat", messages=[{"role": "user", "content": "x"}], max_tokens=4
            )
            assert raw.headers["x-nexus-model"] == "t/echo"  # the shadow never serves
            ids.append(raw.headers["x-nexus-request-id"])
            await live.row(ids[-1])
            await asyncio.sleep(0.2)  # the counter is advanced with the ledger flush
        records = [(await http.get(f"{base}/decisions/{i}", headers=headers)).json() for i in ids]
        shadows = [rec["shadow"] for rec in records if rec["shadow"] is not None]
        assert len(shadows) == 2  # the strict cap of 2, from leases
        assert records[0]["shadow"] is None
        assert shadows[0]["chosen"] == "t/long"
        assert shadows[0]["agreement"] is False
        assert shadows[0]["predicted_cost_delta_usd"] == 0.0  # same list prices
        assert all(rec["chosen"] == "t/echo" for rec in records)
        # Tenant B sees neither the policy nor its decisions.
        other = f"{live.admin}/admin/v1/tenants/{tenants.b}"
        r = await http.get(f"{other}/shadow-policies", headers=headers)
        assert r.json() == {"shadow_policies": []}
        r = await http.get(f"{other}/shadow-policies/cand/report", headers=headers)
        assert r.status_code == 404
        r = await http.get(f"{base}/shadow-policies/cand/report", headers=headers)
        report = r.json()
        assert (report["decisions"], report["agreed"], report["live_ok"]) == (2, 0, 2)
        assert report["agreement_rate"] == 0.0
        assert report["agreement_ci95"][0] == 0.0
        assert report["shadow_models"] == {"t/long": 2}
        assert "PREDICTED" in report["label"]
        r = await http.post(
            f"{base}/shadow-policies/cand/state", headers=headers, json={"enabled": False}
        )
        assert r.status_code == 204
        [listed] = (await http.get(f"{base}/shadow-policies", headers=headers)).json()[
            "shadow_policies"
        ]
        assert (listed["enabled"], listed["decisions_recorded"]) == (False, 2)
        assert (
            await http.delete(f"{base}/shadow-policies/cand", headers=headers)
        ).status_code == 204
        assert (
            await http.delete(f"{base}/shadow-policies/cand", headers=headers)
        ).status_code == 404
    actions = await live.owner.fetch(
        "SELECT action, outcome FROM nexus.audit_log WHERE tenant_id = $1 "
        "AND action LIKE 'shadow.%' ORDER BY seq",
        live.tenant,
    )
    assert [(a["action"], a["outcome"]) for a in actions if a["outcome"] == "ok"] == [
        ("shadow.create", "ok"),
        ("shadow.state", "ok"),
        ("shadow.delete", "ok"),
    ]


def _gate_run(
    run_id: str, fingerprints: dict[str, str], baseline: str, verdict: str
) -> dict[str, Any]:
    """A registrable, content-free evaluation report bound to route fingerprints (ADR-025)."""
    return {
        "report": {
            "experiment": "gate-test",
            "dataset": "mock-smoke@v1",
            "regression": verdict == "regression",
            "arms": {},
            "baseline": baseline,
            "thresholds": {"max_quality_drop": 0.02},
            "comparisons": {arm: {"verdict": verdict} for arm in fingerprints if arm != baseline},
            "gate_schema": 1,
            "route_fingerprints": fingerprints,
            "config_fingerprint": "c" * 64,
        },
        "provenance": {
            "run_id": run_id,
            "git_sha": "a" * 40,
            "git_dirty": False,
            "dataset_fingerprint": "d" * 64,
        },
    }


@pytest.mark.parametrize("live", ["enforce"], indirect=True)
async def test_route_activation_requires_passing_evidence_bound_to_the_version(
    live: Live,
) -> None:
    """ADR-025 through the admin API: no evidence, unbound, regressing and inconclusive runs
    and runs against another baseline are refused; a passing bound run activates and the
    approval is audited with the run, dataset and route fingerprints."""
    headers = live.admin_headers()
    base = f"{live.admin}/admin/v1/tenants/{live.tenant}"
    v1 = {"strategy": "static", "candidates": ["t/echo"]}
    v2 = {"strategy": "static", "candidates": ["t/long", "t/echo"]}
    fp1 = route_fingerprint(parse_policy("x", 1, v1))
    fp2 = route_fingerprint(parse_policy("x", 1, v2))
    suffix = uuid.uuid4().hex[:8]
    runs = {
        "first": _gate_run(f"eval-gate-first-{suffix}", {"m": "0" * 64, "v1": fp1}, "m", "pass"),
        "bad": _gate_run(f"eval-gate-bad-{suffix}", {"v1": fp1, "v2": fp2}, "v1", "regression"),
        "unsure": _gate_run(
            f"eval-gate-unsure-{suffix}", {"v1": fp1, "v2": fp2}, "v1", "inconclusive"
        ),
        "otherbase": _gate_run(
            f"eval-gate-other-{suffix}", {"m": "0" * 64, "v2": fp2}, "m", "pass"
        ),
        "good": _gate_run(f"eval-gate-good-{suffix}", {"v1": fp1, "v2": fp2}, "v1", "pass"),
    }
    async with httpx.AsyncClient() as http:
        for body in runs.values():
            r = await http.post(
                f"{live.admin}/admin/v1/evaluations/runs", headers=headers, json=body
            )
            assert r.status_code == 201, r.text
        create = {"name": "gated", "activate": True, "definition": v1}
        r = await http.post(f"{base}/routes", headers=headers, json=create)
        assert r.status_code == 409, r.text  # no evidence
        r = await http.post(
            f"{base}/routes",
            headers=headers,
            json=create | {"evaluation_run_id": runs["bad"]["provenance"]["run_id"]},
        )
        assert r.status_code == 409  # that run evaluated v2 against v1, not v1
        r = await http.post(
            f"{base}/routes",
            headers=headers,
            json=create | {"evaluation_run_id": runs["first"]["provenance"]["run_id"]},
        )
        assert r.status_code == 201, r.text
        r = await http.post(
            f"{base}/routes", headers=headers, json={"name": "gated", "definition": v2}
        )
        assert r.status_code == 201, r.text
        version = r.json()["version"]
        activate = f"{base}/routes/gated/activate"
        for key, reason in (
            (None, "evaluation_run_id"),
            ("bad", "regression"),
            ("unsure", "inconclusive"),
            ("otherbase", "baseline"),
        ):
            body: dict[str, Any] = {"version": version}
            if key is not None:
                body["evaluation_run_id"] = runs[key]["provenance"]["run_id"]
            r = await http.post(activate, headers=headers, json=body)
            assert r.status_code == 409, (key, r.text)
            assert reason in r.json()["detail"], (key, r.text)
        r = await http.get(f"{base}/routes/gated", headers=headers)
        assert [v["active"] for v in r.json()["versions"]] == [True, False]
        good = runs["good"]["provenance"]["run_id"]
        r = await http.post(
            activate, headers=headers, json={"version": version, "evaluation_run_id": good}
        )
        assert r.status_code == 204, r.text
        r = await http.get(f"{base}/audit", headers=headers, params={"limit": 200})
        approvals = [rec for rec in r.json()["records"] if rec["action"] == "route.activate"]
        assert approvals[-1]["details"]["evaluation_run"] == good
        assert approvals[-1]["details"]["route_fingerprint"] == fp2
        assert approvals[-1]["details"]["dataset_fingerprint"] == "d" * 64


async def test_shadow_leases_never_exceed_the_cap_across_replicas(
    live: Live, tenants: Tenants
) -> None:
    """Migration 0009: two route stores (replicas) racing for leases are granted exactly
    max_decisions in total, never more (row lock plus CHECK)."""
    headers = live.admin_headers()
    base = f"{live.admin}/admin/v1/tenants/{live.tenant}"
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{base}/routes",
            headers=headers,
            json={
                "name": "lease",
                "activate": True,
                "definition": {"strategy": "static", "candidates": ["t/echo"]},
            },
        )
        assert r.status_code == 201, r.text
        r = await http.post(
            f"{base}/shadow-policies",
            headers=headers,
            json={
                "name": "racer", "target_route": "lease", "sample_rate": 1.0,
                "max_decisions": 37,
                "definition": {"strategy": "static", "candidates": ["t/long"]},
            },
        )  # fmt: skip
        assert r.status_code == 201, r.text
    database = live.runtime.database
    replicas = [RouteStore(database, ttl_seconds=0) for _ in range(2)]
    shadow = (await replicas[0].active(live.tenant))["lease"].shadow
    assert shadow is not None
    keys = [(live.tenant, shadow.name, shadow.created_at)] * 2
    await asyncio.gather(*(replicas[i % 2]._lease(keys[i % 2]) for i in range(12)))
    granted = sum(sum(store._leases.values()) for store in replicas)
    assert granted == 37
    leased = await live.owner.fetchval(
        "SELECT decisions_leased FROM nexus.shadow_policy WHERE tenant_id = $1 AND name = 'racer'",
        live.tenant,
    )
    assert leased == 37


@pytest.mark.parametrize("live", ["cache"], indirect=True)
async def test_exact_cache_serves_repeat_requests_per_tenant_and_purges(
    live: Live, tenants: Tenants
) -> None:
    """CA-1 end to end: temperature-0 repeats are served from the cache without an upstream
    call (cost 0, recorded in the decision's attempts); another tenant, a streamed request,
    a bypass header and a non-zero temperature never hit; purge is audited and empties it."""
    if not os.environ.get("NEXUS_REDIS_URL"):
        pytest.skip("needs NEXUS_REDIS_URL")
    headers = live.admin_headers()
    key = (await live.new_key())["key"]
    body = {"model": "t/echo", "messages": [{"role": "user", "content": "cache me"}],
            "max_tokens": 64, "temperature": 0}  # fmt: skip

    async def ask(api_key: str, extra: dict[str, Any] | None = None,
                  bypass: bool = False) -> httpx.Response:  # fmt: skip
        h = {"authorization": f"Bearer {api_key}"} | ({"x-nexus-cache": "bypass"} if bypass else {})
        async with httpx.AsyncClient() as http:
            return await http.post(
                f"{live.gateway}/v1/chat/completions", headers=h, json=body | (extra or {})
            )

    upstream = len(live.observed.bodies)
    first = await ask(key)
    assert first.status_code == 200, first.text
    assert first.headers["x-nexus-cache"] == "miss"
    await asyncio.sleep(0.2)  # the entry is written in the background
    second = await ask(key)
    assert second.headers["x-nexus-cache"] == "hit"
    assert second.json()["choices"] == first.json()["choices"]
    assert float(second.headers["x-nexus-cost-usd"]) == 0.0
    assert len(live.observed.bodies) == upstream + 1  # one upstream call for two requests
    record = await live.row(second.headers["x-nexus-request-id"])
    assert record is not None
    async with httpx.AsyncClient() as http:
        decision = (
            await http.get(
                f"{live.admin}/admin/v1/tenants/{live.tenant}/decisions/"
                f"{second.headers['x-nexus-request-id']}",
                headers=headers,
            )
        ).json()
    assert decision["attempts"] == [{"model": "t/echo", "outcome": "cache_hit"}]
    for extra, bypass in (({"temperature": 0.5}, False), ({}, True)):
        r = await ask(key, extra, bypass)
        assert "hit" not in r.headers.get("x-nexus-cache", ""), (extra, bypass)
    # Another tenant with the identical request is never served tenant A's entry.
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{live.admin}/admin/v1/tenants/{tenants.b}/keys", headers=headers, json={}
        )
        other_key = r.json()["key"]
    r = await ask(other_key)
    assert r.headers["x-nexus-cache"] == "miss"
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{live.admin}/admin/v1/tenants/{live.tenant}/cache/purge", headers=headers
        )
        assert r.status_code == 200, r.text
        assert r.json()["deleted"] >= 1
    assert (await ask(key)).headers["x-nexus-cache"] == "miss"
    actions = await live.owner.fetch(
        "SELECT action FROM nexus.audit_log WHERE tenant_id = $1 AND action = 'cache.purge'",
        live.tenant,
    )
    assert len(actions) == 1


async def test_console_read_endpoints_are_role_and_tenant_scoped(
    live: Live, tenants: Tenants
) -> None:
    """The console's model registry and limits views: content- and secret-free, read by the
    tenant's own roles, refused to another tenant's credentials."""
    headers = live.admin_headers()
    key = await live.new_key()
    async with httpx.AsyncClient(base_url=live.admin) as http:
        r = await http.put(
            f"/admin/v1/tenants/{live.tenant}/keys/{key['id']}/limits",
            headers=headers,
            json={"requests_per_minute": 50},
        )
        assert r.status_code == 204

        async def mint(role: str, tenant: uuid.UUID) -> dict[str, str]:
            r = await http.post(
                "/admin/v1/credentials",
                headers=headers,
                json={
                    "role": role,
                    "tenant_id": str(tenant),
                    "name": "console",
                    "expires_in_days": 1,
                },
            )
            assert r.status_code == 201, r.text
            return {"authorization": f"Bearer {r.json()['token']}"}

        viewer = await mint("viewer", live.tenant)
        other = await mint("viewer", tenants.b)
        models = await http.get(f"/admin/v1/tenants/{live.tenant}/models", headers=viewer)
        assert models.status_code == 200
        listed = models.json()["models"]
        assert any(m["alias"] == "t/echo" for m in listed)
        assert not any({"endpoint", "api_key_env"} & m.keys() for m in listed)
        limits = await http.get(f"/admin/v1/tenants/{live.tenant}/limits", headers=viewer)
        assert limits.status_code == 200
        assert {"api_key_id": key["id"], "requests_per_minute": 50}.items() <= next(
            row for row in limits.json()["limits"] if row["api_key_id"] == key["id"]
        ).items()
        r = await http.post(
            f"/admin/v1/tenants/{live.tenant}/routes",
            headers=headers,
            json={"name": "listed", "definition": {"strategy": "static", "candidates": ["t/echo"]}},
        )
        assert r.status_code == 201, r.text
        routes = await http.get(f"/admin/v1/tenants/{live.tenant}/routes", headers=viewer)
        assert routes.status_code == 200
        listed_route = next(x for x in routes.json()["routes"] if x["name"] == "listed")
        assert listed_route["versions"] == 1
        assert listed_route["active_version"] is None
        for path in ("models", "limits", "routes"):
            denied = await http.get(f"/admin/v1/tenants/{live.tenant}/{path}", headers=other)
            assert denied.status_code == 403, path
