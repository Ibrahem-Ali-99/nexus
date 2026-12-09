"""Prometheus metrics (OB-2). Labels are bounded: model alias, status class and stream flag;
never tenant ids, keys or content."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

# Sub-millisecond resolution where the NF-1 target lives (5 ms / 20 ms).
_OVERHEAD_BUCKETS = (
    0.0005, 0.001, 0.002, 0.003, 0.005, 0.0075, 0.01, 0.015, 0.02, 0.03, 0.05, 0.1, 0.25, 0.5, 1.0
)  # fmt: skip
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)


class GatewayMetrics:
    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        r = self.registry
        self.requests = Counter(
            "nexus_requests", "Chat requests by outcome", ["model", "status", "stream"], registry=r
        )
        self.overhead = Histogram(
            "nexus_gateway_overhead_seconds",
            "Time spent in the gateway outside upstream calls",
            ["stream"],
            buckets=_OVERHEAD_BUCKETS,
            registry=r,
        )
        self.latency = Histogram(
            "nexus_request_duration_seconds",
            "End-to-end request duration",
            ["stream"],
            buckets=_LATENCY_BUCKETS,
            registry=r,
        )
        self.ttft = Histogram(
            "nexus_time_to_first_token_seconds",
            "Time from request arrival to the first content chunk",
            ["model"],
            buckets=_LATENCY_BUCKETS,
            registry=r,
        )
        self.tokens = Counter(
            "nexus_tokens", "Tokens by direction", ["model", "direction"], registry=r
        )
        self.cost = Counter("nexus_cost_usd", "Billed cost in USD", ["model"], registry=r)
        self.in_flight = Gauge("nexus_in_flight_requests", "Requests in progress", registry=r)
        self.ledger_spilled = Counter(
            "nexus_ledger_spilled_records", "Usage records spilled to local disk", registry=r
        )
        self.ledger_dead_lettered = Counter(
            "nexus_ledger_dead_lettered_records",
            "Usage records the database rejected, kept in the dead-letter directory",
            registry=r,
        )
        self.ledger_lost = Counter(
            "nexus_ledger_lost_records",
            "Usage records that could be neither written nor spilled to disk",
            registry=r,
        )
        self.ledger_queue = Gauge(
            "nexus_ledger_queue_depth", "Usage records waiting to be written", registry=r
        )
        self.routing = Counter(
            "nexus_routing_decisions", "Routing decisions", ["strategy", "reason"], registry=r
        )
        # M7 shadow evaluation: agree | disagree | no_eligible | error (never served).
        self.shadow = Counter(
            "nexus_shadow_decisions", "Shadow policy decisions", ["outcome"], registry=r
        )
        # CA-1 exact cache: hit | miss | store | stale (constraints no longer allow the
        # producing model) | rejected (failed to decrypt) | error (backend down) | too_large.
        self.cache = Counter(
            "nexus_cache_lookups", "Exact response cache outcomes", ["outcome"], registry=r
        )
        # M4 reliability and budget events (labels are aliases, outcomes and scopes only).
        self.attempts = Counter(
            "nexus_upstream_attempt_failures",
            "Failed upstream attempts by deployment and failure kind",
            ["model", "kind"],
            registry=r,
        )
        self.retries = Counter(
            "nexus_upstream_retries", "Retries on the same deployment", ["model"], registry=r
        )
        self.recovered = Counter(
            "nexus_requests_recovered",
            "Requests that succeeded after a retry or a fallback",
            ["via"],
            registry=r,
        )
        self.breaker = Counter(
            "nexus_breaker_transitions",
            "Circuit-breaker state transitions",
            ["model", "state"],
            registry=r,
        )
        self.limited = Counter(
            "nexus_rate_limited",
            "Requests refused by a tenant or key limit",
            ["scope", "kind"],
            registry=r,
        )
        self.limiter_degraded = Gauge(
            "nexus_rate_limiter_degraded",
            "1 while rate limits run locally (Redis down)",
            registry=r,
        )
        self.invalidation_connected = Gauge(
            "nexus_invalidation_connected",
            "1 while the cache-invalidation subscription is live (0: caches bypassed)",
            registry=r,
        )
        self.budget = Counter(
            "nexus_budget_events",
            "Budget reservations and settlements by outcome",
            ["outcome"],
            registry=r,
        )
        self.budget_swept = Counter(
            "nexus_budget_leases_swept", "Expired reservations settled by the sweeper", registry=r
        )
