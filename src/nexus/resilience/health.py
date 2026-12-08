"""Per-deployment circuit breaker and quota state (RL-3), plus retry pacing (RL-1).

Everything here is in-process and clock-injected so it is deterministic under test. Each gateway
replica keeps its own view: a deployment that fails is excluded by every replica that observes
the failures (ARCHITECTURE §7 names Redis-shared breaker state; ADR-022 defers it).

* The **error breaker** opens on 5xx/timeouts/connection failures only. It needs a minimum
  number of recent calls and a failure ratio, stays open for a cool-down, then admits a single
  probe (half-open); the probe's outcome closes or re-opens it.
* **Quota exhaustion** (429) is a separate state with its own expiry from ``retry-after``, so a
  burst from one tenant does not open the error circuit for everyone.
"""

from __future__ import annotations

import random
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class Availability(StrEnum):
    AVAILABLE = "available"
    CIRCUIT_OPEN = "circuit_open"
    QUOTA_EXHAUSTED = "quota_exhausted"


@dataclass(frozen=True)
class BreakerConfig:
    window_seconds: float = 30.0
    min_calls: int = 5
    failure_ratio: float = 0.5
    open_seconds: float = 10.0
    max_quota_seconds: float = 60.0  # cap on a provider-supplied retry-after


@dataclass
class _Deployment:
    calls: deque[tuple[float, bool]] = field(default_factory=deque)  # (time, failed)
    state: BreakerState = BreakerState.CLOSED
    opened_at: float = 0.0
    probe_in_flight: bool = False
    probe_claimed_at: float = 0.0
    quota_until: float = 0.0


class HealthTracker:
    """Breaker and quota state for every deployment this replica has called."""

    def __init__(
        self,
        config: BreakerConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        on_transition: Callable[[str, BreakerState], None] | None = None,
    ) -> None:
        self._config = config or BreakerConfig()
        self._clock = clock
        self._on_transition = on_transition
        self._items: dict[str, _Deployment] = {}

    def _item(self, deployment: str) -> _Deployment:
        return self._items.setdefault(deployment, _Deployment())

    def _set(self, deployment: str, item: _Deployment, state: BreakerState) -> None:
        if item.state is not state:
            item.state = state
            if self._on_transition is not None:
                self._on_transition(deployment, state)

    def state(self, deployment: str) -> BreakerState:
        return self._item(deployment).state

    def availability(self, deployment: str) -> Availability:
        """Whether a new attempt may go to ``deployment`` now. Claims the half-open probe."""
        item = self._item(deployment)
        now = self._clock()
        if now < item.quota_until:
            return Availability.QUOTA_EXHAUSTED
        if item.state is BreakerState.OPEN:
            if now - item.opened_at < self._config.open_seconds:
                return Availability.CIRCUIT_OPEN
            self._set(deployment, item, BreakerState.HALF_OPEN)
            item.probe_in_flight = False
        if item.state is BreakerState.HALF_OPEN:
            # A probe that never reported back (a defect, a lost task) is given up after a
            # cool-down, so the deployment cannot stay excluded forever.
            stale = now - item.probe_claimed_at >= self._config.open_seconds
            if item.probe_in_flight and not stale:
                return Availability.CIRCUIT_OPEN
            item.probe_in_flight = True
            item.probe_claimed_at = now
        return Availability.AVAILABLE

    def record_success(self, deployment: str) -> None:
        item = self._item(deployment)
        item.probe_in_flight = False
        if item.state is not BreakerState.CLOSED:
            item.calls.clear()
            self._set(deployment, item, BreakerState.CLOSED)
        self._add(item, failed=False)

    def record_failure(self, deployment: str) -> None:
        """A 5xx, timeout or connection failure (not 429, not a client-side 4xx)."""
        item = self._item(deployment)
        now = self._clock()
        item.probe_in_flight = False
        if item.state is BreakerState.HALF_OPEN:
            item.opened_at = now
            self._set(deployment, item, BreakerState.OPEN)
            return
        self._add(item, failed=True)
        failures = sum(1 for _, failed in item.calls if failed)
        if (
            item.state is BreakerState.CLOSED
            and len(item.calls) >= self._config.min_calls
            and failures / len(item.calls) >= self._config.failure_ratio
        ):
            item.opened_at = now
            self._set(deployment, item, BreakerState.OPEN)

    def record_quota_exhausted(self, deployment: str, retry_after: float | None) -> None:
        item = self._item(deployment)
        item.probe_in_flight = False
        seconds = min(
            retry_after if retry_after is not None else 1.0, self._config.max_quota_seconds
        )
        item.quota_until = max(item.quota_until, self._clock() + max(seconds, 0.0))

    def release_probe(self, deployment: str) -> None:
        """An attempt that ended without a verdict (cancelled, budget refused) frees the probe."""
        self._item(deployment).probe_in_flight = False

    def _add(self, item: _Deployment, *, failed: bool) -> None:
        now = self._clock()
        item.calls.append((now, failed))
        horizon = now - self._config.window_seconds
        while item.calls and item.calls[0][0] < horizon:
            item.calls.popleft()


@dataclass(frozen=True)
class RetryConfig:
    attempts_per_deployment: int = 2  # first try + one retry on the same deployment
    max_attempts: int = 4  # across the whole fallback chain
    base_delay_seconds: float = 0.05
    max_delay_seconds: float = 1.0
    max_retry_after_seconds: float = 1.0  # longer 429 waits move on to the next candidate
    budget_ratio: float = 0.2  # retries may add at most 20 % to the request rate ...
    budget_min_per_second: float = 5.0  # ... plus this floor


class RetryBudget:
    """Global token bucket that caps retries relative to traffic, so a provider outage does not
    multiply load (retry storms). Every first attempt deposits ``budget_ratio`` tokens; every
    retry spends one. A floor refills over time so low-traffic replicas can still retry."""

    def __init__(self, config: RetryConfig, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._capacity = max(10.0, config.budget_min_per_second * 10)
        self._tokens = self._capacity
        self._last = clock()

    def deposit(self) -> None:
        self._refill()
        self._tokens = min(self._capacity, self._tokens + self._config.budget_ratio)

    def try_spend(self) -> bool:
        self._refill()
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        return False

    def _refill(self) -> None:
        now = self._clock()
        elapsed = max(now - self._last, 0.0)
        self._last = now
        self._tokens = min(
            self._capacity, self._tokens + elapsed * self._config.budget_min_per_second
        )


def backoff_delay(
    retry: int, config: RetryConfig, *, rng: Callable[[], float] = random.random
) -> float:
    """Exponential backoff with full jitter: uniform in [0, min(cap, base * 2**retry)]."""
    ceiling = min(config.max_delay_seconds, config.base_delay_seconds * (2 ** max(retry, 0)))
    return float(ceiling * rng())
