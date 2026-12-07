"""M2 offline routing lab: E2 (kNN router vs certified non-routing hull) and E4 (target coverage).

Implements benchmarks/protocols/m2_llmrouterbench.md. ``run_lab`` is a pure function of the
prepared data and the frozen configuration; ``main`` adds loading, verification, caching and
artefact writing. Only the train/dev/calib/test splits are ever indexed; the sealed split is
never read here.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import platform
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from nexus.embedding.onnx import MINILM_L6_V2, OnnxSentenceEmbedder
from nexus.evaluation.baselines import (
    PolicyFamily,
    hull_mixture_family,
    pareto_frontier,
    router_family,
    single_model_family,
    upper_hull_vertices,
)
from nexus.evaluation.data import (
    LLMROUTERBENCH_DATASET_SPLITS,
    LLMROUTERBENCH_MODELS,
    CostPolicy,
    RoutingDataset,
    impute_invalid_costs,
    load_llmrouterbench,
)
from nexus.evaluation.splits import Split, SplitAssignment, assign_splits, cluster_items
from nexus.evaluation.stats import (
    bootstrap_p_value,
    clopper_pearson,
    expected_calibration_error,
    percentile_interval,
    stratified_cluster_resample,
)
from nexus.routing.calibration import ClusterTotals, cluster_totals, learn_then_test
from nexus.routing.knn import KnnConfig, KnnPrediction, KnnPredictor, Neighbours
from nexus.routing.policy import select_models

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]
Embeddings = NDArray[np.float32]
REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class M2Config:
    """Every value here is pre-registered in benchmarks/protocols/m2_llmrouterbench.md."""

    suite: str = "llmrouterbench-performance-cost"
    cost_policy: CostPolicy = "impute_median"
    seed: int = 20261207
    cluster_threshold: float = 0.90
    fractions: tuple[tuple[Split, float], ...] = (
        (Split.TRAIN, 0.45),
        (Split.DEV, 0.15),
        (Split.CALIB, 0.15),
        (Split.TEST, 0.15),
        (Split.SEALED, 0.10),
    )
    k_grid: tuple[int, ...] = (10, 25, 50, 100)
    temperature_grid: tuple[float, ...] = (0.02, 0.05, 0.1)
    prior_grid: tuple[float, ...] = (1.0, 5.0, 20.0)
    mu_max: float = 1e3
    mu_min: float = 1e-3
    mu_count: int = 200
    alpha: float = 0.95
    delta: float = 0.05
    hull_step: float = 0.02
    bootstrap_resamples: int = 2000
    e4_repeats: int = 200
    near_duplicate_sensitivity_similarity: float = 0.80

    def mu_grid(self) -> FloatArray:
        return np.geomspace(self.mu_max, self.mu_min, self.mu_count)


@dataclass(frozen=True)
class LabInputs:
    dataset: RoutingDataset
    embeddings: Embeddings
    assignment: SplitAssignment


def build_inputs(raw: RoutingDataset, embeddings: Embeddings, config: M2Config) -> LabInputs:
    """Cluster, split, then (primary analysis) impute invalid costs from train donors only."""
    clusters = cluster_items(raw.prompts, embeddings, config.cluster_threshold)
    assignment = assign_splits(clusters, raw.sources, dict(config.fractions), config.seed)
    dataset = raw
    if config.cost_policy == "impute_median":
        dataset = impute_invalid_costs(raw, assignment.indices(Split.TRAIN))
    return LabInputs(dataset=dataset, embeddings=embeddings, assignment=assignment)


@dataclass(frozen=True)
class _FamilyTotals:
    """A policy family aggregated by cluster: D on calib, score and cost on test."""

    family: PolicyFamily
    calib_d: ClusterTotals
    test_score: ClusterTotals
    test_cost: ClusterTotals


@dataclass
class _Evaluation:
    """Certified policy of one family on one (calib, test) sample."""

    selected: int | None
    policy: int
    test_cost: float
    test_score: float


def _cluster_strata(
    labels: IntArray, clusters: IntArray, sources: tuple[str, ...], items: IntArray
) -> list[str]:
    """Majority source of each cluster in ``labels`` (the column order of ClusterTotals)."""
    by_cluster: dict[int, Counter[str]] = {}
    for item in items.tolist():
        by_cluster.setdefault(int(clusters[item]), Counter())[sources[item]] += 1
    if sorted(by_cluster) != labels.tolist():
        msg = "cluster labels do not match the items they were computed from"
        raise ValueError(msg)
    strata = []
    for cluster in labels.tolist():
        counts = by_cluster[cluster].most_common()
        strata.append(min(s for s, c in counts if c == counts[0][1]))
    return strata


def _family_totals(
    family: PolicyFamily,
    *,
    reference_scores: FloatArray,
    clusters: IntArray,
    calib: IntArray,
    test: IntArray,
    alpha: float,
) -> _FamilyTotals:
    d = family.scores[:, calib] - alpha * reference_scores[None, calib]
    calib_d, _ = cluster_totals(d, clusters[calib])
    test_score, _ = cluster_totals(family.scores[:, test], clusters[test])
    test_cost, _ = cluster_totals(family.costs[:, test], clusters[test])
    return _FamilyTotals(family, calib_d, test_score, test_cost)


def _evaluate(
    totals: _FamilyTotals, calib_cols: IntArray, test_cols: IntArray, delta: float
) -> _Evaluation:
    selected = learn_then_test(totals.calib_d.take(calib_cols), delta).selected
    policy = 0 if selected is None else selected  # reference policy when nothing certifies
    return _Evaluation(
        selected=selected,
        policy=policy,
        test_cost=float(totals.test_cost.take(test_cols).means()[policy]),
        test_score=float(totals.test_score.take(test_cols).means()[policy]),
    )


def _verdict(point: float, low: float, high: float) -> str:
    """Protocol §5: supported needs the whole CI above 0 *and* a positive point estimate."""
    if low > 0 and point > 0:
        return "supported"
    if high < 0 or point <= 0:
        return "not supported"
    return "inconclusive"


def _select_hyperparameters(
    predictor: KnnPredictor, embeddings: Embeddings, scores: FloatArray, config: M2Config
) -> tuple[KnnConfig, list[dict[str, float]]]:
    neighbours = predictor.neighbours(embeddings, max(config.k_grid))
    table: list[dict[str, float]] = []
    for k in config.k_grid:
        for temperature in config.temperature_grid:
            for prior in config.prior_grid:
                prediction = predictor.predict(neighbours, KnnConfig(k, temperature, prior))
                brier = float(np.mean((prediction.quality - scores) ** 2))
                table.append(
                    {"k": k, "temperature": temperature, "prior_strength": prior, "brier": brier}
                )
    best = min(table, key=lambda r: (r["brier"], r["k"], r["temperature"], r["prior_strength"]))
    chosen = KnnConfig(int(best["k"]), best["temperature"], best["prior_strength"])
    return chosen, table


@dataclass
class LabResult:
    results: dict[str, Any]
    hyperparameter_table: list[dict[str, float]]
    per_item_test: list[dict[str, Any]] = field(default_factory=list)
    bootstrap_deltas: FloatArray | None = None  # E2 hull - router, one per resample


CostEstimator = Callable[[KnnPredictor, Neighbours, KnnConfig], FloatArray]


@dataclass(frozen=True)
class LabFit:
    """Everything fitted on train/dev, and the policy families on the calib + test pool.

    Positions ``calib_pos`` / ``test_pos`` index into ``pool`` (calib items first, then test).
    """

    knn_config: KnnConfig
    hyperparameter_table: list[dict[str, float]]
    predictor: KnnPredictor
    reference: int
    vertices: list[int]
    frontier: list[int]
    cheapest: int
    cost_scale: float
    pool: IntArray
    calib_pos: IntArray
    test_pos: IntArray
    pool_neighbours: Neighbours
    prediction: KnnPrediction
    predicted_cost: FloatArray
    router: PolicyFamily
    chosen: IntArray
    families: dict[str, PolicyFamily]
    reference_scores: FloatArray
    pool_clusters: IntArray
    pool_sources: tuple[str, ...]


def fit_lab(
    inputs: LabInputs,
    config: M2Config,
    *,
    knn_config: KnnConfig | None = None,
    cost_estimator: CostEstimator | None = None,
) -> LabFit:
    """Fit on train, select on dev, build router/hull/best-single families on calib + test.

    ``knn_config`` skips dev selection (sensitivity analysis); ``cost_estimator`` replaces the
    smoothed-mean cost prediction (cost study). Defaults reproduce the M2 primary analysis.
    """
    ds, emb, assignment = inputs.dataset, inputs.embeddings, inputs.assignment
    train, dev = assignment.indices(Split.TRAIN), assignment.indices(Split.DEV)
    calib, test = assignment.indices(Split.CALIB), assignment.indices(Split.TEST)
    pool = np.concatenate([calib, test])
    models = ds.models

    predictor = KnnPredictor(emb[train], ds.scores[train], ds.costs[train])
    hp_table: list[dict[str, float]] = []
    if knn_config is None:
        knn_config, hp_table = _select_hyperparameters(predictor, emb[dev], ds.scores[dev], config)
    dev_q, dev_c = ds.scores[dev].mean(axis=0), ds.costs[dev].mean(axis=0)
    vertices = upper_hull_vertices(dev_c, dev_q)
    reference = vertices[0]
    cost_scale = float(ds.costs[train, reference].mean())

    pool_neighbours = predictor.neighbours(emb[pool], knn_config.k)
    prediction = predictor.predict(pool_neighbours, knn_config)
    predicted_cost = (
        prediction.cost
        if cost_estimator is None
        else cost_estimator(predictor, pool_neighbours, knn_config)
    )
    pool_scores, pool_costs = ds.scores[pool], ds.costs[pool]
    router, chosen = router_family(
        config.mu_grid(),
        reference=reference,
        predicted_quality=prediction.quality,
        normalised_predicted_cost=predicted_cost / cost_scale,
        scores=pool_scores,
        costs=pool_costs,
    )
    frontier = pareto_frontier(dev_c, dev_q)
    families = {
        "router": router,
        "hull": hull_mixture_family(vertices, models, pool_scores, pool_costs, config.hull_step),
        "best_single": single_model_family(
            "best_single", frontier, models, pool_scores, pool_costs
        ),
    }
    return LabFit(
        knn_config=knn_config,
        hyperparameter_table=hp_table,
        predictor=predictor,
        reference=reference,
        vertices=vertices,
        frontier=frontier,
        cheapest=int(np.argmin(dev_c)),
        cost_scale=cost_scale,
        pool=pool,
        calib_pos=np.arange(len(calib), dtype=np.intp),
        test_pos=np.arange(len(calib), len(pool), dtype=np.intp),
        pool_neighbours=pool_neighbours,
        prediction=prediction,
        predicted_cost=predicted_cost,
        router=router,
        chosen=chosen,
        families=families,
        reference_scores=pool_scores[:, reference],
        pool_clusters=assignment.clusters[pool],
        pool_sources=tuple(ds.sources[i] for i in pool.tolist()),
    )


def cluster_strata_for(fit: LabFit, positions: IntArray) -> tuple[IntArray, list[str]]:
    """Cluster labels (ClusterTotals column order) of ``positions`` and each one's stratum."""
    _, labels = cluster_totals(np.zeros((1, len(positions))), fit.pool_clusters[positions])
    return labels, _cluster_strata(labels, fit.pool_clusters, fit.pool_sources, positions)


