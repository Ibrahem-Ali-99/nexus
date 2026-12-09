"""Data plane end to end over real sockets: gateway (uvicorn) → hardened client → mock (uvicorn).

Covers GW-1/3/8/9/10, PV-1/2/6, the error envelope and RL-7 drain. Postgres is replaced by
in-memory fakes here; the database paths are covered by tests/integration.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import socket
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal

import anyio
import httpx
import pytest
import uvicorn
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nexus.api.app import GatewayServices, create_gateway_app
from nexus.auth.keys import Peppers, issue_key
from nexus.auth.principal import Authenticator
from nexus.evaluation import replay
from nexus.metering.ledger import DecisionRecord, UsageRecord
from nexus.pipeline.chat import ChatPipeline
from nexus.pipeline.drain import Drain
from nexus.policy import selection
from nexus.policy.model import Deployment, Price
from nexus.policy.routes_store import ActiveRoute, Shadow
from nexus.providers import mock
from nexus.providers.egress import Reach, guarded_client
from nexus.providers.openai_compatible import OpenAICompatibleAdapter
from nexus.routing.routes import RoutePolicy, parse_policy
from nexus.routing.strategy import Decision
from nexus.store.db import KeyRecord, StoreUnavailableError
from nexus.telemetry import tracing
from nexus.telemetry.metrics import GatewayMetrics
from nexus.tiers import PrivacyTier

pytestmark = pytest.mark.anyio

TENANT = uuid.UUID("00000000-0000-4000-8000-000000000001")
UPSTREAMS = {
    "mock/echo": "mock-echo",
    "mock/429": "mock-echo:status=429,retry_after=7",
    "mock/500": "mock-echo:status=500",
    "mock/400": "mock-echo:status=400",
    "mock/drop": "mock-echo:drop=2,tokens=5",
    "mock/slow": "mock-echo:ttft=400,tokens=2",
    "mock/long": "mock-echo:tokens=200,tpot=20",
    "mock/error-event": "mock-echo:error_after=2,tokens=5",
    "mock/think": "mock-echo:think=400,tokens=2",
    "mock/stall": "mock-echo:tokens=3,tpot=5000",
    "mock/401": "mock-echo:status=401",
    "mock/inf-retry": "mock-echo:status=429,bad_retry_after=1",
    "mock/empty-usage": "mock-echo:empty_usage=1,tokens=4",
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Observed:
    """Mock-side observer: did each upstream response finish, or was it cut off?"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.finished: list[bool] = []
        self.bodies: list[dict[str, object]] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        done = False
        chunks: list[bytes] = []

        async def capture_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    self.bodies.append(json.loads(b"".join(chunks)))
            return message

        async def capture_send(message: Message) -> None:
            nonlocal done
            if message["type"] == "http.response.body" and not message.get("more_body"):
                done = True
            await send(message)

        try:
            await self.app(scope, capture_receive, capture_send)
        finally:
            self.finished.append(done)


@dataclass
class FakeRegistry:
    items: dict[str, Deployment]
    fail: bool = False

    async def deployments(self, tenant_id: uuid.UUID) -> dict[str, Deployment]:
        if self.fail:
            msg = "down"
            raise StoreUnavailableError(msg)
        assert tenant_id == TENANT
        return self.items


@dataclass
class FakeRoutes:
    items: dict[str, ActiveRoute] = field(default_factory=dict)
    shadow_permits: int = 1_000_000  # leased shadow decisions (migration 0009)

    def shadow_permit(self, tenant_id: uuid.UUID, shadow: Shadow) -> bool:
        if self.shadow_permits <= 0:
            return False
        self.shadow_permits -= 1
        return True

    async def active(self, tenant_id: uuid.UUID) -> dict[str, ActiveRoute]:
        assert tenant_id == TENANT
        return self.items

    def put(self, name: str, version: int, definition: dict[str, object]) -> None:
        self.items[name] = ActiveRoute(
            name, version, definition, parse_policy(name, version, definition)
        )


@dataclass
class Sink:
    records: list[UsageRecord] = field(default_factory=list)

    def submit(self, record: UsageRecord) -> None:
        self.records.append(record)


