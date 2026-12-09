"""Grafana dashboards as code (OB-2): generates deploy/compose/grafana/provisioning/dashboards/.

Every panel queries a metric defined in ``nexus.telemetry.metrics``; ``tests/test_dashboards``
fails when a dashboard references a metric that does not exist or the committed JSON is not
what this script produces. Run: ``uv run python scripts/build_dashboards.py``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "deploy/compose/grafana/provisioning/dashboards"
DS = {"type": "prometheus", "uid": "prometheus"}


def panel(
    title: str,
    exprs: list[tuple[str, str]],
    *,
    unit: str = "short",
    kind: str = "timeseries",
    description: str = "",
) -> dict[str, Any]:
    return {
        "type": kind,
        "title": title,
        "description": description,
        "datasource": DS,
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}},
        "targets": [
            {"refId": chr(65 + i), "datasource": DS, "expr": expr, "legendFormat": legend}
            for i, (expr, legend) in enumerate(exprs)
        ],
    }


def q(name: str, by: str, window: str = "5m") -> str:
    return f"sum by ({by}) (rate({name}[{window}]))"


def p(quantile: float, name: str, by: str = "le") -> str:
    return f"histogram_quantile({quantile}, sum by ({by}) (rate({name}_bucket[5m])))"


def dashboard(uid: str, title: str, panels: list[dict[str, Any]]) -> dict[str, Any]:
    laid = []
    for i, item in enumerate(panels):
        width = 24 if item["type"] == "text" else 12
        laid.append(
            item
            | {"id": i + 1, "gridPos": {"h": 8, "w": width, "x": (i % 2) * 12, "y": (i // 2) * 8}}
        )
    return {
        "uid": uid,
        "title": title,
        "tags": ["nexus"],
        "timezone": "utc",
        "schemaVersion": 41,
        "version": 1,
        "editable": False,
        "time": {"from": "now-6h", "to": "now"},
        "refresh": "30s",
        "panels": laid,
    }


def build() -> dict[str, dict[str, Any]]:
    gateway = dashboard(
        "nexus-gateway",
        "NEXUS / Gateway",
        [
            panel(
                "Requests by status",
                [(q("nexus_requests_total", "status"), "{{status}}")],
                unit="reqps",
            ),
            panel(
                "Request latency (p50 / p95)",
                [
                    (
                        p(0.5, "nexus_request_duration_seconds", "le, stream"),
                        "p50 stream={{stream}}",
                    ),
                    (
                        p(0.95, "nexus_request_duration_seconds", "le, stream"),
                        "p95 stream={{stream}}",
                    ),
                ],
                unit="s",
            ),
            panel(
                "Gateway overhead (p95)",
                [(p(0.95, "nexus_gateway_overhead_seconds", "le, stream"), "stream={{stream}}")],
                unit="s",
                description="Latency added by the gateway: total minus upstream and client time.",
            ),
            panel(
                "Time to first token (p95)",
                [(p(0.95, "nexus_time_to_first_token_seconds", "le, model"), "{{model}}")],
                unit="s",
            ),
            panel("Tokens per second", [(q("nexus_tokens_total", "direction"), "{{direction}}")]),
            panel(
                "Billed cost per hour (USD)",
                [("sum by (model) (rate(nexus_cost_usd_total[5m])) * 3600", "{{model}}")],
                unit="currencyUSD",
            ),
            panel("In-flight requests", [("sum(nexus_in_flight_requests)", "in flight")]),
            panel(
                "Requests by model",
                [(q("nexus_requests_total", "model"), "{{model}}")],
                unit="reqps",
            ),
        ],
    )
    reliability = dashboard(
        "nexus-reliability",
        "NEXUS / Reliability and budgets",
        [
            panel(
                "Upstream attempt failures",
                [(q("nexus_upstream_attempt_failures_total", "model, kind"), "{{model}} {{kind}}")],
            ),
            panel("Retries", [(q("nexus_upstream_retries_total", "model"), "{{model}}")]),
            panel(
                "Requests recovered",
                [(q("nexus_requests_recovered_total", "via"), "via {{via}}")],
                description="Requests that succeeded after a retry or a fallback.",
            ),
            panel(
                "Circuit breaker transitions",
                [
                    (
                        q("nexus_breaker_transitions_total", "model, state", "15m"),
                        "{{model}} -> {{state}}",
                    )
                ],
            ),
            panel(
                "Rate limited",
                [(q("nexus_rate_limited_total", "scope, kind"), "{{scope}} {{kind}}")],
            ),
            panel(
                "Shared limiter degraded",
                [("max(nexus_rate_limiter_degraded)", "degraded")],
                description="1 while Valkey is unreachable and limits fall back per replica.",
            ),
            panel("Budget events", [(q("nexus_budget_events_total", "outcome"), "{{outcome}}")]),
            panel(
                "Budget leases swept",
                [("sum(rate(nexus_budget_leases_swept_total[15m]))", "swept")],
            ),
        ],
    )
    control = dashboard(
        "nexus-routing",
        "NEXUS / Routing, shadow, cache and ledger",
        [
            panel(
                "Routing decisions",
                [
                    (
                        q("nexus_routing_decisions_total", "strategy, reason"),
                        "{{strategy}} {{reason}}",
                    )
                ],
            ),
            panel(
                "Shadow decisions", [(q("nexus_shadow_decisions_total", "outcome"), "{{outcome}}")]
            ),
            panel("Cache lookups", [(q("nexus_cache_lookups_total", "outcome"), "{{outcome}}")]),
            panel(
                "Cache hit ratio",
                [
                    (
                        'sum(rate(nexus_cache_lookups_total{outcome="hit"}[15m])) / '
                        "clamp_min(sum(rate(nexus_cache_lookups_total"
                        '{outcome=~"hit|miss|stale"}[15m])), 1e-9)',
                        "hit ratio",
                    )
                ],
                unit="percentunit",
            ),
            panel("Ledger queue depth", [("sum(nexus_ledger_queue_depth)", "queued")]),
            panel(
                "Ledger spill, dead letter and loss",
                [
                    ("sum(rate(nexus_ledger_spilled_records_total[5m]))", "spilled"),
                    ("sum(rate(nexus_ledger_dead_lettered_records_total[5m]))", "dead-lettered"),
                    ("sum(rate(nexus_ledger_lost_records_total[5m]))", "lost"),
                ],
            ),
            panel(
                "Invalidation subscription live",
                [("min(nexus_invalidation_connected)", "connected")],
                description="0 means caches are bypassed until the subscription is back.",
            ),
        ],
    )
    return {"gateway.json": gateway, "reliability.json": reliability, "routing.json": control}


PROVIDER = """apiVersion: 1
providers:
  - name: nexus
    folder: NEXUS
    type: file
    disableDeletion: true
    allowUiUpdates: false
    options:
      path: /etc/grafana/provisioning/dashboards
"""


def render() -> dict[str, str]:
    files = {
        name: json.dumps(body, indent=2, sort_keys=True) + "\n" for name, body in build().items()
    }
    files["dashboards.yml"] = PROVIDER
    return files


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, text in render().items():
        (OUT / name).write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {len(render())} files to {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
