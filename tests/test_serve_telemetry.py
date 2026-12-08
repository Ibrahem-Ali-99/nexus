"""Composition root, graceful drain (RL-7) and telemetry (OB-1, OB-3)."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys

import anyio
import pytest
import uvicorn
from opentelemetry import trace

from nexus.config import Settings
from nexus.pipeline.drain import Drain
from nexus.serve import ConfigurationError, DrainingServer, build_runtime, provider_secret
from nexus.telemetry import tracing
from nexus.telemetry.logging import JsonFormatter, configure_logging


@pytest.mark.anyio
@pytest.mark.parametrize(
    "missing",
    [
        {"database_url": None, "key_peppers": '{"1": "x"}'},
        {"database_url": "postgresql://x", "key_peppers": None},
    ],
)
async def test_runtime_refuses_incomplete_configuration(missing: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError):
        await build_runtime(Settings(**missing))  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_draining_server_waits_for_in_flight_work() -> None:
    drain = Drain()

    async def app(scope: dict[str, object], receive: object, send: object) -> None:
        if scope["type"] == "lifespan":
            return

    server = DrainingServer(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, lifespan="off"),
        drain,
        grace_seconds=0.3,
    )
    task = asyncio.create_task(server.serve())
    with anyio.fail_after(5):
        while not server.started:
            await anyio.sleep(0.01)
    drain.enter()  # one request still in flight
    server.should_exit = True
    with anyio.fail_after(5):
        while not drain.draining:  # readiness flips first
            await anyio.sleep(0.01)
    await anyio.sleep(0.15)
    assert not task.done()  # shutdown is waiting for the in-flight request
    drain.exit()
    with anyio.fail_after(2):  # and completes promptly once it finishes
        await task
    assert drain.in_flight == 0


@pytest.mark.anyio
async def test_drain_wait_times_out() -> None:
    drain = Drain()
    drain.enter()
    assert not await drain.wait_idle(0.05)
    drain.begin(0.0)
    assert drain.expired()
    drain.exit()
    drain.exit()  # never negative
    assert drain.in_flight == 0
    assert await drain.wait_idle(0.05)


def test_json_logs_carry_only_explicit_fields() -> None:
    record = logging.LogRecord("nexus.x", logging.INFO, __file__, 1, "request", None, None)
    record.nexus = {"request_id": "r1", "status": "ok"}  # type: ignore[attr-defined]
    record.body = {"messages": "secret prompt"}  # arbitrary attributes are never emitted
    try:
        raise ValueError("secret prompt in an exception message")
    except ValueError:
        record.exc_info = sys.exc_info()
    line = JsonFormatter().format(record)
    payload = json.loads(line)
    assert payload["request_id"] == "r1"
    assert payload["exc_type"] == "ValueError"
    assert "secret prompt" not in line


def test_configure_logging_installs_one_json_handler() -> None:
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    try:
        configure_logging("WARNING")
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JsonFormatter)
        assert root.level == logging.WARNING
    finally:
        root.handlers[:], root.level = saved[0], saved[1]


def test_tracing_is_noop_without_endpoint_and_exports_with_one() -> None:
    assert tracing.configure_tracing(None) is None
    provider = tracing.configure_tracing("http://127.0.0.1:9")
    assert provider is not None
    try:
        with tracing.tracer().start_as_current_span("t") as span:
            assert span.get_span_context().is_valid
            assert trace.get_current_span() is span
    finally:
        provider.shutdown()


def test_provider_secret_never_exposes_gateway_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_ADMIN_TOKEN", "a" * 40)
    monkeypatch.setenv("PROVIDER_KEY", "sk-test")
    assert provider_secret("NEXUS_ADMIN_TOKEN") is None
    assert provider_secret("nexus_admin_token") is None
    assert provider_secret("PROVIDER_KEY") == "sk-test"


def test_draining_server_records_signals_instead_of_re_raising() -> None:
    """uvicorn re-raises a captured signal after serve(); that would skip the ledger flush."""
    server = DrainingServer(uvicorn.Config(app=None), Drain(), grace_seconds=0)
    before = signal.getsignal(signal.SIGINT)
    with server.capture_signals():
        assert signal.getsignal(signal.SIGINT) == server.handle_exit
        server.handle_exit(signal.SIGINT, None)
    # Leaving the context restored the handler and raised nothing (no KeyboardInterrupt).
    assert signal.getsignal(signal.SIGINT) == before
    assert server.should_exit
    assert server.exit_signal == signal.SIGINT