@dataclass
class Stack:
    url: str
    key: str
    sink: Sink
    observed: Observed
    drain: Drain
    registry: FakeRegistry
    metrics: GatewayMetrics
    routes: FakeRoutes
    lookup_fail: list[bool]

    def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.key}"}

    async def wait_records(self, count: int, timeout: float = 3.0) -> list[UsageRecord]:
        with anyio.fail_after(timeout):
            while len(self.sink.records) < count:
                await anyio.sleep(0.02)
        return self.sink.records


async def _serve(app: ASGIApp, port: int) -> tuple[uvicorn.Server, asyncio.Task[None]]:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
    )
    task = asyncio.create_task(server.serve())
    with anyio.fail_after(10):
        while not server.started:
            await anyio.sleep(0.01)
    return server, task


@pytest.fixture
async def stack() -> AsyncIterator[Stack]:
    mock_port, gateway_port = _free_port(), _free_port()
    observed = Observed(mock.create_app())
    mock_server, mock_task = await _serve(observed, mock_port)

    def deployment(alias: str, upstream: str, **extra: object) -> Deployment:
        values: dict[str, object] = {
            "id": uuid.uuid4(),
            "alias": alias,
            "provider": "openai_compatible",
            "upstream_model": upstream,
            "endpoint": f"http://127.0.0.1:{mock_port}/v1",
            "api_key_env": None,
            "privacy_tier": PrivacyTier.RESTRICTED,
            "region": "local",
            "context_window": 100_000,
            "max_output_tokens": 4096,
            "capabilities": frozenset({"tools", "seed"}),
            "allow_private_network": True,
            "enabled": True,
            "price": Price(Decimal("1.0"), Decimal("2.0")),
        }
        values.update(extra)
        return Deployment(**values)  # type: ignore[arg-type]

    items = {alias: deployment(alias, upstream) for alias, upstream in UPSTREAMS.items()}
    items["mock/public"] = deployment("mock/public", "mock-echo", privacy_tier=PrivacyTier.PUBLIC)
    items["mock/secret"] = deployment("mock/secret", "mock-echo", api_key_env="NEXUS_TEST_UNSET")
    registry = FakeRegistry(items)
    routes = FakeRoutes()

    peppers = Peppers({1: b"p" * 32}, 1)
    issued = issue_key("test", peppers)
    lookup_fail = [False]

    async def lookup(prefix: str) -> KeyRecord | None:
        if lookup_fail[0]:
            msg = "down"
            raise StoreUnavailableError(msg)
        if prefix != issued.prefix:
            return None
        return KeyRecord(
            api_key_id=uuid.uuid4(),
            tenant_id=TENANT,
            project_id=None,
            hash=issued.hash,
            pepper_id=1,
            key_floor="public",
            tenant_floor="public",
            allowed_regions=(),
            allowed_models=(),
            expires_at=None,
            revoked_at=None,
        )

    clients = [
        guarded_client(reach=Reach.PUBLIC, connect_timeout=2, read_timeout=10),
        guarded_client(reach=Reach.PRIVATE, connect_timeout=2, read_timeout=10),
        guarded_client(reach=Reach.PRIVATE_ONLY, connect_timeout=2, read_timeout=10),
    ]
    sink, metrics, drain = Sink(), GatewayMetrics(), Drain()
    pipeline = ChatPipeline(
        registry=registry,
        routes=routes,
        adapters={"openai_compatible": OpenAICompatibleAdapter(*clients)},
        ledger=sink,
        metrics=metrics,
        drain=drain,
        secret=lambda name: None,
        heartbeat_seconds=0.1,
    )

    async def ready() -> bool:
        return True

    app = create_gateway_app(
        GatewayServices(
            authenticator=Authenticator(lookup, peppers, env="test", ttl_seconds=0),
            pipeline=pipeline,
            metrics=metrics,
            drain=drain,
            ready=ready,
            max_request_bytes=4096,
        )
    )
    gateway_server, gateway_task = await _serve(app, gateway_port)
    try:
        yield Stack(
            url=f"http://127.0.0.1:{gateway_port}",
            key=issued.plaintext,
            sink=sink,
            observed=observed,
            drain=drain,
            registry=registry,
            metrics=metrics,
            lookup_fail=lookup_fail,
            routes=routes,
        )
    finally:
        gateway_server.should_exit = True
        mock_server.should_exit = True
        await gateway_task
        await mock_task
        for client in clients:
            await client.aclose()


def _body(model: str = "mock/echo", **extra: object) -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": "hello world!"}]} | extra


