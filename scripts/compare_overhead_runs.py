"""Compare two overhead runs cell by cell (pre-registered in benchmarks/protocols/m1h_streaming.md).

Usage: ``uv run python scripts/compare_overhead_runs.py <baseline-run-dir> <candidate-run-dir>``

For each latency cell present in both runs, overhead = gateway - direct *within* a run, and
Δ = overhead(candidate) - overhead(baseline) at p50 and p99 (TTFB p50 for streaming cells). The
95 % CI is a percentile bootstrap (B = 2000, seed 20261208) that resamples, independently and
with replacement, the gateway and direct samples of each run. Failed requests are excluded from
latency percentiles and counted separately, as in the original analysis. Writes
``comparison.json`` into the candidate directory and prints a table.
"""

from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

SEED = 20261208
BOOTSTRAP = 2000
PRIMARY = (1, "large", True)
IMPROVEMENT_THRESHOLD = 0.25  # relative reduction of the primary cell
REGRESSION_MS = {1: 0.25, 16: 2.0}

Cell = tuple[int, str, bool]


def load(run: Path) -> dict[Cell, dict[str, dict[str, np.ndarray]]]:
    cells: dict[Cell, dict[str, dict[str, list[float]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    with (run / "raw.csv").open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            cell = (int(row["concurrency"]), row["profile"], row["stream"] == "True")
            arm = cells[cell][row["arm"]]
            arm["ok"].append(1.0 if row["ok"] == "True" else 0.0)
            if row["ok"] == "True":
                arm["latency"].append(float(row["latency_ms"]))
                arm["ttfb"].append(float(row["ttfb_ms"]))
    return {
        cell: {arm: {k: np.asarray(v) for k, v in values.items()} for arm, values in arms.items()}
        for cell, arms in cells.items()
    }


def _overheads(
    rng: np.random.Generator, run: dict[str, dict[str, np.ndarray]], key: str, q: float
) -> np.ndarray:
    gateway, direct = run["gateway"][key], run["direct"][key]
    g = rng.choice(gateway, size=(BOOTSTRAP, gateway.size), replace=True)
    d = rng.choice(direct, size=(BOOTSTRAP, direct.size), replace=True)
    result: np.ndarray = np.percentile(g, q, axis=1) - np.percentile(d, q, axis=1)
    return result


def compare(
    base: dict[str, dict[str, np.ndarray]],
    cand: dict[str, dict[str, np.ndarray]],
    key: str,
    q: float,
) -> dict[str, float]:
    rng = np.random.default_rng(SEED)
    point_base = float(
        np.percentile(base["gateway"][key], q) - np.percentile(base["direct"][key], q)
    )
    point_cand = float(
        np.percentile(cand["gateway"][key], q) - np.percentile(cand["direct"][key], q)
    )
    delta = _overheads(rng, cand, key, q) - _overheads(rng, base, key, q)
    low, high = np.percentile(delta, [2.5, 97.5])
    return {
        "baseline_overhead_ms": point_base,
        "candidate_overhead_ms": point_cand,
        "delta_ms": point_cand - point_base,
        "ci95_low_ms": float(low),
        "ci95_high_ms": float(high),
        "relative_change": (point_cand - point_base) / point_base if point_base else float("nan"),
    }


def main() -> int:
    base_dir, cand_dir = Path(sys.argv[1]), Path(sys.argv[2])
    base, cand = load(base_dir), load(cand_dir)
    rows: list[dict[str, Any]] = []
    for cell in sorted(set(base) & set(cand), key=lambda c: (c[0], c[2], c[1])):
        concurrency, profile, stream = cell
        entry: dict[str, Any] = {
            "concurrency": concurrency,
            "profile": profile,
            "stream": stream,
            "p50": compare(base[cell], cand[cell], "latency", 50),
            "p99": compare(base[cell], cand[cell], "latency", 99),
            "failures": {
                "baseline": {a: int((1 - v["ok"]).sum()) for a, v in base[cell].items()},
                "candidate": {a: int((1 - v["ok"]).sum()) for a, v in cand[cell].items()},
            },
            "direct_p50_drift_ms": float(
                np.percentile(cand[cell]["direct"]["latency"], 50)
                - np.percentile(base[cell]["direct"]["latency"], 50)
            ),
        }
        if stream:
            entry["ttfb_p50"] = compare(base[cell], cand[cell], "ttfb", 50)
        p50 = entry["p50"]
        entry["regression"] = bool(
            p50["ci95_low_ms"] > 0 and p50["delta_ms"] > REGRESSION_MS[concurrency]
        )
        rows.append(entry)
    primary = next(r for r in rows if (r["concurrency"], r["profile"], r["stream"]) == PRIMARY)[
        "p50"
    ]
    verdict = {
        "primary_cell": "c=1 large stream, overhead p50",
        "improvement_claimed": bool(
            primary["delta_ms"] < 0
            and primary["ci95_high_ms"] < 0
            and -primary["relative_change"] >= IMPROVEMENT_THRESHOLD
        ),
        "regressions": [
            f"c={r['concurrency']} {r['profile']} {'stream' if r['stream'] else 'non-stream'}"
            for r in rows
            if r["regression"]
        ],
    }
    result = {
        "protocol": "benchmarks/protocols/m1h_streaming.md",
        "baseline_run": base_dir.name,
        "candidate_run": cand_dir.name,
        "bootstrap": BOOTSTRAP,
        "seed": SEED,
        "cells": rows,
        "verdict": verdict,
    }
    (cand_dir / "comparison.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    for r in rows:
        p = r["p50"]
        print(
            f"c={r['concurrency']:<3}{r['profile']:<7}{'S' if r['stream'] else 'N'}  "
            f"p50 {p['baseline_overhead_ms']:8.2f} -> {p['candidate_overhead_ms']:8.2f} ms  "
            f"delta {p['delta_ms']:+8.2f} [{p['ci95_low_ms']:+.2f}, {p['ci95_high_ms']:+.2f}]"
        )
    print(json.dumps(verdict, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