def run_lab(inputs: LabInputs, config: M2Config) -> LabResult:  # noqa: PLR0915 (one pipeline)
    """Run E2 and E4 exactly as pre-registered. Deterministic given inputs and config."""
    ds, assignment = inputs.dataset, inputs.assignment
    fit = fit_lab(inputs, config)
    models = ds.models
    knn_config, hp_table = fit.knn_config, fit.hyperparameter_table
    vertices, frontier, reference = fit.vertices, fit.frontier, fit.reference
    cheapest, cost_scale, pool = fit.cheapest, fit.cost_scale, fit.pool
    calib_pos, test_pos = fit.calib_pos, fit.test_pos
    pool_neighbours, prediction = fit.pool_neighbours, fit.prediction
    router, chosen, families = fit.router, fit.chosen, fit.families
    reference_scores, pool_clusters, pool_sources = (
        fit.reference_scores,
        fit.pool_clusters,
        fit.pool_sources,
    )
    pool_scores, pool_costs = ds.scores[pool], ds.costs[pool]
    totals = {
        name: _family_totals(
            f,
            reference_scores=reference_scores,
            clusters=pool_clusters,
            calib=calib_pos,
            test=test_pos,
            alpha=config.alpha,
        )
        for name, f in families.items()
    }
    _, calib_strata = cluster_strata_for(fit, calib_pos)
    reference_cost_totals, _ = cluster_totals(
        pool_costs[test_pos, reference][None, :], pool_clusters[test_pos]
    )
    _, test_strata = cluster_strata_for(fit, test_pos)
    all_calib = np.arange(len(calib_strata), dtype=np.intp)
    all_test = np.arange(len(test_strata), dtype=np.intp)
    reference_test_score = float(reference_scores[test_pos].mean())
    reference_test_cost = float(pool_costs[test_pos, reference].mean())

    # --- E2 point estimate ----------------------------------------------------------------
    point = {n: _evaluate(t, all_calib, all_test, config.delta) for n, t in totals.items()}

    def describe(name: str, ev: _Evaluation) -> dict[str, Any]:
        fam = families[name]
        per_source = {}
        test_sources = np.array([pool_sources[i] for i in test_pos.tolist()])
        for source in sorted(set(test_sources.tolist())):
            mask = test_sources == source
            q_ref = reference_scores[test_pos][mask].mean()
            per_source[source] = {
                "n": int(mask.sum()),
                "qr": float(fam.scores[ev.policy, test_pos][mask].mean() / q_ref)
                if q_ref > 0
                else None,
                "mean_cost": float(fam.costs[ev.policy, test_pos][mask].mean()),
            }
        bounds = learn_then_test(totals[name].calib_d, config.delta).lower_bounds
        return {
            "certified": ev.selected is not None,
            "policy_index": ev.policy,
            "policy": fam.labels[ev.policy],
            "family_size": len(fam.labels),
            "calib_lower_bound": float(bounds[ev.policy]),
            "policies_tested": int(np.sum(~np.isnan(bounds))),
            "test_mean_cost": ev.test_cost,
            "test_mean_score": ev.test_score,
            "test_qr": ev.test_score / reference_test_score,
            "test_cost_reduction_vs_reference": 1.0 - ev.test_cost / reference_test_cost,
            "per_source_test": per_source,
        }

    # --- E2 bootstrap with re-certification inside every resample ---------------------------
    rng = np.random.default_rng(config.seed)
    deltas = np.empty(config.bootstrap_resamples)
    relative = np.empty(config.bootstrap_resamples)
    uncertified = Counter[str]()
    for b in range(config.bootstrap_resamples):
        calib_cols = stratified_cluster_resample(calib_strata, rng)
        test_cols = stratified_cluster_resample(test_strata, rng)
        router_b = _evaluate(totals["router"], calib_cols, test_cols, config.delta)
        hull_b = _evaluate(totals["hull"], calib_cols, test_cols, config.delta)
        uncertified.update(
            name for name, ev in (("router", router_b), ("hull", hull_b)) if ev.selected is None
        )
        deltas[b] = hull_b.test_cost - router_b.test_cost
        relative[b] = deltas[b] / float(reference_cost_totals.take(test_cols).means()[0])
    point_delta = point["hull"].test_cost - point["router"].test_cost
    ci = percentile_interval(deltas)
    ci_relative = percentile_interval(relative)

    # --- E4: repeated calib/test re-splits of the pool --------------------------------------
    d_pool = {
        name: f.scores - config.alpha * reference_scores[None, :] for name, f in families.items()
    }
    e4_runs: dict[str, list[tuple[bool, bool, bool, float]]] = {"router": [], "hull": []}
    for repeat in range(1, config.e4_repeats + 1):
        split = assign_splits(
            pool_clusters, pool_sources, {Split.CALIB: 0.5, Split.TEST: 0.5}, seed=repeat
        )
        new_calib, new_test = split.indices(Split.CALIB), split.indices(Split.TEST)
        for name, runs in e4_runs.items():
            calib_totals, _ = cluster_totals(d_pool[name][:, new_calib], pool_clusters[new_calib])
            selected = learn_then_test(calib_totals, config.delta).selected
            policy = 0 if selected is None else selected
            pool_ok = float(d_pool[name][policy].mean()) >= 0
            holdout_ok = float(d_pool[name][policy, new_test].mean()) >= 0
            qr = float(families[name].scores[policy].mean() / reference_scores.mean())
            runs.append((pool_ok, holdout_ok, selected is None, qr))
    e4: dict[str, Any] = {}
    for name, runs in e4_runs.items():
        n = len(runs)
        successes = sum(r[0] for r in runs)
        holdout = sum(r[1] for r in runs)
        e4[name] = {
            "repeats": n,
            "coverage_pool": successes / n,
            "coverage_pool_ci95_clopper_pearson": clopper_pearson(successes, n),
            "ci_note": "conditional on this pool; re-splits share one pool, so not iid",
            "criterion_met": successes / n >= 1 - config.delta,
            "uncertified_repeats": sum(r[2] for r in runs),
            "mean_excess_pool_qr": float(np.mean([r[3] for r in runs]) - config.alpha),
            "coverage_holdout_half_secondary": holdout / n,
        }

    # --- exploratory ------------------------------------------------------------------------
    test_scores, test_costs = pool_scores[test_pos], pool_costs[test_pos]
    rows = np.arange(len(test_pos))
    oracle = []
    for mu in config.mu_grid():
        choice = select_models(test_scores, test_costs / cost_scale, float(mu))
        oracle.append(
            (float(test_scores[rows, choice].mean()), float(test_costs[rows, choice].mean()))
        )
    feasible = [c for q, c in oracle if q >= config.alpha * reference_test_score]
    predicted_q = prediction.quality[test_pos]
    measured = (test_costs > 0) & ~ds.cost_invalid[pool[test_pos]]
    mape = {
        m: _mean_or_none(
            np.abs(prediction.cost[test_pos, j] - test_costs[:, j])[measured[:, j]]
            / test_costs[measured[:, j], j]
        )
        for j, m in enumerate(models)
    }
    router_choice = chosen[point["router"].policy, test_pos]
    nearest_train = pool_neighbours.similarity[test_pos, 0]
    far = nearest_train < config.near_duplicate_sensitivity_similarity
    far_delta = float(
        families["hull"].costs[point["hull"].policy, test_pos][far].mean()
        - router.costs[point["router"].policy, test_pos][far].mean()
    )

    results: dict[str, Any] = {
        "protocol": "benchmarks/protocols/m2_llmrouterbench.md",
        "suite": config.suite,
        "cost_policy": config.cost_policy,
        "splits": {s.value: int(np.sum(np.array(assignment.labels) == s)) for s in Split},
        "clusters": {
            "count": len(np.unique(assignment.clusters)),
            "largest": int(np.max(np.bincount(assignment.clusters))),
        },
        "knn": asdict(knn_config),
        "reference_model": models[reference],
        "cheapest_model": models[cheapest],
        "hull_vertices_dev": [models[v] for v in vertices],
        "pareto_frontier_dev": [models[v] for v in frontier],
        "cost_scale_reference_train_mean_usd": cost_scale,
        "reference_test": {"mean_score": reference_test_score, "mean_cost": reference_test_cost},
        "e2": {
            "primary_endpoint": (
                "test mean cost (USD/item) of certified hull minus certified router"
            ),
            "alpha": config.alpha,
            "delta": config.delta,
            "point_delta_usd": point_delta,
            "ci95_delta_usd": ci,
            "point_delta_relative_to_reference_cost": point_delta / reference_test_cost,
            "ci95_delta_relative_to_reference_cost": ci_relative,
            "bootstrap_resamples": config.bootstrap_resamples,
            "bootstrap_p_two_sided": bootstrap_p_value(deltas),
            "bootstrap_uncertified_counts": dict(uncertified),
            "inference_note": "conditional on the fixed train/dev fit (index, hyperparameters, "
            "reference, hull vertices); percentile CI of a statistic with selection inside",
            "verdict": _verdict(point_delta, *ci),
            "router": describe("router", point["router"]) | {"mu": _mu_of(router, point["router"])},
            "hull": describe("hull", point["hull"]),
        },
        "e4": e4,
        "exploratory": {
            "best_single_certified": describe("best_single", point["best_single"]),
            "always_reference": {"test_mean_cost": reference_test_cost, "test_qr": 1.0},
            "always_cheapest": {
                "model": models[cheapest],
                "test_mean_cost": float(test_costs[:, cheapest].mean()),
                "test_qr": float(test_scores[:, cheapest].mean() / reference_test_score),
            },
            "oracle_min_cost_at_alpha_on_test": min(feasible) if feasible else None,
            "test_brier": float(np.mean((predicted_q - test_scores) ** 2)),
            "test_ece": expected_calibration_error(predicted_q, test_scores),
            "test_cost_mape_measured_cells": mape,
            "router_test_choice_counts": {
                models[m]: int(c)
                for m, c in zip(*np.unique(router_choice, return_counts=True), strict=True)
            },
            "nearest_train_similarity_test_quantiles": {
                str(q): float(np.quantile(nearest_train, q)) for q in (0.5, 0.9, 0.99, 1.0)
            },
            "near_duplicate_sensitivity": {
                "max_similarity_below": config.near_duplicate_sensitivity_similarity,
                "test_items_kept": int(far.sum()),
                "point_delta_usd_same_certified_policies": far_delta,
            },
            "single_models_test": {
                m: {
                    "mean_score": float(test_scores[:, j].mean()),
                    "mean_cost": float(test_costs[:, j].mean()),
                }
                for j, m in enumerate(models)
            },
        },
    }
    per_item = [
        {
            "item_id": ds.item_ids[pool[p]],
            "source": ds.sources[pool[p]],
            "cluster": int(pool_clusters[p]),
            "nearest_train_similarity": float(pool_neighbours.similarity[p, 0]),
            "reference_score": float(reference_scores[p]),
            "reference_cost": float(pool_costs[p, reference]),
            "router_model": models[int(chosen[point["router"].policy, p])],
            "router_score": float(router.scores[point["router"].policy, p]),
            "router_cost": float(router.costs[point["router"].policy, p]),
            "hull_expected_score": float(families["hull"].scores[point["hull"].policy, p]),
            "hull_expected_cost": float(families["hull"].costs[point["hull"].policy, p]),
        }
        for p in test_pos.tolist()
    ]
    return LabResult(
        results=results,
        hyperparameter_table=hp_table,
        per_item_test=per_item,
        bootstrap_deltas=deltas,
    )