def _content(event: str) -> str:
    choices = json.loads(event).get("choices") or [{}]
    return str(choices[0].get("delta", {}).get("content") or "")


def _events(text: str) -> list[str]:
    return [line[6:] for line in text.split("\n") if line.startswith("data: ")]


async def test_non_streaming_completion(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions", headers=stack.headers(), json=_body(max_tokens=3)
        )
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "tok0 tok1 tok2"
    assert r.headers["x-nexus-model"] == "mock/echo"
    assert r.headers["x-nexus-route-reason"] == "concrete_alias"
    uuid.UUID(r.headers["x-nexus-request-id"])
    # prompt 12 chars -> 3 tokens at $1/Mtok, 3 output tokens at $2/Mtok
    assert r.headers["x-nexus-cost-usd"] == "0.000009000"
    upstream = stack.observed.bodies[-1]
    assert upstream["model"] == "mock-echo"  # alias replaced by the deployment's upstream name
    assert "stream_options" not in upstream
    [record] = await stack.wait_records(1)
    assert (record.status, record.in_tokens, record.out_tokens) == ("ok", 3, 3)
    assert not record.usage_estimated
    assert record.cost_usd == Decimal("0.000009000")
    assert record.decision is not None
    assert record.decision.chosen == "mock/echo"


async def test_stream_without_include_usage_strips_usage_but_meters_it(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body(stream=True, max_tokens=4),
        )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "content-length" not in r.headers
    events = _events(r.text)
    assert events[-1] == "[DONE]"
    assert not any('"usage"' in e for e in events)
    assert stack.observed.bodies[-1]["stream_options"] == {"include_usage": True}
    [record] = await stack.wait_records(1)
    assert (record.status, record.out_tokens, record.usage_estimated) == ("ok", 4, False)
    assert record.ttft_ms is not None


