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
import signal
import socket
import sys
import threading
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from datetime import timedelta
from types import FrameType
from typing import cast

import httpx
import redis.asyncio as redis_asyncio
import uvicorn
from uvicorn.server import HANDLED_SIGNALS

from nexus.api.app import (
    AdminServices,
    GatewayServices,
    create_admin_app,
    create_gateway_app,
)
from nexus.auth.admin import AdminAuthenticator, KeyService
from nexus.auth.keys import Peppers
from nexus.auth.principal import Authenticator
from nexus.cache.exact import ExactCache
from nexus.config import Settings, describe, get_settings
from nexus.governance.invalidation import Event, InvalidationBus, Kind, RedisLike
from nexus.governance.service import Governance
from nexus.metering.budget import BudgetLedger
from nexus.metering.ledger import (
    LedgerWriter,
    PostgresLedgerStore,
    SpillFiles,
    retention_cutoff,
)
from nexus.metering.limits import LimitStore, RateLimiter
from nexus.pipeline.chat import ChatPipeline
from nexus.pipeline.drain import Drain
from nexus.policy.registry import Registry
from nexus.policy.routes_store import RouteStore
from nexus.policy.shadow_store import ShadowStore
from nexus.providers.anthropic import AnthropicAdapter
from nexus.providers.egress import Reach, guarded_client
from nexus.providers.gemini import GeminiAdapter
from nexus.providers.openai_compatible import OpenAICompatibleAdapter, ResponseLimits
from nexus.resilience.health import BreakerConfig, HealthTracker, RetryConfig
from nexus.store.db import Database
from nexus.store.decisions import DecisionReader
from nexus.store.evaluation import EvalRunStore
from nexus.telemetry.logging import configure_logging
from nexus.telemetry.metrics import GatewayMetrics
from nexus.telemetry.tracing import configure_tracing

log = logging.getLogger("nexus.serve")


class ConfigurationError(Exception):
    pass


def provider_secret(name: str) -> str | None:
    """Resolve a deployment credential by env-var NAME.

    ``NEXUS_*`` variables hold the gateway's own secrets (peppers, admin token, database URLs)
    and are never handed to an upstream, whatever a registry row says (the migration enforces
    the same rule with a CHECK constraint).
    """
    if name.upper().startswith("NEXUS_"):
        return None
    return os.environ.get(name)


