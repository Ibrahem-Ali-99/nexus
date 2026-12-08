"""Experiment reports: per-arm metrics, paired comparisons and regression verdicts (M7, EV-4).

Every interval is computed from the run's own outcomes; nothing is a target. Quality and cost
deltas use a paired bootstrap over items, stratified by family (the same items are scored in
every arm, so pairing removes item difficulty from the comparison). Error rates use exact
Clopper-Pearson intervals. Latency percentiles are reported without intervals (descriptive).

Verdicts per gate: ``pass``, ``regression`` or ``inconclusive``:

* quality: ``regression`` when the upper CI bound of (arm - baseline) is below
  ``-max_quality_drop`` (confidently worse beyond tolerance); ``inconclusive`` when the
  interval straddles that bound; else ``pass``.
* cost: ``regression`` when the lower CI bound of the cost ratio exceeds
  ``1 + max_cost_increase``; ``inconclusive`` when the interval straddles it.
* error rate: ``regression`` when the Clopper-Pearson lower bound exceeds ``max_error_rate``;
  ``inconclusive`` when the interval contains it.
* p95 latency: point comparison (descriptive): ``regression`` above the limit.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np

from nexus.evaluation.experiment import ExperimentConfig, Outcome
from nexus.evaluation.stats import (
    bootstrap_p_value,
    clopper_pearson,
    percentile_interval,
    stratified_cluster_resample,
)
from nexus.policy.activation_gate import GATE_SCHEMA
from nexus.routing.routes import definition_fingerprint, route_fingerprint

PASS, REGRESSION, INCONCLUSIVE = "pass", "regression", "inconclusive"


def _matrix(
    outcomes: Sequence[Outcome], arms: Sequence[str]
) -> tuple[list[str], list[str], dict[str, dict[str, Outcome]]]:
    by_arm: dict[str, dict[str, Outcome]] = {a: {} for a in arms}
    for o in outcomes:
        by_arm[o.arm][o.item] = o
    items = sorted(by_arm[arms[0]])
    families = [by_arm[arms[0]][i].family for i in items]
    return items, families, by_arm


def _gate_interval(low: float, high: float, bad_below: float) -> str:
    if high < bad_below:
        return REGRESSION
    if low < bad_below:
        return INCONCLUSIVE
    return PASS


def summarise(  # noqa: PLR0912, PLR0915 (one report, kept linear)
    config: ExperimentConfig, outcomes: Sequence[Outcome]
) -> dict[str, Any]:
    arms = [a.name for a in config.arms]
    items, families, by_arm = _matrix(outcomes, arms)
    n = len(items)
    rng = np.random.default_rng(config.seed)
    draws = np.stack(
        [stratified_cluster_resample(families, rng) for _ in range(config.resamples)]
    )  # (B, n) positions; one shared draw set keeps every comparison paired

    # A failed attempt scores 0: errors cost quality, they are not dropped from the mean.
    quality = {a: np.array([by_arm[a][i].score or 0.0 for i in items]) for a in arms}
    cost = {a: np.array([by_arm[a][i].cost_usd for i in items]) for a in arms}
    errors = {a: np.array([by_arm[a][i].error is not None for i in items]) for a in arms}

    summary: dict[str, Any] = {}
    for a in arms:
        rows = [by_arm[a][i] for i in items]
        latencies = np.array([o.latency_ms for o in rows if o.latency_ms is not None])
        q_boot = quality[a][draws].mean(axis=1)
        passed = sum(o.passed for o in rows)
        failures = int(errors[a].sum())
        chosen: dict[str, int] = {}
        for o in rows:
            chosen[o.model or "(none)"] = chosen.get(o.model or "(none)", 0) + 1
        by_family: dict[str, dict[str, float]] = {}
        for fam in sorted(set(families)):
            mask = np.array([f == fam for f in families])
            by_family[fam] = {
                "items": int(mask.sum()),
                "quality": float(quality[a][mask].mean()),
                "cost_usd": float(cost[a][mask].sum()),
            }
        summary[a] = {
            "kind": next(x.kind for x in config.arms if x.name == a),
            "items": n,
            "quality_mean": float(quality[a].mean()),
            "quality_ci": percentile_interval(q_boot, config.level),
            "pass_rate": passed / n,
            "pass_rate_ci": clopper_pearson(passed, n, config.level),
            "cost_total_usd": float(cost[a].sum()),
            "cost_per_item_usd": float(cost[a].mean()),
            "error_rate": failures / n,
            "error_rate_ci": clopper_pearson(failures, n, config.level),
            "latency_ms": (
                {
                    "p50": float(np.percentile(latencies, 50)),
                    "p95": float(np.percentile(latencies, 95)),
                    "p99": float(np.percentile(latencies, 99)),
                    "measured": int(latencies.size),
                }
                if latencies.size
                else None
            ),
            "models_chosen": dict(sorted(chosen.items())),
            "by_family": by_family,
        }

    base = config.baseline
    gates = config.thresholds
    # Bonferroni across the candidate arms: every comparison interval (and so every gate) uses
    # a level such that the family-wise false-alarm rate over arms stays at 1 - level.
    m = max(1, len(arms) - 1)
    level = 1.0 - (1.0 - config.level) / m
    latency = {
        a: np.array(
            [np.nan if by_arm[a][i].latency_ms is None else by_arm[a][i].latency_ms for i in items]
        )
        for a in arms
    }
    comparisons: dict[str, Any] = {}
    for a in arms:
        if a == base:
            continue
        diff = quality[a] - quality[base]
        d_boot = diff[draws].mean(axis=1)
        d_low, d_high = percentile_interval(d_boot, level)
        base_total = float(cost[base].sum())
        cand_total = float(cost[a].sum())
        point_ratio = cand_total / base_total if base_total > 0 else None
        ratio_ci: tuple[float, float] | None = None
        base_cost = cost[base][draws].sum(axis=1)
        if base_total > 0 and np.all(base_cost > 0):
            ratio_ci = percentile_interval(cost[a][draws].sum(axis=1) / base_cost, level)
        verdicts: dict[str, str] = {}
        if gates.max_quality_drop is not None:
            verdicts["quality"] = _gate_interval(d_low, d_high, -gates.max_quality_drop)
        if gates.max_cost_increase is not None:
            if base_total == 0:  # a free baseline: any spend is an increase
                verdicts["cost"] = REGRESSION if cand_total > 0 else PASS
            elif ratio_ci is None:  # some resamples have a free baseline: no usable interval
                verdicts["cost"] = INCONCLUSIVE
            else:
                limit = 1.0 + gates.max_cost_increase
                verdicts["cost"] = _gate_interval(-ratio_ci[1], -ratio_ci[0], -limit)
        if gates.max_error_rate is not None:
            low, high = clopper_pearson(int(errors[a].sum()), n, level)
            verdicts["error_rate"] = _gate_interval(-high, -low, -gates.max_error_rate)
        p95_ci: tuple[float, float] | None = None
        if np.isfinite(latency[a]).any():
            boot = np.nanpercentile(latency[a][draws], 95, axis=1)
            if np.all(np.isfinite(boot)):
                p95_ci = percentile_interval(boot, level)
        if gates.max_p95_latency_ms is not None:
            verdicts["p95_latency"] = (
                INCONCLUSIVE
                if p95_ci is None
                else _gate_interval(-p95_ci[1], -p95_ci[0], -gates.max_p95_latency_ms)
            )
        overall = (
            REGRESSION
            if REGRESSION in verdicts.values()
            else INCONCLUSIVE
            if INCONCLUSIVE in verdicts.values()
            else PASS
        )
        comparisons[a] = {
            "against": base,
            "quality_delta": float(diff.mean()),
            "quality_delta_ci": (d_low, d_high),
            "quality_delta_p_value": bootstrap_p_value(d_boot),
            "items_better": int((diff > 0).sum()),
            "items_worse": int((diff < 0).sum()),
            "cost_ratio": point_ratio,
            "cost_ratio_ci": ratio_ci,
            "p95_latency_ci": p95_ci,
            "verdicts": verdicts,
            "verdict": overall,
        }
    regression = any(c["verdict"] == REGRESSION for c in comparisons.values())
    return {
        "experiment": config.name,
        "dataset": config.dataset,
        "evaluator": {"name": config.evaluator, "params": dict(config.evaluator_params)},
        "baseline": base,
        "items": n,
        "seed": config.seed,
        "resamples": config.resamples,
        "level": config.level,
        "comparison_level": level,
        "multiplicity": f"Bonferroni over {m} comparison(s); gates use the adjusted level",
        "thresholds": {k: getattr(gates, k) for k in gates.__dataclass_fields__},
        "arms": summary,
        "comparisons": comparisons,
        # Binds the run to exact route versions and configuration (route activation gate).
        "gate_schema": GATE_SCHEMA,
        "route_fingerprints": {
            a.name: route_fingerprint(a.policy) for a in config.arms if a.policy is not None
        },
        "config_fingerprint": definition_fingerprint(config.raw),
        "regression": regression,
        "label": "MEASURED offline on the named dataset; not a production routing result",
        "route_arms": (
            "route arms run the production decide_route on recorded token counts; precomputed "
            "datasets carry no deployment attributes, so the hard-constraint filter (tiers, "
            "regions, allow-lists, context windows) is not applied offline"
        ),
    }


def _fmt(value: float | None, digits: int = 4) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def markdown(report: dict[str, Any], provenance: dict[str, Any]) -> str:
    lines = [
        f"# Experiment `{report['experiment']}`",
        "",
        f"{report['label']}. Run `{provenance['run_id']}`, "
        f"git `{provenance['git_sha'][:12]}`, dataset `{report['dataset']}` "
        f"(fingerprint `{provenance['dataset_fingerprint'][:12]}`), seed {report['seed']}, "
        f"{report['resamples']} paired bootstrap resamples, {report['level']:.0%} intervals.",
        "",
        "| arm | kind | quality (CI) | pass rate | cost USD | error rate | p95 ms |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, arm in report["arms"].items():
        lo, hi = arm["quality_ci"]
        lat = arm["latency_ms"]
        lines.append(
            f"| {name} | {arm['kind']} | {_fmt(arm['quality_mean'])} ({_fmt(lo)}-{_fmt(hi)}) "
            f"| {_fmt(arm['pass_rate'], 3)} | {_fmt(arm['cost_total_usd'], 4)} "
            f"| {_fmt(arm['error_rate'], 3)} | {_fmt(lat['p95'], 1) if lat else 'n/a'} |"
        )
    if report["comparisons"]:
        lines += [
            "",
            f"Paired against baseline `{report['baseline']}`:",
            "",
            "| arm | quality delta (CI) | p | cost ratio (CI) | verdict |",
            "|---|---|---|---|---|",
        ]
        for name, c in report["comparisons"].items():
            dlo, dhi = c["quality_delta_ci"]
            rlo, rhi = c["cost_ratio_ci"] or (None, None)
            gates = ", ".join(f"{k}: {v}" for k, v in c["verdicts"].items()) or "no gates"
            lines.append(
                f"| {name} | {_fmt(c['quality_delta'])} ({_fmt(dlo)} to {_fmt(dhi)}) "
                f"| {_fmt(c['quality_delta_p_value'], 3)} | {_fmt(c['cost_ratio'], 3)} "
                f"({_fmt(rlo, 3)}-{_fmt(rhi, 3)}) | **{c['verdict']}** ({gates}) |"
            )
    lines += ["", f"Regression detected: **{'yes' if report['regression'] else 'no'}**.", ""]
    return "\n".join(lines)