async def test_stream_with_include_usage_forwards_usage_chunk(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body(stream=True, max_tokens=2, stream_options={"include_usage": True}),
        )
    usage = [json.loads(e)["usage"] for e in _events(r.text) if '"usage"' in e]
    assert usage == [{"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}]


async def test_mid_stream_drop_gives_sse_error_and_estimated_usage(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/drop", stream=True),
        )
    events = _events(r.text)
    assert events[-1] == "[DONE]"
    error = json.loads(events[-2])["error"]
    assert error["code"] == "upstream_stream_failed"
    assert "must not leak" not in r.text
    [record] = await stack.wait_records(1)
    assert (record.status, record.usage_estimated) == ("upstream_error", True)
    assert record.out_tokens == 2  # counted content chunks
    assert record.in_tokens == 3


@pytest.mark.parametrize(
    ("model", "status", "code", "retry_after"),
    [
        ("mock/429", 429, "rate_limited", "7"),
        ("mock/500", 503, "upstream_unavailable", "1"),
        ("mock/400", 400, "upstream_rejected", None),
        ("mock/401", 502, "bad_upstream_response", None),  # operator fault, not the client's
        ("mock/inf-retry", 429, "rate_limited", "1"),  # non-finite retry-after is ignored
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_upstream_errors_before_first_byte(
    stack: Stack, model: str, status: int, code: str, retry_after: str | None, stream: bool
) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body(model, stream=stream),
        )
    assert r.status_code == status
    assert r.json()["error"]["code"] == code
    assert set(r.json()["error"]) == {"type", "code", "message", "param"}
    assert r.headers.get("retry-after") == retry_after
    assert "must not leak" not in r.text  # upstream bodies never reach the client
    [record] = await stack.wait_records(1)
    assert (record.status, record.error_code) == ("upstream_error", code)


async def test_client_disconnect_cancels_upstream(stack: Stack) -> None:
    async with (
        httpx.AsyncClient() as client,
        client.stream(
            "POST",
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/long", stream=True),
        ) as r,
    ):
        seen = 0
        async for line in r.aiter_lines():
            if line.startswith("data: ") and _content(line[6:]):
                seen += 1
                if seen == 3:
                    break
    # 200 tokens at 20 ms would take ~4 s; the upstream must be cut off well before that.
    [record] = await stack.wait_records(1, timeout=2.0)
    assert record.status == "cancelled"
    assert record.usage_estimated
    assert record.out_tokens >= 3
    with anyio.fail_after(2):
        while not stack.observed.finished:
            await anyio.sleep(0.02)
    assert stack.observed.finished == [False]


async def test_heartbeats_while_waiting_for_first_token(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/slow", stream=True),
        )
    assert r.text.startswith(": keep-alive\n\n")
    assert _events(r.text)[-1] == "[DONE]"


async def test_drain_ends_streams_and_refuses_new_work(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        async with client.stream(
            "POST",
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/long", stream=True),
        ) as r:
            lines: list[str] = []
            async for line in r.aiter_lines():
                lines.append(line)
                if len(lines) == 4:
                    stack.drain.begin(0.2)
                    ready = await client.get(f"{stack.url}/readyz")
                    assert ready.status_code == 503
                    refused = await client.post(
                        f"{stack.url}/v1/chat/completions", headers=stack.headers(), json=_body()
                    )
                    assert refused.status_code == 503
                    assert refused.json()["error"]["code"] == "service_unavailable"
        events = [line[6:] for line in lines if line.startswith("data: ")]
        assert events[-1] == "[DONE]"
        assert json.loads(events[-2])["error"]["code"] == "server_shutting_down"
    assert await stack.drain.wait_idle(1.0)


@pytest.mark.parametrize(
    ("headers", "body", "status", "code"),
    [
        ({}, _body(), 401, "invalid_api_key"),
        ({"authorization": "Bearer nope"}, _body(), 401, "invalid_api_key"),
        (None, "{not json", 400, "invalid_request"),
        (None, _body(frobnicate=1), 400, "unknown_parameter"),
        (None, _body("unknown/model"), 422, "no_eligible_model"),
        (None, _body(logprobs=True), 422, "no_eligible_model"),  # capability not declared
        (None, _body("mock/public"), 200, None),
        (None, _body("mock/public", nexus={"classification": "zdr"}), 422, "no_eligible_model"),
        (None, _body("mock/secret"), 503, "upstream_unavailable"),  # credential not configured
        (None, _body(padding="x" * 5000), 413, "request_too_large"),
        (
            None,
            '{"model":"mock/echo","messages":[{"role":"user"}],"temperature":NaN}',
            400,
            "invalid_request",
        ),
        (
            None,
            '{"model":"mock/echo","messages":[{"role":"user","content":"\\ud800"}]}',
            400,
            "invalid_request",
        ),
        (None, "[" * 3000, 400, "invalid_request"),
        (None, '{"model":"x\\u0000","messages":[{"role":"user"}]}', 400, "invalid_request"),
    ],
)
async def test_request_errors(
    stack: Stack, headers: dict[str, str] | None, body: object, status: int, code: str | None
) -> None:
    content = body if isinstance(body, str) else json.dumps(body)
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers() if headers is None else headers,
            content=content,
        )
    assert r.status_code == status
    if code is not None:
        assert r.json()["error"]["code"] == code
        assert "x-nexus-request-id" in r.headers


async def test_rejections_after_auth_are_recorded_with_decision(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/public", nexus={"classification": "restricted"}),
        )
    [record] = await stack.wait_records(1)
    assert (record.status, record.http_status, record.error_code) == (
        "rejected",
        422,
        "no_eligible_model",
    )
    assert record.decision is not None
    assert record.decision.classification_inputs["effective"] == "restricted"
    assert {"model": "mock/public", "status": "privacy_tier"} in record.decision.top_candidates


async def test_store_outage_is_503_not_500(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        stack.lookup_fail[0] = True
        r = await client.post(
            f"{stack.url}/v1/chat/completions", headers=stack.headers(), json=_body()
        )
        assert r.status_code == 503
        stack.lookup_fail[0] = False
        stack.registry.fail = True
        r = await client.post(
            f"{stack.url}/v1/chat/completions", headers=stack.headers(), json=_body()
        )
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "service_unavailable"


async def test_health_and_metrics(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        assert (await client.get(f"{stack.url}/livez")).status_code == 200
        assert (await client.get(f"{stack.url}/readyz")).status_code == 200
        await client.post(f"{stack.url}/v1/chat/completions", headers=stack.headers(), json=_body())
    text = generate_latest(stack.metrics.registry).decode()
    assert 'nexus_requests_total{model="mock/echo",status="ok",stream="false"} 1.0' in text
    assert "nexus_gateway_overhead_seconds_bucket" in text
    assert str(TENANT) not in text  # no tenant identifiers in metric labels


async def test_upstream_error_event_mid_stream_is_sanitised(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/error-event", stream=True),
        )
    assert "must not leak" not in r.text  # the upstream's error text never reaches the client
    events = _events(r.text)
    assert events[-1] == "[DONE]"
    assert json.loads(events[-2])["error"]["code"] == "upstream_stream_failed"
    [record] = await stack.wait_records(1)
    assert (record.status, record.error_code) == ("upstream_error", "upstream_stream_failed")
    assert record.usage_estimated


async def test_heartbeats_continue_while_the_upstream_pauses_mid_stream(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/think", stream=True),
        )
    lines = [line for line in r.text.split("\n\n") if line]
    role_index = next(i for i, line in enumerate(lines) if line.startswith("data: "))
    first_content = next(
        i for i, line in enumerate(lines) if line.startswith("data: {") and _content(line[6:])
    )
    # The role chunk arrives at once; the reasoning pause after it still gets heartbeats.
    assert any(line == ": keep-alive" for line in lines[role_index:first_content])
    assert _events(r.text)[-1] == "[DONE]"


async def test_drain_cuts_a_stream_stalled_between_chunks(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        async with client.stream(
            "POST",
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/stall", stream=True),
        ) as r:
            lines: list[str] = []
            async for line in r.aiter_lines():
                lines.append(line)
                if line.startswith("data: {") and _content(line[6:]) and not stack.drain.draining:
                    # First token seen; the next one is 5 s away.
                    began = time.perf_counter()
                    stack.drain.begin(0.2)
        elapsed = time.perf_counter() - began
    events = [line[6:] for line in lines if line.startswith("data: ")]
    assert json.loads(events[-2])["error"]["code"] == "server_shutting_down"
    assert elapsed < 1.5  # bounded by the deadline, not by the 5 s upstream pause
    [record] = await stack.wait_records(1)
    assert record.error_code == "server_shutting_down"
    with anyio.fail_after(2):
        while not stack.observed.finished:
            await anyio.sleep(0.02)
    assert stack.observed.finished == [False]  # the upstream was cut, not left running


async def test_empty_upstream_usage_is_estimated_not_billed_as_zero(stack: Stack) -> None:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=_body("mock/empty-usage"),
        )
    assert r.status_code == 200
    [record] = await stack.wait_records(1)
    assert record.usage_estimated
    assert record.out_tokens > 0


@pytest.mark.parametrize("stream", [False, True])
async def test_requests_get_content_free_spans_linked_to_the_ledger(
    stack: Stack, stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "tracer", lambda: provider.get_tracer("test"))
    sentinel = "SENTINEL-PROMPT-7f3a"
    body = {"model": "mock/echo", "messages": [{"role": "user", "content": sentinel}]}
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{stack.url}/v1/chat/completions",
            headers=stack.headers(),
            json=body | {"stream": stream},
        )
    assert r.status_code == 200
    [record] = await stack.wait_records(1)
    [span] = exporter.get_finished_spans()  # ended, exactly once
    attributes = dict(span.attributes or {})
    assert span.name == "nexus.chat"
    assert attributes["nexus.status"] == "ok"
    assert attributes[tracing.GEN_AI_OUTPUT_TOKENS] == record.out_tokens
    assert record.trace_id == format(span.context.trace_id, "032x")
    assert sentinel not in json.dumps({k: str(v) for k, v in attributes.items()})
    assert "tok0" not in json.dumps({k: str(v) for k, v in attributes.items()})


# M3a: routes, decision records, fail-closed selection ----------------------------------------
async def _post(stack: Stack, body: dict[str, object]) -> httpx.Response:
    async with httpx.AsyncClient() as client:
        return await client.post(
            f"{stack.url}/v1/chat/completions", headers=stack.headers(), json=body
        )


async def test_cheapest_route_picks_the_cheapest_eligible_candidate(stack: Stack) -> None:
    cheap = dataclasses.replace(
        stack.registry.items["mock/echo"],
        alias="mock/cheap",
        price=Price(Decimal("0.1"), Decimal("0.2")),
    )
    stack.registry.items["mock/cheap"] = cheap
    stack.routes.put(
        "support", 3, {"strategy": "cheapest", "candidates": ["mock/echo", "mock/cheap"]}
    )
    r = await _post(stack, _body("support", max_tokens=2))
    assert r.status_code == 200
    assert r.headers["x-nexus-model"] == "mock/cheap"
    assert r.headers["x-nexus-route-reason"] == "cheapest"
    assert r.headers["x-nexus-policy-version"] == "support@v3"
    assert stack.observed.bodies[-1]["model"] == "mock-echo"
    [record] = await stack.wait_records(1)
    decision = record.decision
    assert decision is not None
    assert (decision.route, decision.route_version, decision.chosen) == ("support", 3, "mock/cheap")
    assert decision.candidates == [
        {"model": "mock/echo", "status": "eligible", "rank": 2},
        {"model": "mock/cheap", "status": "eligible", "rank": 1},
    ]
    assert replay.mismatches(_stored(decision)) == []


async def test_route_with_no_eligible_candidate_fails_closed_with_reasons(stack: Stack) -> None:
    stack.routes.put(
        "private",
        1,
        {"strategy": "rule", "candidates": ["mock/public", "nope"], "default_model": "mock/public"},
    )
    r = await _post(stack, _body("private", nexus={"classification": "zdr"}))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "no_eligible_model"
    assert "privacy_tier" not in r.text  # detailed reasons stay in the decision record
    assert not stack.observed.bodies  # nothing left the gateway
    [record] = await stack.wait_records(1)
    assert record.decision is not None
    assert record.decision.candidates == [
        {"model": "mock/public", "status": "privacy_tier"},
        {"model": "nope", "status": "unknown_model"},
    ]
    assert replay.mismatches(_stored(record.decision)) == []


async def test_route_regions_narrow_and_tenant_allow_list_applies(stack: Stack) -> None:
    stack.routes.put(
        "eu", 1, {"strategy": "static", "candidates": ["mock/echo"], "allowed_regions": ["eu"]}
    )
    r = await _post(stack, _body("eu"))
    assert r.status_code == 422
    [record] = await stack.wait_records(1)
    assert record.decision is not None
    assert record.decision.candidates == [{"model": "mock/echo", "status": "route_region"}]


async def test_a_strategy_choosing_an_ineligible_model_fails_closed(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial: a faulty strategy must not be able to bypass the hard-constraint filter."""

    def rogue(policy: RoutePolicy, features: object, eligible: object) -> Decision:
        return Decision("static", policy.policy_version, "mock/public", "static", ())

    monkeypatch.setattr(selection, "decide_route", rogue)
    stack.routes.put("r", 1, {"strategy": "static", "candidates": ["mock/public"]})
    r = await _post(stack, _body("r", nexus={"classification": "restricted"}))
    assert r.status_code == 503  # an internal fault, not the caller's error
    assert r.json()["error"]["code"] == "service_unavailable"
    assert not stack.observed.bodies


async def test_an_unparseable_active_route_fails_closed(stack: Stack) -> None:
    stack.routes.items["broken"] = ActiveRoute("broken", 1, {"strategy": "?"}, None, "bad")
    r = await _post(stack, _body("broken"))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "service_unavailable"
    assert not stack.observed.bodies


async def test_a_refused_egress_permit_fails_closed_with_503(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial: if the permit refuses a deployment the filter let through, nothing leaves."""
    from nexus.pipeline import chat as chat_module  # noqa: PLC0415
    from nexus.providers.egress import EgressDeniedError  # noqa: PLC0415

    def refuse(**_: object) -> object:
        msg = "denied"
        raise EgressDeniedError(msg)

    monkeypatch.setattr(chat_module, "EgressPermit", refuse)
    r = await _post(stack, _body("mock/echo", max_tokens=2))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "service_unavailable"
    assert not stack.observed.bodies


async def test_a_concrete_alias_wins_over_a_same_named_route(stack: Stack) -> None:
    stack.routes.put("mock/echo", 1, {"strategy": "static", "candidates": ["mock/public"]})
    r = await _post(stack, _body("mock/echo", max_tokens=2))
    assert r.status_code == 200
    assert r.headers["x-nexus-model"] == "mock/echo"


def _stored(decision: DecisionRecord) -> dict[str, object]:
    """The decision as the ledger persists it (JSON round trip of the jsonb columns)."""
    return json.loads(
        json.dumps(
            {
                "chosen": decision.chosen,
                "reason_code": decision.reason_code,
                "strategy": decision.strategy,
                "policy_version": decision.policy_version,
                "candidates": decision.candidates,
                "inputs": decision.inputs,
            }
        )
    )
