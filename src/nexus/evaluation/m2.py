"""M2 offline routing lab: E2 (kNN router vs certified non-routing hull) and E4 (target coverage).

Implements benchmarks/protocols/m2_llmrouterbench.md. ``run_lab`` is a pure function of the
loaded data and the frozen configuration; ``main`` adds loading, caching and artefact writing.
Only the train/dev/calib/test splits are ever indexed; the sealed split is never read here.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from collections import Counter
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
    router_family,
    single_model_family,
    upper_hull_vertices,
)
from nexus.evaluation.data import (
    LLMROUTERBENCH_DATASET_SPLITS,
    LLMROUTERBENCH_MODELS,
    CostPolicy,
    RoutingDataset,
    load_llmrouterbench,
)
from nexus.evaluation.splits import Split, SplitAssignment, assign_splits, cluster_items
from nexus.evaluation.stats import (
    clopper_pearson,
    expected_calibration_error,
    percentile_interval,
    stratified_cluster_resample,
)
from nexus.routing.calibration import ClusterTotals, cluster_totals, learn_then_test
from nexus.routing.knn import KnnConfig, KnnPrediction, KnnPredictor
from nexus.routing.policy import select_models

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]
Embeddings = NDArray[np.float32]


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
    mu_count: int = 40
    alpha: float = 0.95
    delta: float = 0.05
    hull_step: float = 0.02
    bootstrap_resamples: int = 2000
    e4_repeats: int = 200

    def mu_grid(self) -> FloatArray:
        return np.geomspace(self.mu_max, self.mu_min, self.mu_count)


@dataclass(frozen=True)
class LabInputs:
    dataset: RoutingDataset
    embeddings: Embeddings
    assignment: SplitAssignment


def build_inputs(dataset: RoutingDataset, embeddings: Embeddings, config: M2Config) -> LabInputs:
    clusters = cluster_items(dataset.prompts, embeddings, config.cluster_threshold)
    assignment = assign_splits(clusters, dataset.sources, dict(config.fractions), config.seed)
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


def _family_totals(  # noqa: PLR0917 (internal helper, all arrays)
    family: PolicyFamily,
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


def _cluster_strata(clusters: IntArray, sources: tuple[str, ...], items: IntArray) -> list[str]:
    """Majority source per cluster among ``items``, ordered like ``np.unique(clusters[items])``."""
    by_cluster: dict[int, Counter[str]] = {}
    for item in items.tolist():
        by_cluster.setdefault(int(clusters[item]), Counter())[sources[item]] += 1
    strata = []
    for cluster in sorted(by_cluster):
        counts = by_cluster[cluster].most_common()
        strata.append(min(s for s, c in counts if c == counts[0][1]))
    return strata


def _verdict(point: float, low: float, high: float) -> str:
    if low > 0:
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


def run_lab(inputs: LabInputs, config: M2Config) -> LabResult:  # noqa: PLR0915 (single pre-registered pipeline)
    """Run E2 and E4 exactly as pre-registered. Deterministic given inputs and config."""
    ds, emb, assignment = inputs.dataset, inputs.embeddings, inputs.assignment
    train, dev = assignment.indices(Split.TRAIN), assignment.indices(Split.DEV)
    calib, test = assignment.indices(Split.CALIB), assignment.indices(Split.TEST)
    pool = np.concatenate([calib, test])  # positions below index into pool
    calib_pos = np.arange(len(calib), dtype=np.intp)
    test_pos = np.arange(len(calib), len(pool), dtype=np.intp)
    models = ds.models

    # --- fitting on train, selection on dev -----------------------------------------------
    predictor = KnnPredictor(emb[train], ds.scores[train], ds.costs[train])
    knn_config, hp_table = _select_hyperparameters(predictor, emb[dev], ds.scores[dev], config)
    dev_q, dev_c = ds.scores[dev].mean(axis=0), ds.costs[dev].mean(axis=0)
    vertices = upper_hull_vertices(dev_c, dev_q)
    reference = vertices[0]
    cheapest = int(np.argmin(dev_c))
    cost_scale = float(ds.costs[train, reference].mean())

    # --- families on the calib + test pool ------------------------------------------------
    prediction: KnnPrediction = predictor.predict(
        predictor.neighbours(emb[pool], knn_config.k), knn_config
    )
    pool_scores, pool_costs = ds.scores[pool], ds.costs[pool]
    router, chosen = router_family(
        config.mu_grid(),
        reference=reference,
        predicted_quality=prediction.quality,
        normalised_predicted_cost=prediction.cost / cost_scale,
        scores=pool_scores,
        costs=pool_costs,
    )
    families = {
        "router": router,
        "hull": hull_mixture_family(vertices, models, pool_scores, pool_costs, config.hull_step),
        "best_single": single_model_family(
            "best_single", vertices, models, pool_scores, pool_costs
        ),
    }
    reference_scores = pool_scores[:, reference]
    pool_clusters = assignment.clusters[pool]
    pool_sources = tuple(ds.sources[i] for i in pool.tolist())
    totals = {
        name: _family_totals(f, reference_scores, pool_clusters, calib_pos, test_pos, config.alpha)
        for name, f in families.items()
    }
    calib_strata = _cluster_strata(pool_clusters, pool_sources, calib_pos)
    test_strata = _cluster_strata(pool_clusters, pool_sources, test_pos)
    all_calib = np.arange(len(calib_strata), dtype=np.intp)
    all_test = np.arange(len(test_strata), dtype=np.intp)
    reference_test_score = float(reference_scores[test_pos].mean())
    reference_test_cost = float(pool_costs[test_pos, reference].mean())

    # --- E2 point estimate ----------------------------------------------------------------
    point = {n: _evaluate(t, all_calib, all_test, config.delta) for n, t in totals.items()}

    def describe(name: str, ev: _Evaluation) -> dict[str, Any]:
        fam = families[name]
        test_items = test_pos
        per_source = {}
        for source in sorted({pool_sources[i] for i in test_items.tolist()}):
            mask = np.array([pool_sources[i] == source for i in test_items.tolist()])
            q_pol = fam.scores[ev.policy, test_items][mask].mean()
            q_ref = reference_scores[test_items][mask].mean()
            per_source[source] = {
                "n": int(mask.sum()),
                "qr": float(q_pol / q_ref) if q_ref > 0 else None,
                "mean_cost": float(fam.costs[ev.policy, test_items][mask].mean()),
            }
        return {
            "certified": ev.selected is not None,
            "policy_index": ev.policy,
            "policy": fam.labels[ev.policy],
            "calib_lower_bound": float(
                learn_then_test(totals[name].calib_d, config.delta).lower_bounds[ev.policy]
            ),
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
        ref_cost_b = float(totals["hull"].test_cost.take(test_cols).means()[0])
        deltas[b] = hull_b.test_cost - router_b.test_cost
        relative[b] = deltas[b] / ref_cost_b
    point_delta = point["hull"].test_cost - point["router"].test_cost
    ci = percentile_interval(deltas)
    ci_relative = percentile_interval(relative)

    # --- E4: repeated calib/test re-splits of the pool --------------------------------------
    e4: dict[str, Any] = {}
    d_pool = {
        name: f.scores - config.alpha * reference_scores[None, :] for name, f in families.items()
    }
    outcomes: dict[str, list[tuple[bool, float]]] = {"router": [], "hull": []}
    for repeat in range(1, config.e4_repeats + 1):
        split = assign_splits(
            pool_clusters, pool_sources, {Split.CALIB: 0.5, Split.TEST: 0.5}, seed=repeat
        )
        new_calib, new_test = split.indices(Split.CALIB), split.indices(Split.TEST)
        for name, runs_so_far in outcomes.items():
            calib_totals, _ = cluster_totals(d_pool[name][:, new_calib], pool_clusters[new_calib])
            selected = learn_then_test(calib_totals, config.delta).selected
            policy = 0 if selected is None else selected
            test_d = float(d_pool[name][policy, new_test].mean())
            qr = float(
                families[name].scores[policy, new_test].mean() / reference_scores[new_test].mean()
            )
            runs_so_far.append((test_d >= 0, qr))
    for name, runs in outcomes.items():
        successes = sum(ok for ok, _ in runs)
        e4[name] = {
            "repeats": len(runs),
            "coverage": successes / len(runs),
            "coverage_ci95_clopper_pearson": clopper_pearson(successes, len(runs)),
            "criterion_met": successes / len(runs) >= 1 - config.delta,
            "mean_excess_qr": float(np.mean([qr for _, qr in runs]) - config.alpha),
        }

    # --- exploratory ------------------------------------------------------------------------
    test_scores, test_costs = pool_scores[test_pos], pool_costs[test_pos]
    oracle = []
    for mu in config.mu_grid():
        choice = select_models(test_scores, test_costs / cost_scale, float(mu))
        rows = np.arange(len(test_pos))
        oracle.append(
            (float(test_scores[rows, choice].mean()), float(test_costs[rows, choice].mean()))
        )
    feasible = [c for q, c in oracle if q >= config.alpha * reference_test_score]
    predicted_q = prediction.quality[test_pos]
    positive = test_costs > 0
    mape = {
        m: float(
            np.mean(
                np.abs(prediction.cost[test_pos, j] - test_costs[:, j])[positive[:, j]]
                / test_costs[positive[:, j], j]
            )
        )
        for j, m in enumerate(models)
    }
    router_choice = chosen[point["router"].policy, test_pos]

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
            "bootstrap_uncertified_counts": dict(uncertified),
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
            "test_cost_mape": mape,
            "router_test_choice_counts": {
                models[m]: int(c)
                for m, c in zip(*np.unique(router_choice, return_counts=True), strict=True)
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
    return LabResult(results=results, hyperparameter_table=hp_table, per_item_test=per_item)


def _mu_of(router: PolicyFamily, evaluation: _Evaluation) -> float | None:
    label = router.labels[evaluation.policy]
    return float(label.removeprefix("mu=")) if label.startswith("mu=") else None


# ------------------------------------------------------------------------------------------
# I/O: data loading, embedding cache, provenance and artefacts
# ------------------------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_embeddings(
    dataset: RoutingDataset, model_dir: Path, cache_dir: Path
) -> tuple[Embeddings, str]:
    """Embed prompts once per (prompt set, model revision); cache as a plain .npy (no pickle)."""
    prompt_hash = _sha256_bytes("\x1e".join(dataset.prompts).encode("utf-8"))
    path = cache_dir / f"{prompt_hash[:16]}-{MINILM_L6_V2.revision[:10]}.npy"
    if path.exists():
        embeddings: Embeddings = np.load(path, allow_pickle=False)
    else:
        embeddings = OnnxSentenceEmbedder(model_dir).embed(list(dataset.prompts))
        path.parent.mkdir(parents=True, exist_ok=True)
        np.save(path, embeddings, allow_pickle=False)
    if embeddings.shape != (dataset.n_items, MINILM_L6_V2.dimension):
        msg = f"cached embeddings {path} have shape {embeddings.shape}"
        raise ValueError(msg)
    return embeddings, _sha256_bytes(np.ascontiguousarray(embeddings).tobytes())


def _git(*args: str) -> str:
    # Fixed argv without a shell; git is resolved from PATH like any developer tool.
    completed = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def environment() -> dict[str, Any]:
    packages = ("numpy", "scipy", "onnxruntime", "tokenizers", "nexus")
    return {
        "git_sha": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain")),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "processor": platform.processor(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "packages": {p: metadata.version(p) for p in packages},
    }


def write_artifacts(
    out_dir: Path,
    *,
    config: M2Config,
    inputs: LabInputs,
    result: LabResult,
    provenance: dict[str, Any],
) -> None:
    out_dir.mkdir(parents=True, exist_ok=False)
    ds, assignment = inputs.dataset, inputs.assignment
    sealed_ids = [ds.item_ids[i] for i in assignment.indices(Split.SEALED).tolist()]
    run = provenance | {
        "config": asdict(config),
        "data_fingerprint": ds.fingerprint(),
        "sealed_split": {
            "items": len(sealed_ids),
            "ids_sha256": _sha256_bytes("\n".join(sealed_ids).encode("utf-8")),
            "note": "never loaded by M2 experiments",
        },
    }
    (out_dir / "run.json").write_text(
        json.dumps(run, indent=2, default=str) + "\n", encoding="utf-8"
    )
    (out_dir / "results.json").write_text(
        json.dumps(result.results, indent=2, default=str) + "\n", encoding="utf-8"
    )
    with (out_dir / "splits.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["item_id", "cluster", "split"])
        for item, cluster, label in zip(
            ds.item_ids, assignment.clusters.tolist(), assignment.labels, strict=True
        ):
            writer.writerow([item, cluster, label.value])
    for name, rows in (
        ("hyperparameters_dev.csv", result.hyperparameter_table),
        ("per_item_test.csv", result.per_item_test),
    ):
        with (out_dir / name).open("w", newline="", encoding="utf-8") as handle:
            writer_d = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer_d.writeheader()
            writer_d.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the pre-registered M2 E2/E4 experiment.")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--results-dir", type=Path, default=Path("benchmarks/results"))
    parser.add_argument(
        "--cost-policy", choices=["impute_median", "as_recorded"], default="impute_median"
    )
    parser.add_argument(
        "--allow-dirty", action="store_true", help="for development only; not citable"
    )
    args = parser.parse_args(argv)

    env = environment()
    if env["git_dirty"] and not args.allow_dirty:
        print(
            "refusing to run on a dirty working tree (results must map to a commit)",
            file=sys.stderr,
        )
        return 2
    config = M2Config(cost_policy=args.cost_policy)
    started = time.time()
    dataset, report = load_llmrouterbench(
        args.data_dir / "raw/llmrouterbench/extracted/bench-release",
        LLMROUTERBENCH_DATASET_SPLITS,
        LLMROUTERBENCH_MODELS,
        cost_policy=config.cost_policy,
    )
    embeddings, embeddings_sha = load_embeddings(
        dataset, args.data_dir / "cache/models/all-MiniLM-L6-v2", args.data_dir / "cache/embeddings"
    )
    inputs = build_inputs(dataset, embeddings, config)
    result = run_lab(inputs, config)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"m2-{config.cost_policy}-{stamp}-{env['git_sha'][:8]}"
    provenance = {
        "run_id": run_id,
        "started_utc": stamp,
        "duration_seconds": round(time.time() - started, 1),
        "environment": env,
        "data_manifest": "data/manifests/llmrouterbench.json",
        "load_report": asdict(report),
        "embedding_model": {"name": MINILM_L6_V2.name, "revision": MINILM_L6_V2.revision},
        "embeddings_sha256": embeddings_sha,
    }
    write_artifacts(
        args.results_dir / run_id,
        config=config,
        inputs=inputs,
        result=result,
        provenance=provenance,
    )
    e2 = result.results["e2"]
    print(
        f"{run_id}: delta={e2['point_delta_usd']:.6f} USD "
        f"CI95={e2['ci95_delta_usd']} verdict={e2['verdict']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