@dataclass
class Runtime:
    database: Database
    ledger: LedgerWriter
    gateway: GatewayServices
    admin: AdminServices
    clients: list[httpx.AsyncClient]
    budget: BudgetLedger
    sweep_interval: float
    redis: redis_asyncio.Redis | None = None
    bus: InvalidationBus | None = None
    admin_database: Database | None = None
    _sweeper: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.ledger.start()
        if self.bus is not None:
            self.bus.start()
        self._sweeper = asyncio.create_task(self._sweep_forever(), name="nexus-budget-sweeper")

    async def _sweep_forever(self) -> None:
        """Settle expired reservation leases (AC-3). Failures are logged and retried."""
        while True:
            await asyncio.sleep(self.sweep_interval)
            try:
                swept = await self.budget.sweep()
            except Exception:  # the ledger may be down; the next round retries
                log.warning("budget sweep failed", exc_info=True)
                continue
            if swept:
                self.gateway.metrics.budget_swept.inc(swept)
                log.info("budget leases swept", extra={"nexus": {"settled": swept}})

    async def close(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
        await self.gateway.pipeline.aclose()  # pending settlements and slot releases
        if self.bus is not None:
            await self.bus.stop()
        if self.admin_database is not None:
            await self.admin_database.close()
        if self.redis is not None:
            await self.redis.aclose()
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
    redis = None
    if settings.redis_url is not None:
        redis = redis_asyncio.from_url(
            settings.redis_url.get_secret_value(),
            socket_timeout=0.25,
            socket_connect_timeout=0.25,
        )
    else:
        log.warning("NEXUS_REDIS_URL is unset: rate limits are enforced per replica only")
    # Caches are bound to the bus below; until its subscription is live they are bypassed.
    caches = _Caches()
    bus = InvalidationBus(
        cast("RedisLike | None", redis),
        replicas=settings.replica_count,
        apply=caches.apply,
        reset=caches.reset,
        on_state=lambda up: metrics.invalidation_connected.set(1 if up else 0),
        epoch=lambda: _control_epoch(database),
        epoch_seconds=settings.control_epoch_poll_seconds,
    )

    def fresh() -> bool:
        return bus.fresh

    authenticator = Authenticator(
        database.auth_lookup,
        peppers,
        env=settings.env.value,
        ttl_seconds=settings.auth_cache_ttl_seconds,
        fresh=fresh,
    )
    strict, private, plain = (
        guarded_client(
            reach=reach,
            connect_timeout=settings.upstream_connect_timeout_seconds,
            read_timeout=settings.upstream_read_timeout_seconds,
            max_connections=settings.upstream_max_connections,
        )
        for reach in (Reach.PUBLIC, Reach.PRIVATE, Reach.PRIVATE_ONLY)
    )
    ledger = LedgerWriter(
        PostgresLedgerStore(database.tenant_transaction),
        SpillFiles(settings.usage_spill_dir),
        batch_size=settings.usage_batch_size,
        flush_interval=settings.usage_flush_interval_seconds,
        on_spill=metrics.ledger_spilled.inc,
        on_dead_letter=metrics.ledger_dead_lettered.inc,
        on_lost=metrics.ledger_lost.inc,
        retention_cutoff=lambda: retention_cutoff(settings.usage_retention_months),
    )
    metrics.ledger_queue.set_function(lambda: ledger.queued)
    registry = Registry(database, ttl_seconds=settings.registry_cache_ttl_seconds, fresh=fresh)
    routes = RouteStore(database, ttl_seconds=settings.registry_cache_ttl_seconds, fresh=fresh)
    budget = BudgetLedger(
        database,
        lease_seconds=settings.upstream_total_timeout_seconds
        + settings.budget_lease_margin_seconds,
        fresh=fresh,
    )
    caches.bind(authenticator, registry, routes, budget)
    limiter = RateLimiter(
        redis,
        replicas=settings.replica_count,
        lease_seconds=settings.upstream_total_timeout_seconds
        + settings.budget_lease_margin_seconds,
        on_degraded=lambda down: metrics.limiter_degraded.set(1 if down else 0),
    )
    limits = ResponseLimits(
        max_body_bytes=settings.upstream_max_response_bytes,
        max_event_bytes=settings.upstream_max_event_bytes,
        max_stream_bytes=settings.upstream_max_stream_bytes,
    )
    cache = None
    if settings.cache_key is not None:
        if redis is None:
            raise ValueError("NEXUS_CACHE_KEY needs NEXUS_REDIS_URL (the cache lives in Valkey)")
        cache = ExactCache.from_base64(
            redis, settings.cache_key.get_secret_value(),
            max_ttl_seconds=settings.cache_max_ttl_seconds, metrics=metrics,
        )  # fmt: skip
    pipeline = ChatPipeline(
        registry=registry,
        routes=routes,
        adapters={
            "openai_compatible": OpenAICompatibleAdapter(strict, private, plain, limits=limits),
            # Hosted APIs only: these adapters always use the public-reach client.
            "anthropic": AnthropicAdapter(strict, limits=limits),
            "gemini": GeminiAdapter(strict, limits=limits),
        },
        ledger=ledger,
        metrics=metrics,
        drain=drain,
        secret=provider_secret,
        heartbeat_seconds=settings.sse_heartbeat_seconds,
        budget=budget,
        limiter=limiter,
        health=HealthTracker(
            BreakerConfig(open_seconds=settings.breaker_open_seconds),
            on_transition=lambda name, state: metrics.breaker.labels(name, state.value).inc(),
        ),
        retry=RetryConfig(
            attempts_per_deployment=settings.retry_attempts_per_deployment,
            max_attempts=settings.retry_max_attempts,
        ),
        output_cap=settings.default_output_cap_tokens,
        ttft_timeout_seconds=settings.upstream_ttft_timeout_seconds,
        total_timeout_seconds=settings.upstream_total_timeout_seconds,
        cache=cache,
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
    static = AdminAuthenticator(admin_token, bootstrap=settings.dev_bootstrap)
    admin_database: Database | None = None
    if settings.admin_database_url is None:
        log.warning("NEXUS_ADMIN_DATABASE_URL is unset: the admin API refuses every request")
        admin = AdminServices(
            admin=static, keys=None, authenticator=authenticator, metrics=metrics,
            drain=drain, ready=ready,
        )  # fmt: skip
    else:
        admin_database = await Database.connect(settings.admin_database_url.get_secret_value())
        # Control-plane stores run as nexus_admin and never share the request caches.
        admin = AdminServices(
            admin=static,
            keys=KeyService(admin_database, peppers, env=settings.env.value),
            authenticator=authenticator,
            metrics=metrics,
            drain=drain,
            ready=ready,
            routes=RouteStore(admin_database, ttl_seconds=0),
            decisions=DecisionReader(admin_database),
            shadows=ShadowStore(admin_database),
            evaluations=EvalRunStore(admin_database),
            visible_aliases=lambda tenant_id: _aliases(registry, tenant_id),
            budgets=BudgetLedger(admin_database, lease_seconds=1, presence_cache_seconds=0),
            limits=LimitStore(admin_database),
            governance=Governance(
                admin_database, peppers, env=settings.env.value, static_check=static, bus=bus
            ),
            key_rotation_grace=timedelta(seconds=settings.key_rotation_grace_seconds),
            configuration=lambda: describe(settings),
            cache=cache,
            deployments=registry.deployments,
            route_gate_max_age=(
                timedelta(days=settings.route_gate_max_age_days)
                if settings.route_activation_gate == "enforce"
                else None
            ),
        )
    return Runtime(
        database,
        ledger,
        gateway,
        admin,
        [strict, private, plain],
        budget=budget,
        sweep_interval=settings.budget_sweep_interval_seconds,
        redis=redis,
        bus=bus,
        admin_database=admin_database,
    )


class _Caches:
    """Applies invalidation events to this replica's caches (ADR-023)."""

    def __init__(self) -> None:
        self._bound: tuple[Authenticator, Registry, RouteStore, BudgetLedger] | None = None

    def bind(
        self, auth: Authenticator, registry: Registry, routes: RouteStore, budget: BudgetLedger
    ) -> None:
        self._bound = (auth, registry, routes, budget)

    def apply(self, event: Event) -> None:
        if self._bound is None:
            return
        auth, registry, routes, budget = self._bound
        if event.kind is Kind.KEY and event.id is not None:
            auth.invalidate_key(event.id)
        elif event.kind is Kind.TENANT and event.id is not None:
            auth.invalidate_tenant(event.id)
            registry.invalidate(event.id)
            routes.invalidate(event.id)
            budget.invalidate(event.id)
        else:  # deployments, or an event without an id: drop everything
            self.reset()

    def reset(self) -> None:
        if self._bound is None:
            return
        auth, registry, routes, budget = self._bound
        auth.invalidate_all()
        registry.invalidate()
        routes.invalidate()
        budget.invalidate()


async def _control_epoch(database: Database) -> int:
    async with database.no_tenant_transaction() as conn:
        return int(await conn.fetchval("SELECT epoch FROM nexus.control_epoch"))


async def _aliases(registry: Registry, tenant_id: uuid.UUID) -> frozenset[str]:
    return frozenset(await registry.deployments(tenant_id))


class DrainingServer(uvicorn.Server):
    """Flip readiness and let in-flight work finish before uvicorn closes connections.

    uvicorn re-raises a captured SIGINT/SIGTERM once ``serve()`` returns, which would kill the
    process before the usage ledger is flushed. This server records the signal instead; the
    caller closes the runtime (flushing or spilling every record) and then exits with
    ``128 + signal``.
    """

    def __init__(self, config: uvicorn.Config, drain: Drain, grace_seconds: float) -> None:
        super().__init__(config)
        self._drain = drain
        self._grace = grace_seconds
        self.exit_signal: int | None = None

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self.exit_signal = sig
        super().handle_exit(sig, frame)

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        original = {sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS}
        try:
            yield
        finally:
            for sig, handler in original.items():
                signal.signal(sig, handler)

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


async def run(settings: Settings) -> int | None:
    """Serve until shut down; return the signal that stopped the server, if any."""
    runtime = await build_runtime(settings)
    runtime.start()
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
        try:
            await admin_task
        finally:
            await runtime.close()  # stops the ledger: every queued record is written or spilled
    return gateway.exit_signal


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    configure_tracing(settings.otlp_endpoint)
    try:
        exit_signal = asyncio.run(run(settings))
    except ConfigurationError as error:
        log.error("configuration error: %s", error)
        raise SystemExit(2) from error
    if exit_signal is not None:
        raise SystemExit(128 + exit_signal)


if __name__ == "__main__":
    main()
