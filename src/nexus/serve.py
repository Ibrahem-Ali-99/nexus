"""Composition root: wires settings, stores, adapters and both HTTP servers.

Run with ``uv run python -m nexus.serve``. The data plane and the admin API listen on separate
ports (AC-5). Shutdown (RL-7): readiness fails at once, new requests get 503, in-flight requests
and streams get ``NEXUS_DRAIN_GRACE_SECONDS``, after which open streams end with an SSE error.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import sys
from collections.abc import Generator
from dataclasses import dataclass

import httpx
import uvicorn

from nexus.api.app import (
    AdminServices,
    GatewayServices,
    create_admin_app,
    create_gateway_app,
)
from nexus.auth.admin import AdminAuthenticator, KeyService
from nexus.auth.keys import Peppers
from nexus.auth.principal import Authenticator
from nexus.config import Settings, get_settings
from nexus.metering.ledger import LedgerWriter, PostgresLedgerStore, SpillFiles
from nexus.pipeline.chat import ChatPipeline
from nexus.pipeline.drain import Drain
from nexus.policy.registry import Registry
from nexus.providers.egress import guarded_client
from nexus.providers.openai_compatible import OpenAICompatibleAdapter
from nexus.routing.strategy import StaticStrategy
from nexus.store.db import Database
from nexus.telemetry.logging import configure_logging
from nexus.telemetry.metrics import GatewayMetrics
from nexus.telemetry.tracing import configure_tracing

log = logging.getLogger("nexus.serve")


class ConfigurationError(Exception):
    pass


@dataclass
class Runtime:
    database: Database
    ledger: LedgerWriter
    gateway: GatewayServices
    admin: AdminServices
    clients: list[httpx.AsyncClient]

    async def close(self) -> None:
        await self.ledger.stop()
        for client in self.clients:
            await client.aclose()
        await self.database.close()


async def build_runtime(settings: Settings) -> Runtime:
    if settings.database_url is None:
        msg = "NEXUS_DATABASE_URL is required"
        raise ConfigurationError(msg)
    if settings.key_peppers is None:
        msg = "NEXUS_KEY_PEPPERS is required"
        raise ConfigurationError(msg)
    peppers = Peppers.from_json(
        settings.key_peppers.get_secret_value(), settings.key_pepper_current
    )
    database = await Database.connect(settings.database_url.get_secret_value())
    metrics = GatewayMetrics()
    drain = Drain()
    authenticator = Authenticator(
        database.auth_lookup,
        peppers,
        env=settings.env.value,
        ttl_seconds=settings.auth_cache_ttl_seconds,
    )
    strict = guarded_client(
        allow_private=False,
        connect_timeout=settings.upstream_connect_timeout_seconds,
        read_timeout=settings.upstream_read_timeout_seconds,
    )
    private = guarded_client(
        allow_private=True,
        connect_timeout=settings.upstream_connect_timeout_seconds,
        read_timeout=settings.upstream_read_timeout_seconds,
    )
    ledger = LedgerWriter(
        PostgresLedgerStore(database.tenant_transaction),
        SpillFiles(settings.usage_spill_dir),
        batch_size=settings.usage_batch_size,
        flush_interval=settings.usage_flush_interval_seconds,
        on_spill=metrics.ledger_spilled.inc,
    )
    pipeline = ChatPipeline(
        registry=Registry(database, ttl_seconds=settings.registry_cache_ttl_seconds),
        strategy=StaticStrategy(),
        adapters={"openai_compatible": OpenAICompatibleAdapter(strict, private)},
        ledger=ledger,
        metrics=metrics,
        drain=drain,
        secret=os.environ.get,  # deployment credentials are referenced by env-var NAME only
        heartbeat_seconds=settings.sse_heartbeat_seconds,
    )

    async def ready() -> bool:
        try:
            return await asyncio.wait_for(database.ping(), timeout=1.0)
        except Exception:  # any failure means not ready; the reason is logged, not returned
            log.warning("readiness check failed")
            return False

    gateway = GatewayServices(
        authenticator=authenticator,
        pipeline=pipeline,
        metrics=metrics,
        drain=drain,
        ready=ready,
        max_request_bytes=settings.max_request_bytes,
    )
    admin_token = settings.admin_token.get_secret_value() if settings.admin_token else None
    admin = AdminServices(
        admin=AdminAuthenticator(admin_token, bootstrap=settings.dev_bootstrap),
        keys=KeyService(database, peppers, env=settings.env.value),
        authenticator=authenticator,
        metrics=metrics,
        drain=drain,
        ready=ready,
    )
    return Runtime(database, ledger, gateway, admin, [strict, private])


class DrainingServer(uvicorn.Server):
    """Flip readiness and let in-flight work finish before uvicorn closes connections."""

    def __init__(self, config: uvicorn.Config, drain: Drain, grace_seconds: float) -> None:
        super().__init__(config)
        self._drain = drain
        self._grace = grace_seconds

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._drain.begin(self._grace)
        log.info("draining", extra={"nexus": {"in_flight": self._drain.in_flight}})
        # Streams still open at the deadline end themselves with an SSE error event; allow a
        # moment past the deadline for those final events to be written.
        await self._drain.wait_idle(self._grace + 2.0)
        await super().shutdown(sockets)


class _SecondaryServer(uvicorn.Server):
    """The admin server leaves signal handling to the gateway server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


async def run(settings: Settings) -> None:
    runtime = await build_runtime(settings)
    runtime.ledger.start()
    bootstrap = runtime.admin.admin.bootstrap_token
    if bootstrap is not None:
        # Development only (settings refuse it in production and on non-loopback binds).
        sys.stderr.write(f"NEXUS dev bootstrap admin token (single use): {bootstrap}\n")
    if not runtime.admin.admin.enabled:
        log.warning("admin API has no credential configured; admin endpoints will refuse all")
    gateway = DrainingServer(
        uvicorn.Config(
            create_gateway_app(runtime.gateway),
            host=settings.gateway_host,
            port=settings.gateway_port,
            access_log=False,
            log_config=None,
            timeout_graceful_shutdown=5,
        ),
        runtime.gateway.drain,
        settings.drain_grace_seconds,
    )
    admin = _SecondaryServer(
        uvicorn.Config(
            create_admin_app(runtime.admin),
            host=settings.admin_host,
            port=settings.admin_port,
            access_log=False,
            log_config=None,
        )
    )
    admin_task = asyncio.create_task(admin.serve())
    try:
        await gateway.serve()
    finally:
        admin.should_exit = True
        await admin_task
        await runtime.close()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    configure_tracing(settings.otlp_endpoint)
    try:
        asyncio.run(run(settings))
    except ConfigurationError as error:
        log.error("configuration error: %s", error)
        raise SystemExit(2) from error


if __name__ == "__main__":
    main()