def _mean_or_none(values: FloatArray) -> float | None:
    return float(values.mean()) if values.size else None


def _mu_of(router: PolicyFamily, evaluation: _Evaluation) -> float | None:
    label = router.labels[evaluation.policy]
    return float(label.removeprefix("mu=")) if label.startswith("mu=") else None


# ------------------------------------------------------------------------------------------
# I/O: data loading, verification, embedding cache, provenance and artefacts
# ------------------------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_against_manifest(files_sha256: dict[str, str], manifest_path: Path) -> str:
    """Every JSON under the data root must be exactly the committed manifest's file set."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected: dict[str, str] = manifest["files_sha256"]
    if files_sha256 != expected:
        extra = sorted(set(files_sha256) - set(expected))
        missing = sorted(set(expected) - set(files_sha256))
        changed = sorted(
            k for k in set(expected) & set(files_sha256) if expected[k] != files_sha256[k]
        )
        msg = (
            f"data does not match {manifest_path}: "
            f"extra={extra[:3]} missing={missing[:3]} changed={changed[:3]}"
        )
        raise ValueError(msg)
    return _sha256_bytes(json.dumps(sorted(files_sha256.items())).encode("utf-8"))


def load_embeddings(
    dataset: RoutingDataset, model_dir: Path, cache_dir: Path
) -> tuple[Embeddings, str]:
    """Embed prompts once per (prompt set, model files, settings); cache as a plain .npy."""
    key_material = json.dumps(
        [dataset.prompts, MINILM_L6_V2.files_sha256, MINILM_L6_V2.max_tokens]
    ).encode("utf-8")
    path = cache_dir / f"{_sha256_bytes(key_material)[:24]}.npy"
    if path.exists():
        embeddings: Embeddings = np.load(path, allow_pickle=False)
    else:
        embeddings = OnnxSentenceEmbedder(model_dir).embed(list(dataset.prompts))
        path.parent.mkdir(parents=True, exist_ok=True)
        np.save(path, embeddings, allow_pickle=False)
    if embeddings.dtype != np.float32 or embeddings.shape != (
        dataset.n_items,
        MINILM_L6_V2.dimension,
    ):
        msg = f"cached embeddings {path} have dtype {embeddings.dtype}, shape {embeddings.shape}"
        raise ValueError(msg)
    return embeddings, _sha256_bytes(np.ascontiguousarray(embeddings).tobytes())


def _git(*args: str) -> str:
    # Fixed argv without a shell, run in this repository; git is resolved from PATH.
    completed = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
    )
    return completed.stdout.strip()


def environment() -> dict[str, Any]:
    packages = ("numpy", "scipy", "onnxruntime", "tokenizers", "nexus")
    blas = io.StringIO()
    stdout, sys.stdout = sys.stdout, blas
    try:
        np.show_config()
    finally:
        sys.stdout = stdout
    return {
        "git_sha": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain")),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "processor": platform.processor(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "packages": {p: metadata.version(p) for p in packages},
        "numpy_config": blas.getvalue(),
    }


def _json_safe(value: object) -> object:
    """Recursively map non-finite floats to None so artefacts are strict JSON."""
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(v) for v in value]
    if isinstance(value, float | np.floating):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, np.integer | np.bool_):
        return value.item()
    if value is None or isinstance(value, str | int | bool):
        return value
    msg = f"unexpected type in results: {type(value).__name__}"
    raise TypeError(msg)


def _write_json(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(_json_safe(payload), indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        msg = f"refusing to write empty table {path.name}"
        raise ValueError(msg)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def write_artifacts(
    out_dir: Path,
    *,
    config: M2Config,
    inputs: LabInputs,
    result: LabResult,
    provenance: dict[str, Any],
) -> None:
    ds, assignment = inputs.dataset, inputs.assignment
    if not result.per_item_test or not result.hyperparameter_table:
        msg = "lab result has empty tables"
        raise ValueError(msg)
    splits_csv = io.StringIO()
    writer = csv.writer(splits_csv, lineterminator="\n")
    writer.writerow(["item_id", "cluster", "split"])
    for item, cluster, label in zip(
        ds.item_ids, assignment.clusters.tolist(), assignment.labels, strict=True
    ):
        writer.writerow([item, cluster, label.value])
    sealed_ids = [ds.item_ids[i] for i in assignment.indices(Split.SEALED).tolist()]
    run = provenance | {
        "config": asdict(config),
        "data_fingerprint": ds.fingerprint(),
        "splits_csv_sha256": _sha256_bytes(splits_csv.getvalue().encode("utf-8")),
        "sealed_split": {
            "items": len(sealed_ids),
            "ids_sha256": _sha256_bytes("\n".join(sealed_ids).encode("utf-8")),
            "note": "never loaded by M2 experiments",
        },
    }
    out_dir.mkdir(parents=True, exist_ok=False)
    _write_json(out_dir / "run.json", run)
    _write_json(out_dir / "results.json", result.results)
    (out_dir / "splits.csv").write_text(splits_csv.getvalue(), encoding="utf-8", newline="\n")
    _write_rows(out_dir / "hyperparameters_dev.csv", result.hyperparameter_table)
    _write_rows(out_dir / "per_item_test.csv", result.per_item_test)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the pre-registered M2 E2/E4 experiment.")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--results-dir", type=Path, default=Path("benchmarks/results"))
    parser.add_argument(
        "--cost-policy", choices=["impute_median", "as_recorded"], default="impute_median"
    )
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
            print(
                "refusing to run on a dirty working tree (results must map to a commit)",
                file=sys.stderr,
            )
            return 2
        results_dir = Path("benchmarks/scratch")
    config = M2Config(cost_policy=args.cost_policy)
    raw, report = load_llmrouterbench(
        args.data_dir / "raw/llmrouterbench/extracted/bench-release",
        LLMROUTERBENCH_DATASET_SPLITS,
        LLMROUTERBENCH_MODELS,
    )
    files_digest = verify_against_manifest(
        report.files_sha256, REPO_ROOT / "data/manifests/llmrouterbench.json"
    )
    embeddings, embeddings_sha = load_embeddings(
        raw, args.data_dir / "cache/models/all-MiniLM-L6-v2", args.data_dir / "cache/embeddings"
    )
    inputs = build_inputs(raw, embeddings, config)
    result = run_lab(inputs, config)
    suffix = "-dirty" if env["git_dirty"] else ""
    run_id = f"m2-{config.cost_policy}-{stamp}-{env['git_sha'][:8]}{suffix}"
    load_report = asdict(report)
    load_report.pop("files_sha256")  # summarised by data_files_digest; full list is the manifest
    provenance = {
        "run_id": run_id,
        "started_utc": stamp,
        "duration_seconds": round(time.time() - started, 1),
        "environment": env,
        "data_manifest": "data/manifests/llmrouterbench.json",
        "data_files_verified_against_manifest": True,
        "data_files_digest": files_digest,
        "load_report": load_report,
        "embedding_model": {"name": MINILM_L6_V2.name, "revision": MINILM_L6_V2.revision},
        "embeddings_sha256": embeddings_sha,
    }
    write_artifacts(
        results_dir / run_id, config=config, inputs=inputs, result=result, provenance=provenance
    )
    e2 = result.results["e2"]
    print(
        f"{run_id}: delta={e2['point_delta_usd']:.6f} USD "
        f"CI95={e2['ci95_delta_usd']} verdict={e2['verdict']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
