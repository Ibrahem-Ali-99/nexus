"""M2b: second G1 suite and routing-validation completion.

Implements benchmarks/protocols/m2b_g1_completion.md. ``run_suite`` is a pure function of the
prepared data and the frozen configuration; ``main`` adds loading, verification, caching and
artefact writing for both suites. Only train/dev/calib/test are indexed; sealed is never read.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from nexus.embedding.onnx import MINILM_L6_V2
from nexus.evaluation.autobench import AUTOBENCH_NAME, load_autobench
from nexus.evaluation.baselines import PolicyFamily, rule_family
from nexus.evaluation.cost_study import (
    ESTIMATORS,
    CostEstimators,
    choose_estimator,
    cost_diagnosis,
    estimator_metrics,
    small_cost_dominance,
)
from nexus.evaluation.data import (
    LLMROUTERBENCH_DATASET_SPLITS,
    LLMROUTERBENCH_MODELS,
    RoutingDataset,
    load_llmrouterbench,
)
from nexus.evaluation.hle import diagnose_source
from nexus.evaluation.m2 import (
    REPO_ROOT,
    LabFit,
    LabInputs,
    LabResult,
    M2Config,
    _json_safe,
    _verdict,
    _write_json,
    _write_rows,
    build_inputs,
    cluster_strata_for,
    environment,
    fit_lab,
    load_embeddings,
    run_lab,
    verify_against_manifest,
)
from nexus.evaluation.splits import Split
from nexus.evaluation.stats import (
    bootstrap_p_value,
    percentile_interval,
    stratified_cluster_resample,
)
from nexus.routing.calibration import ClusterTotals, cluster_totals, learn_then_test_all
from nexus.routing.knn import KnnConfig, Neighbours

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]
BoolArray = NDArray[np.bool_]

PROTOCOL = "benchmarks/protocols/m2b_g1_completion.md"
FLOOR_ALPHA = 0.90
MIN_FAMILY_CALIB_ITEMS = 20
SMALL_GROUP = "small"
RULE_TARGETS: FloatArray = np.round(np.arange(100, 49, -1) / 100, 2)  # 1.00, 0.99, ..., 0.50
CROSS_SUITE_SIMILARITY = 0.90
EXTENDED_K = (10, 25, 50, 100, 200, 400)
EXTENDED_T = (0.02, 0.05, 0.1, 0.2)
EXTENDED_BETA = (0.5, 1.0, 5.0, 20.0)
NEAR_BEST_BRIER = 0.01
SUITE1_COMMITTED_RUN = "benchmarks/results/m2-impute_median-20261207T165811Z-ce57f907"


# ------------------------------------------------------------------------------------------
# Certification under a constraint (pooled, or pooled + per-family floors)
# ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Constraint:
    name: str
    alpha: float
    floor_alpha: float | None  # None: pooled constraint only (the original G1 constraint)


@dataclass(frozen=True)
class Certifiable:
    family: PolicyFamily
    calib_statistics: tuple[ClusterTotals, ...]  # pooled first, then one per floor group
    test_score: ClusterTotals
    test_cost: ClusterTotals


@dataclass(frozen=True)
class Evaluation:
    selected: int | None
    policy: int
    test_cost: float
    test_score: float


def floor_groups(calib_sources: tuple[str, ...]) -> dict[str, list[str]]:
    """Families with < 20 calib items are merged into one ``small`` group (protocol §4)."""
    counts = Counter(calib_sources)
    groups: dict[str, list[str]] = {}
    for source in sorted(counts):
        name = source if counts[source] >= MIN_FAMILY_CALIB_ITEMS else SMALL_GROUP
        groups.setdefault(name, []).append(source)
    return groups


def make_certifiable(
    family: PolicyFamily,
    fit: LabFit,
    constraint: Constraint,
    groups: dict[str, list[str]],
) -> Certifiable:
    calib, test = fit.calib_pos, fit.test_pos
    clusters, reference = fit.pool_clusters, fit.reference_scores
    pooled, _ = cluster_totals(
        family.scores[:, calib] - constraint.alpha * reference[None, calib], clusters[calib]
    )
    statistics = [pooled]
    if constraint.floor_alpha is not None:
        sources = np.array([fit.pool_sources[i] for i in calib.tolist()])
        d_floor = family.scores[:, calib] - constraint.floor_alpha * reference[None, calib]
        for members in groups.values():
            mask = np.isin(sources, members)
            totals, _ = cluster_totals(d_floor, clusters[calib], mask)
            statistics.append(totals)
    test_score, _ = cluster_totals(family.scores[:, test], clusters[test])
    test_cost, _ = cluster_totals(family.costs[:, test], clusters[test])
    return Certifiable(family, tuple(statistics), test_score, test_cost)


def certify(
    item: Certifiable, calib_cols: IntArray, test_cols: IntArray, delta: float
) -> Evaluation:
    statistics = [t.take(calib_cols) for t in item.calib_statistics]
    selected = learn_then_test_all(statistics, delta).selected
    policy = 0 if selected is None else selected  # reference policy when nothing certifies
    return Evaluation(
        selected=selected,
        policy=policy,
        test_cost=float(item.test_cost.take(test_cols).means()[policy]),
        test_score=float(item.test_score.take(test_cols).means()[policy]),
    )


def compare_to_router(
    items: dict[str, Certifiable],
    *,
    calib_strata: list[str],
    test_strata: list[str],
    delta: float,
    resamples: int,
    seed: int,
) -> tuple[dict[str, Evaluation], dict[str, FloatArray], Counter[str]]:
    """Point evaluation and paired bootstrap of cost(name) - cost(router) for every family.

    Draw order (calib clusters, then test clusters, per resample) and seed equal M2's E2
    bootstrap, so the pooled hull-vs-router deltas reproduce the primary analysis exactly.
    """
    all_calib = np.arange(len(calib_strata), dtype=np.intp)
    all_test = np.arange(len(test_strata), dtype=np.intp)
    point = {n: certify(c, all_calib, all_test, delta) for n, c in items.items()}
    rng = np.random.default_rng(seed)
    others = [n for n in items if n != "router"]
    deltas = {n: np.empty(resamples) for n in others}
    uncertified = Counter[str]()
    for b in range(resamples):
        calib_cols = stratified_cluster_resample(calib_strata, rng)
        test_cols = stratified_cluster_resample(test_strata, rng)
        evaluations = {n: certify(c, calib_cols, test_cols, delta) for n, c in items.items()}
        uncertified.update(n for n, ev in evaluations.items() if ev.selected is None)
        for name in others:
            deltas[name][b] = evaluations[name].test_cost - evaluations["router"].test_cost
    return point, deltas, uncertified


def summarise_delta(point: float, deltas: FloatArray) -> dict[str, Any]:
    low, high = percentile_interval(deltas)
    return {
        "point_delta_usd": point,
        "ci95_delta_usd": (low, high),
        "bootstrap_p_two_sided": bootstrap_p_value(deltas),
        "verdict": _verdict(point, low, high),
    }


# ------------------------------------------------------------------------------------------
# Suite analysis
# ------------------------------------------------------------------------------------------


def _family_means(
    values: FloatArray, sources: tuple[str, ...], rows: IntArray
) -> dict[str, FloatArray]:
    labels = np.array([sources[i] for i in rows.tolist()])
    return {s: values[rows][labels == s].mean(axis=0) for s in sorted(set(labels.tolist()))}


def all_families(inputs: LabInputs, fit: LabFit) -> dict[str, PolicyFamily]:
    """Router, hull and best single from the M2 fit, plus the rule router and always-reference."""
    ds = inputs.dataset
    dev = inputs.assignment.indices(Split.DEV)
    pool_scores, pool_costs = ds.scores[fit.pool], ds.costs[fit.pool]
    rule, _ = rule_family(
        RULE_TARGETS,
        reference=fit.reference,
        item_families=fit.pool_sources,
        dev_family_scores=_family_means(ds.scores, ds.sources, dev),
        dev_family_costs=_family_means(ds.costs, ds.sources, dev),
        models=ds.models,
        scores=pool_scores,
        costs=pool_costs,
    )
    reference = PolicyFamily(
        "always_reference",
        ("reference",),
        pool_scores[:, fit.reference][None, :].copy(),
        pool_costs[:, fit.reference][None, :].copy(),
    )
    return fit.families | {"rule": rule, "always_reference": reference}


def describe_policy(
    family: PolicyFamily, evaluation: Evaluation, fit: LabFit, item: Certifiable, delta: float
) -> dict[str, Any]:
    """Certified policy with pooled and per-family QR/cost on calib and test (point only)."""
    bounds = learn_then_test_all(list(item.calib_statistics), delta).lower_bounds
    policy = evaluation.policy
    out: dict[str, Any] = {
        "certified": evaluation.selected is not None,
        "policy_index": policy,
        "policy": family.labels[policy],
        "family_size": len(family.labels),
        "calib_min_lower_bound": float(bounds[policy]),
        "test_mean_cost": evaluation.test_cost,
        "test_qr": evaluation.test_score / float(fit.reference_scores[fit.test_pos].mean()),
    }
    for split, positions in (("calib", fit.calib_pos), ("test", fit.test_pos)):
        sources = np.array([fit.pool_sources[i] for i in positions.tolist()])
        per_family = {}
        for source in sorted(set(sources.tolist())):
            mask = sources == source
            q_ref = float(fit.reference_scores[positions][mask].mean())
            q = float(family.scores[policy, positions][mask].mean())
            per_family[source] = {
                "n": int(mask.sum()),
                "qr": q / q_ref if q_ref > 0 else None,
                "mean_cost": float(family.costs[policy, positions][mask].mean()),
            }
        out[f"per_family_{split}"] = per_family
    return out


def _group_sizes(fit: LabFit, groups: dict[str, list[str]]) -> dict[str, dict[str, int]]:
    sources = np.array([fit.pool_sources[i] for i in fit.calib_pos.tolist()])
    clusters = fit.pool_clusters[fit.calib_pos]
    sizes = {}
    for name, members in groups.items():
        mask = np.isin(sources, members)
        sizes[name] = {"items": int(mask.sum()), "clusters": len(np.unique(clusters[mask]))}
    return sizes


def constraint_analysis(
    inputs: LabInputs, fit: LabFit, config: M2Config, constraint: Constraint
) -> tuple[dict[str, Any], dict[str, FloatArray]]:
    families = all_families(inputs, fit)
    calib_sources = tuple(fit.pool_sources[i] for i in fit.calib_pos.tolist())
    groups = floor_groups(calib_sources)
    items = {n: make_certifiable(f, fit, constraint, groups) for n, f in families.items()}
    _, calib_strata = cluster_strata_for(fit, fit.calib_pos)
    _, test_strata = cluster_strata_for(fit, fit.test_pos)
    point, deltas, uncertified = compare_to_router(
        items,
        calib_strata=calib_strata,
        test_strata=test_strata,
        delta=config.delta,
        resamples=config.bootstrap_resamples,
        seed=config.seed,
    )
    comparisons = {
        f"{name}_minus_router": summarise_delta(
            point[name].test_cost - point["router"].test_cost, d
        )
        for name, d in deltas.items()
    }
    result = {
        "constraint": asdict(constraint),
        "floor_groups": groups if constraint.floor_alpha is not None else None,
        "floor_group_calib_sizes": _group_sizes(fit, groups)
        if constraint.floor_alpha is not None
        else None,
        "floors_reduce_to_one_pooled_group": constraint.floor_alpha is not None
        and len(groups) == 1,
        "policies": {
            n: describe_policy(families[n], point[n], fit, items[n], config.delta) for n in families
        },
        "comparisons": comparisons,
        "bootstrap_uncertified_counts": dict(uncertified),
    }
    return result, deltas


def cost_study(inputs: LabInputs, fit: LabFit, config: M2Config) -> dict[str, Any]:
    ds, assignment, emb = inputs.dataset, inputs.assignment, inputs.embeddings
    train, dev = assignment.indices(Split.TRAIN), assignment.indices(Split.DEV)
    estimators = CostEstimators(
        fit.predictor, emb[train], ds.costs[train], fit.knn_config, assignment.clusters[train]
    )
    dev_neighbours = fit.predictor.neighbours(emb[dev], fit.knn_config.k)
    valid_dev = ~ds.cost_invalid[dev]
    predictions = {name: estimators.predict(name, dev_neighbours) for name in ESTIMATORS}
    metrics = {
        name: estimator_metrics(p, ds.costs[dev], valid_dev, fit.cost_scale, ds.models)
        for name, p in predictions.items()
    }
    choice = choose_estimator(metrics)
    out: dict[str, Any] = {
        "dev_metrics": metrics,
        "choice": choice,
        "c2_log_residual_variance": dict(
            zip(ds.models, estimators.log_residual_variance.tolist(), strict=True)
        ),
        "train_cost_structure": cost_diagnosis(
            ds.costs[train],
            ds.prompt_tokens[train],
            ds.completion_tokens[train],
            ~ds.cost_invalid[train],
            ds.models,
        ),
        "dev_c0_share_of_ape_from_cheapest_decile": small_cost_dominance(
            predictions["C0"], ds.costs[dev], valid_dev, ds.models
        ),
    }
    adopted = choice["adopted"]
    if adopted != "C0":

        def estimator(_: object, neighbours: Neighbours, __: KnnConfig) -> FloatArray:
            return estimators.predict(adopted, neighbours)

        adopted_fit = fit_lab(inputs, config, cost_estimator=estimator)
        pooled, _ = constraint_analysis(
            inputs, adopted_fit, config, Constraint("pooled", config.alpha, None)
        )
        out["e2_with_adopted_estimator"] = {
            "estimator": adopted,
            "hull_minus_router": pooled["comparisons"]["hull_minus_router"],
            "router": pooled["policies"]["router"],
        }
    return out


def sensitivity(inputs: LabInputs, fit: LabFit, config: M2Config) -> dict[str, Any]:
    """E3 on the extended grid: dev Brier for every configuration, E2 for near-best ones."""
    ds, assignment, emb = inputs.dataset, inputs.assignment, inputs.embeddings
    dev = assignment.indices(Split.DEV)
    neighbours = fit.predictor.neighbours(emb[dev], max(EXTENDED_K))
    table = []
    for k in EXTENDED_K:
        for temperature in EXTENDED_T:
            for prior in EXTENDED_BETA:
                knn = KnnConfig(k, temperature, prior)
                quality = fit.predictor.predict(neighbours, knn).quality
                table.append(
                    {
                        "k": k,
                        "k_effective": min(k, fit.predictor.size),
                        "temperature": temperature,
                        "prior_strength": prior,
                        "brier": float(np.mean((quality - ds.scores[dev]) ** 2)),
                    }
                )
    best = min(table, key=lambda r: (r["brier"], r["k"], r["temperature"], r["prior_strength"]))
    selected = asdict(fit.knn_config)
    chosen: dict[tuple[int, float, float], list[str]] = {}
    for row in table:
        key = (int(row["k_effective"]), row["temperature"], row["prior_strength"])
        if row["brier"] <= (1 + NEAR_BEST_BRIER) * best["brier"]:
            chosen.setdefault(key, []).append("near_best")
        if row is best:
            chosen.setdefault(key, []).append("extended_best")
    # The M2-selected configuration is always evaluated, even if it is not on the extended grid.
    m2_key = (
        min(fit.knn_config.k, fit.predictor.size),
        fit.knn_config.temperature,
        fit.knn_config.prior_strength,
    )
    chosen.setdefault(m2_key, []).append("m2_selected")
    evaluated = []
    for (k, temperature, prior), tags in sorted(chosen.items()):
        config_fit = fit_lab(inputs, config, knn_config=KnnConfig(k, temperature, prior))
        pooled, _ = constraint_analysis(
            inputs, config_fit, config, Constraint("pooled", config.alpha, None)
        )
        evaluated.append(
            {
                "k_effective": k,
                "temperature": temperature,
                "prior_strength": prior,
                "tags": sorted(set(tags)),
                "hull_minus_router": pooled["comparisons"]["hull_minus_router"],
                "router_policy": pooled["policies"]["router"]["policy"],
                "router_test_qr": pooled["policies"]["router"]["test_qr"],
            }
        )
    signs = {np.sign(e["hull_minus_router"]["point_delta_usd"]) for e in evaluated}
    excludes_zero = all(
        e["hull_minus_router"]["ci95_delta_usd"][0] > 0
        or e["hull_minus_router"]["ci95_delta_usd"][1] < 0
        for e in evaluated
    )
    primary_verdict = next(
        e["hull_minus_router"]["verdict"] for e in evaluated if "m2_selected" in e["tags"]
    )
    differing = [e for e in evaluated if e["hull_minus_router"]["verdict"] != primary_verdict]
    return {
        "grid": {"k": EXTENDED_K, "temperature": EXTENDED_T, "prior_strength": EXTENDED_BETA},
        "dev_brier_table": table,
        "extended_best": best,
        "m2_selected": selected,
        "grid_boundary_flag": best["k_effective"] == min(max(EXTENDED_K), fit.predictor.size)
        or best["temperature"] == max(EXTENDED_T),
        "near_best_threshold_relative": NEAR_BEST_BRIER,
        "evaluated": evaluated,
        "robustness": "insensitive" if len(signs) == 1 and excludes_zero else "sensitive",
        "configurations_with_differing_verdict": [
            (e["k_effective"], e["temperature"], e["prior_strength"]) for e in differing
        ],
    }


@dataclass
class SuiteResult:
    results: dict[str, Any]
    primary: LabResult
    sensitivity_table: list[dict[str, Any]]


def run_suite(inputs: LabInputs, config: M2Config, *, hle_source: str | None) -> SuiteResult:
    """Primary M2 analysis plus every M2b analysis for one suite. Deterministic."""
    primary = run_lab(inputs, config)
    fit = fit_lab(inputs, config)
    pooled, pooled_deltas = constraint_analysis(
        inputs, fit, config, Constraint("pooled", config.alpha, None)
    )
    floors, _ = constraint_analysis(
        inputs, fit, config, Constraint("floors", config.alpha, FLOOR_ALPHA)
    )
    if primary.bootstrap_deltas is None:
        msg = "run_lab did not return bootstrap deltas"
        raise RuntimeError(msg)
    reproduces = bool(np.array_equal(pooled_deltas["hull"], primary.bootstrap_deltas))
    sens = sensitivity(inputs, fit, config)
    results: dict[str, Any] = {
        "suite": config.suite,
        "fit": {
            key: primary.results[key]
            for key in (
                "splits",
                "clusters",
                "knn",
                "reference_model",
                "cheapest_model",
                "hull_vertices_dev",
                "pareto_frontier_dev",
                "cost_scale_reference_train_mean_usd",
                "reference_test",
            )
        },
        "primary_g1": primary.results["e2"]
        | {"e4": primary.results["e4"], "splits": primary.results["splits"]},
        "pooled_constraint": pooled,
        "pooled_bootstrap_matches_primary": reproduces,
        "floors_constraint": floors,
        "cost_study": cost_study(inputs, fit, config),
        "sensitivity": {k: v for k, v in sens.items() if k != "dev_brier_table"},
        "primary_exploratory": primary.results["exploratory"],
    }
    if hle_source is not None:
        results["hle_diagnosis"] = diagnose_source(inputs, fit, config, hle_source)
    return SuiteResult(results, primary, sens["dev_brier_table"])


# ------------------------------------------------------------------------------------------
# G1 across suites
# ------------------------------------------------------------------------------------------


def g1_decision(suites: dict[str, dict[str, Any]], familywise: float = 0.05) -> dict[str, Any]:
    """Holm over the suites' bootstrap p-values (protocol §3).

    PASS iff every suite is rejected by Holm and every point estimate is > 0; FAIL iff any
    suite's own verdict is "not supported"; otherwise INCONCLUSIVE.
    """
    ordered = sorted(suites, key=lambda s: (suites[s]["bootstrap_p_two_sided"], s))
    rejected: dict[str, bool] = dict.fromkeys(suites, False)
    m = len(ordered)
    for rank, suite in enumerate(ordered):
        threshold = familywise / (m - rank)
        if suites[suite]["bootstrap_p_two_sided"] <= threshold:
            rejected[suite] = True
        else:
            break
    if any(s["verdict"] == "not supported" for s in suites.values()):
        verdict = "FAIL"
    elif all(rejected.values()) and all(s["point_delta_usd"] > 0 for s in suites.values()):
        verdict = "PASS"
    else:
        verdict = "INCONCLUSIVE"
    return {
        "rule": "Holm over per-suite two-sided bootstrap p at family-wise 0.05; PASS iff all "
        "rejected and all points > 0; FAIL iff any suite verdict is 'not supported'",
        "per_suite": {
            s: {
                "point_delta_usd": suites[s]["point_delta_usd"],
                "ci95_delta_usd": suites[s]["ci95_delta_usd"],
                "bootstrap_p_two_sided": suites[s]["bootstrap_p_two_sided"],
                "verdict": suites[s]["verdict"],
                "holm_rejected": rejected[s],
            }
            for s in suites
        },
        "verdict": verdict,
    }


# ------------------------------------------------------------------------------------------
# Data preparation and the runner
# ------------------------------------------------------------------------------------------


def cross_suite_duplicates(
    target: NDArray[np.float32], other: NDArray[np.float32], threshold: float, block: int = 512
) -> tuple[BoolArray, FloatArray]:
    """Items of ``target`` whose max cosine similarity to any ``other`` item is >= threshold."""
    other64 = other.astype(np.float64)
    best = np.empty(len(target))
    for start in range(0, len(target), block):
        best[start : start + block] = (
            target[start : start + block].astype(np.float64) @ other64.T
        ).max(axis=1)
    return best >= threshold, best


def reproduces_committed(rerun: dict[str, Any], committed: dict[str, Any]) -> list[str]:
    """Keys whose values differ between a re-run of M2 and its committed results.json.

    The only allowed difference is the new ``e2.bootstrap_p_two_sided`` key, which the
    committed M2 run predates. Floats round-trip exactly through JSON, so equality is exact.
    """
    candidate = json.loads(json.dumps(_json_safe(rerun), allow_nan=False))
    candidate["e2"].pop("bootstrap_p_two_sided", None)
    differing = sorted(
        k for k in set(candidate) | set(committed) if candidate.get(k) != committed.get(k)
    )
    differing += sorted(
        f"e2.{k}"
        for k in set(candidate.get("e2", {})) | set(committed.get("e2", {}))
        if candidate.get("e2", {}).get(k) != committed.get("e2", {}).get(k)
    )
    return differing


def main(argv: list[str] | None = None) -> int:  # noqa: PLR0915 (one linear runner)
    parser = argparse.ArgumentParser(description="Run the pre-registered M2b experiments.")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--results-dir", type=Path, default=Path("benchmarks/results"))
    parser.add_argument(
        "--allow-dirty", action="store_true", help="development only; writes to benchmarks/scratch"
    )
    args = parser.parse_args(argv)
    started = time.time()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    env = environment()
    results_dir = args.results_dir
    if env["git_dirty"]:
        if not args.allow_dirty:
            print("refusing to run on a dirty working tree", file=sys.stderr)
            return 2
        results_dir = Path("benchmarks/scratch")
    model_dir = args.data_dir / "cache/models/all-MiniLM-L6-v2"
    cache_dir = args.data_dir / "cache/embeddings"

    raw1, report1 = load_llmrouterbench(
        args.data_dir / "raw/llmrouterbench/extracted/bench-release",
        LLMROUTERBENCH_DATASET_SPLITS,
        LLMROUTERBENCH_MODELS,
    )
    digest1 = verify_against_manifest(
        report1.files_sha256, REPO_ROOT / "data/manifests/llmrouterbench.json"
    )
    emb1, emb1_sha = load_embeddings(raw1, model_dir, cache_dir)
    raw2_full, report2 = load_autobench(args.data_dir / "raw/autobench-arb-2026-10")
    digest2 = verify_against_manifest(
        report2.files_sha256, REPO_ROOT / "data/manifests/autobench_arb_2026_10.json"
    )
    emb2_full, emb2_sha = load_embeddings(raw2_full, model_dir, cache_dir)
    duplicate, best_similarity = cross_suite_duplicates(emb2_full, emb1, CROSS_SUITE_SIMILARITY)
    keep = np.flatnonzero(~duplicate)
    raw2: RoutingDataset = raw2_full.subset(keep)
    emb2 = emb2_full[keep]

    config1 = M2Config()
    config2 = replace(M2Config(), suite=AUTOBENCH_NAME)
    inputs1 = build_inputs(raw1, emb1, config1)
    inputs2 = build_inputs(raw2, emb2, config2)
    suite1 = run_suite(inputs1, config1, hle_source="hle")
    suite2 = run_suite(inputs2, config2, hle_source=None)

    committed = json.loads(
        (REPO_ROOT / SUITE1_COMMITTED_RUN / "results.json").read_text(encoding="utf-8")
    )
    differing = reproduces_committed(suite1.primary.results, committed)
    reproduced = not differing
    if not reproduced:  # protocol §3: the run is invalid; never write it as a result
        results_dir = Path("benchmarks/scratch")
    primary = {
        config1.suite: suite1.results["primary_g1"],
        config2.suite: suite2.results["primary_g1"],
    }
    strengthened = {
        s.results["suite"]: s.results["floors_constraint"]["comparisons"]["hull_minus_router"]
        for s in (suite1, suite2)
    }
    results: dict[str, Any] = {
        "protocol": PROTOCOL,
        "suite1_reproduces_committed_m2": {
            "committed_run": SUITE1_COMMITTED_RUN,
            "compared": "entire results.json (all of E2, E4, exploratory)",
            "reproduced_exactly": reproduced,
            "differing_keys": differing,
        },
        "g1_primary": g1_decision(primary)
        if reproduced
        else {"verdict": "INVALID", "reason": "suite 1 did not reproduce the committed M2 run"},
        "g1_strengthened_secondary": g1_decision(strengthened),
        "suites": {config1.suite: suite1.results, config2.suite: suite2.results},
    }
    suffix = "-dirty" if env["git_dirty"] else ""
    run_id = f"m2b-{stamp}-{env['git_sha'][:8]}{suffix}"
    out_dir = results_dir / run_id
    load2 = asdict(report2)
    load2.pop("files_sha256")
    load1 = asdict(report1)
    load1.pop("files_sha256")
    run = {
        "run_id": run_id,
        "started_utc": stamp,
        "duration_seconds": round(time.time() - started, 1),
        "environment": env,
        "configs": {config1.suite: asdict(config1), config2.suite: asdict(config2)},
        "data": {
            config1.suite: {
                "manifest": "data/manifests/llmrouterbench.json",
                "files_digest": digest1,
                "load_report": load1,
                "fingerprint": inputs1.dataset.fingerprint(),
                "embeddings_sha256": emb1_sha,
            },
            config2.suite: {
                "manifest": "data/manifests/autobench_arb_2026_10.json",
                "files_digest": digest2,
                "load_report": load2,
                "cross_suite_dedup": {
                    "similarity_threshold": CROSS_SUITE_SIMILARITY,
                    "items_before": raw2_full.n_items,
                    "items_dropped": int(duplicate.sum()),
                    "max_similarity_to_suite1_quantiles": {
                        str(q): float(np.quantile(best_similarity, q)) for q in (0.5, 0.9, 1.0)
                    },
                },
                "fingerprint": inputs2.dataset.fingerprint(),
                "embeddings_sha256": emb2_sha,
            },
        },
        "embedding_model": {"name": MINILM_L6_V2.name, "revision": MINILM_L6_V2.revision},
        "sealed_splits": "sealed outcomes (scores, costs) are never used; sealed items take "
        "part only in label-free steps over the full data (clustering, split assignment, "
        "train-donor imputation bookkeeping, fingerprints) and suite-1 sealed prompt embeddings "
        "in the cross-suite deduplication",
    }
    out_dir.mkdir(parents=True, exist_ok=False)
    _write_json(out_dir / "run.json", run)
    _write_json(out_dir / "results.json", results)
    for name, suite, inputs in (("suite1", suite1, inputs1), ("suite2", suite2, inputs2)):
        _write_rows(out_dir / f"{name}_sensitivity_dev_brier.csv", suite.sensitivity_table)
        _write_rows(out_dir / f"{name}_per_item_test.csv", suite.primary.per_item_test)
        _write_rows(
            out_dir / f"{name}_splits.csv",
            [
                {"item_id": i, "cluster": c, "split": label.value}
                for i, c, label in zip(
                    inputs.dataset.item_ids,
                    inputs.assignment.clusters.tolist(),
                    inputs.assignment.labels,
                    strict=True,
                )
            ],
        )
    g1 = results["g1_primary"]
    print(f"{run_id}: G1 primary {g1['verdict']}; suite-1 reproduced={reproduced}")
    for suite, row in g1.get("per_suite", {}).items():
        print(
            f"  {suite}: delta={row['point_delta_usd']:.6f} CI={row['ci95_delta_usd']} "
            f"p={row['bootstrap_p_two_sided']:.4f} {row['verdict']}"
        )
    if not reproduced:
        print(f"suite 1 differs from {SUITE1_COMMITTED_RUN} at {differing}", file=sys.stderr)
    return 0 if reproduced else 3


if __name__ == "__main__":
    sys.exit(main())
