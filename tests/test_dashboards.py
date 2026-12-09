"""Grafana dashboards as code (OB-2): committed JSON matches the generator, and every query
uses a metric the gateway actually exports (no dashboard for data that does not exist)."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from prometheus_client import CollectorRegistry

from nexus.telemetry.metrics import GatewayMetrics

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "build_dashboards", ROOT / "scripts/build_dashboards.py"
)
assert spec is not None
assert spec.loader is not None
build_dashboards = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_dashboards)


def test_committed_dashboards_match_the_generator() -> None:
    for name, text in build_dashboards.render().items():
        path = build_dashboards.OUT / name
        assert path.read_text(encoding="utf-8") == text, f"{name}: run scripts/build_dashboards.py"


def test_every_queried_metric_is_exported() -> None:
    registry = CollectorRegistry()
    GatewayMetrics(registry)
    families = {family.name for family in registry.collect()}  # counters without "_total"
    for body in build_dashboards.build().values():
        for item in body["panels"]:
            for target in item["targets"]:
                for name in re.findall(r"bnexus_[a-z_]+", target["expr"]):
                    assert re.sub(r"_(total|bucket)$", "", name) in families, name
