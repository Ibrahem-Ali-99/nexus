"""Cross-replica cache invalidation over Valkey pub/sub (AC-1 revocation, ADR-023).

Every control-plane change publishes ``{"kind": ..., "id": ...}`` on one channel after its
transaction commits. Each replica subscribes and drops the matching cache entries. Pub/sub has
no delivery guarantee, so correctness does not rest on it:

* while the subscription is not connected, :attr:`InvalidationBus.fresh` is False and callers
  bypass their caches (every request reads Postgres);
* on every (re)connect all caches are cleared, because messages may have been missed;
* without Valkey, caches are used only when this is the only replica.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

log = logging.getLogger(__name__)

CHANNEL = "nexus:invalidate"


class Kind(StrEnum):
    TENANT = "tenant"  # policy, lifecycle, budgets, limits, routes of one tenant
    KEY = "key"  # one API key (revocation, rotation, limits)
    DEPLOYMENT = "deployment"  # global registry rows


@dataclass(frozen=True)
class Event:
    kind: Kind
    id: uuid.UUID | None = None

    def encode(self) -> str:
        return json.dumps(
            {"kind": self.kind.value, "id": None if self.id is None else str(self.id)}
        )

    @classmethod
    def decode(cls, raw: bytes | str) -> Event:
        data = json.loads(raw)
        ident = data.get("id")
        return cls(Kind(data["kind"]), None if ident is None else uuid.UUID(ident))


class PubSubLike(Protocol):
    async def subscribe(self, *channels: str) -> None: ...

    async def get_message(
        self, *, ignore_subscribe_messages: bool, timeout: float | None
    ) -> dict[str, Any] | None: ...

    async def ping(self) -> object: ...

    async def aclose(self) -> None: ...


class RedisLike(Protocol):
    async def publish(self, channel: str, message: str) -> int: ...

    def pubsub(self) -> PubSubLike: ...


class InvalidationBus:
    def __init__(
        self,
        redis: RedisLike | None,
        *,
        replicas: int,
        apply: Callable[[Event], None],
        reset: Callable[[], None],
        retry_seconds: float = 1.0,
        ping_seconds: float = 5.0,
        on_state: Callable[[bool], None] | None = None,
        epoch: Callable[[], Awaitable[int]] | None = None,
        epoch_seconds: float = 2.0,
    ) -> None:
        self._redis = redis
        self._standalone = redis is None and replicas <= 1
        self._apply = apply
        self._reset = reset
        self._retry = retry_seconds
        # A half-open connection (NAT drop, failover without RST) delivers nothing and raises
        # nothing; a PING whose pong does not return within 3 intervals declares it dead.
        self._ping = ping_seconds
        self._on_state = on_state
        self._connected = False
        self._task: asyncio.Task[None] | None = None
        # Postgres backstop (migration 0007): a change whose event was never published still
        # moves the control epoch; polling it bounds staleness to ``epoch_seconds``.
        self._epoch = epoch
        self._epoch_seconds = epoch_seconds
        self._poller: asyncio.Task[None] | None = None
        self._seen_epoch: int | None = None

    @property
    def fresh(self) -> bool:
        """True when cached policy may be used: the subscription is live (or nothing else can
        change it)."""
        return self._standalone or self._connected

    def _set(self, connected: bool) -> None:
        if connected != self._connected:
            self._connected = connected
            if self._on_state is not None:
                self._on_state(connected)

    async def publish(self, event: Event) -> bool:
        """Announce a committed change. This replica applies it at once; the result says whether
        other replicas were told (False: they rely on cache bypass or their TTL backstop)."""
        self._apply(event)
        if self._redis is None:
            return self._standalone
        try:
            await self._redis.publish(CHANNEL, event.encode())
        except Exception as error:  # Valkey down: the change is committed regardless
            log.warning(
                "cache invalidation not published",
                extra={"nexus": {"kind": event.kind.value, "error": type(error).__name__}},
            )
            return False
        return True

    def start(self) -> None:
        if self._redis is not None and self._task is None:
            self._task = asyncio.create_task(self._run(), name="nexus-invalidation")
        if self._epoch is not None and self._poller is None:
            self._poller = asyncio.create_task(self._poll(), name="nexus-control-epoch")

    async def stop(self) -> None:
        for task in (self._task, self._poller):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._task = self._poller = None
        self._set(False)

    async def check_epoch(self) -> bool:
        """Read the control epoch once; clear every cache if it moved. Returns whether it
        moved. A read failure is raised to the caller (the poller logs and retries)."""
        if self._epoch is None:
            return False
        current = await self._epoch()
        moved = self._seen_epoch is not None and current != self._seen_epoch
        self._seen_epoch = current
        if moved:
            self._reset()
        return moved

    async def _poll(self) -> None:
        failing = False
        while True:
            try:
                await self.check_epoch()
                failing = False
            except asyncio.CancelledError:
                raise
            except Exception as error:  # Postgres unreachable: requests fail anyway
                if not failing:
                    log.warning(
                        "control epoch unreadable; relying on pub/sub and cache TTLs",
                        extra={"nexus": {"error": type(error).__name__}},
                    )
                failing = True
            await asyncio.sleep(self._epoch_seconds)

    async def _run(self) -> None:
        if self._redis is None:  # start() checks; kept explicit for the type checker
            return
        while True:
            pubsub = self._redis.pubsub()
            try:
                await pubsub.subscribe(CHANNEL)
                self._reset()  # messages may have been missed while disconnected
                self._set(True)
                loop = asyncio.get_running_loop()
                last_ping = last_pong = loop.time()
                while True:
                    now = loop.time()
                    if now - last_pong > 3 * self._ping:
                        raise ConnectionError("invalidation subscription silent")
                    if now - last_ping >= self._ping:
                        await pubsub.ping()
                        last_ping = now
                    message = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=min(1.0, self._ping)
                    )
                    if message is None:
                        continue
                    last_pong = loop.time()  # any traffic proves the connection is alive
                    if message.get("type") != "message":
                        continue
                    try:
                        event = Event.decode(message["data"])
                    except (ValueError, KeyError, TypeError):
                        log.warning("malformed invalidation message ignored; clearing caches")
                        self._reset()
                        continue
                    self._apply(event)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if self._connected:
                    log.warning(
                        "invalidation subscription lost; caches bypassed until it returns",
                        extra={"nexus": {"error": type(error).__name__}},
                    )
                self._set(False)
                await asyncio.sleep(self._retry)
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()
