"""Graceful shutdown state (RL-7): readiness flips first, in-flight work gets a grace period."""

from __future__ import annotations

import asyncio
import time


class Drain:
    def __init__(self) -> None:
        self._deadline: float | None = None
        self._in_flight = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def draining(self) -> bool:
        return self._deadline is not None

    @property
    def in_flight(self) -> int:
        return self._in_flight

    def remaining(self) -> float | None:
        """Seconds until the drain deadline, or None when not draining."""
        if self._deadline is None:
            return None
        return self._deadline - time.monotonic()

    def expired(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def begin(self, grace_seconds: float) -> None:
        if self._deadline is None:
            self._deadline = time.monotonic() + grace_seconds

    def enter(self) -> None:
        self._in_flight += 1
        self._idle.clear()

    def exit(self) -> None:
        self._in_flight -= 1
        if self._in_flight <= 0:
            self._in_flight = 0
            self._idle.set()

    async def wait_idle(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._idle.wait(), timeout)
        except TimeoutError:
            return False
        return True
