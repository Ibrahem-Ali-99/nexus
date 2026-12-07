"""Diagnosis of one source family's quality degradation (M2b protocol §8, exploratory).

Separates four candidate causes, with evidence for and against each: data scarcity, prediction
failure (discrimination), calibration limitation and distribution shift; and quantifies the
objective-induced trade-off of the pooled constraint. Dev is primary; test numbers are reported
alongside and labelled test-informed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
from numpy.typing import NDArray
from scipy import stats

from nexus.evaluation.cost_study import leave_cluster_out_neighbours
from nexus.evaluation.splits import Split
from nexus.routing.calibration import cluster_totals, learn_then_test
from nexus.routing.knn import KnnPredictor, neighbour_weights
from nexus.routing.policy import select_models

if TYPE_CHECKING:
    from nexus.evaluation.m2 import LabFit, LabInputs, M2Config

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]

LEARNING_CURVE_FRACTIONS = (0.25, 0.5, 1.0)
LEARNING_CURVE_REPEATS = 10
SCARCITY_BRIER_DROP = 0.02
AUC_FAILURE = 0.60
CALIBRATION_BIAS = 0.05
SHIFT_P = 0.01
BOOTSTRAP_RESAMPLES = 2000


def auc(scores: FloatArray, labels: NDArray[np.bool_]) -> float | None:
    """Mann-Whitney AUC; None when only one class is present."""
    positives, negatives = int(labels.sum()), int((~labels).sum())
    if positives == 0 or negatives == 0:
        return None
    ranks = stats.rankdata(scores)
    return float((ranks[labels].sum() - positives * (positives + 1) / 2) / (positives * negatives))


def _median_or_none(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return float(np.median(present)) if present else None


def _cluster_bootstrap_difference(
    a: FloatArray,
    a_clusters: IntArray,
    b: FloatArray,
    b_clusters: IntArray,
    *,
    rng: np.random.Generator,
    resamples: int = BOOTSTRAP_RESAMPLES,
) -> dict[str, float | str]:
    """Percentile 95 % CI of mean(b) - mean(a), resampling clusters within each sample."""

    def totals(values: FloatArray, clusters: IntArray) -> tuple[FloatArray, FloatArray]:
        _, inverse = np.unique(clusters, return_inverse=True)
        return np.bincount(inverse, weights=values), np.bincount(inverse).astype(np.float64)

    a_sum, a_n = totals(a, a_clusters)
    b_sum, b_n = totals(b, b_clusters)
    draws = np.empty(resamples)
    for r in range(resamples):
        ia = rng.integers(0, len(a_sum), len(a_sum))
        ib = rng.integers(0, len(b_sum), len(b_sum))
        draws[r] = b_sum[ib].sum() / b_n[ib].sum() - a_sum[ia].sum() / a_n[ia].sum()
    low, high = np.quantile(draws, [0.025, 0.975])
    return {
        "difference": float(b.mean() - a.mean()),
        "ci95_low": float(low),
        "ci95_high": float(high),
        "method": "cluster bootstrap, percentile",
    }


def diagnose_source(  # noqa: PLR0915 (one diagnostic report)
    inputs: LabInputs, fit: LabFit, config: M2Config, source: str
) -> dict[str, Any]:
    ds, emb, assignment = inputs.dataset, inputs.embeddings, inputs.assignment
    train, dev, test = (assignment.indices(s) for s in (Split.TRAIN, Split.DEV, Split.TEST))
    sources = np.array(ds.sources)
    knn, predictor, reference = fit.knn_config, fit.predictor, fit.reference
    models = ds.models

    def predict(rows: IntArray, index: KnnPredictor = predictor) -> tuple[FloatArray, Any]:
        neighbours = index.neighbours(emb[rows], knn.k)
        return index.predict(neighbours, knn).quality, neighbours

    # 1. data scarcity ---------------------------------------------------------------------
    dev_q, dev_neighbours = predict(dev)
    _, support = neighbour_weights(dev_neighbours, knn)
    neighbour_sources = sources[train][dev_neighbours.index[:, : knn.k]]
    same_source = (neighbour_sources == sources[dev][:, None]).mean(axis=1)
    per_source: dict[str, dict[str, Any]] = {}
    for s in sorted(set(ds.sources)):
        mask = sources[dev] == s
        per_source[s] = {
            "train_items": int((sources[train] == s).sum()),
            "dev_items": int(mask.sum()),
            "mean_effective_support": float(support[mask].mean()) if mask.any() else None,
            "mean_same_source_neighbour_share": float(same_source[mask].mean())
            if mask.any()
            else None,
        }
    others = [v for s, v in per_source.items() if s != source and v["dev_items"]]
    other_support = float(np.median([v["mean_effective_support"] for v in others]))
    other_same = float(np.median([v["mean_same_source_neighbour_share"] for v in others]))
    target_dev = sources[dev] == source
    rng = np.random.default_rng(config.seed)
    curve: dict[str, list[float]] = {str(f): [] for f in LEARNING_CURVE_FRACTIONS}
    for _ in range(LEARNING_CURVE_REPEATS):
        order = rng.permutation(len(train))
        for fraction in LEARNING_CURVE_FRACTIONS:
            rows = train[np.sort(order[: max(1, round(fraction * len(train)))])]
            index = KnnPredictor(emb[rows], ds.scores[rows], ds.costs[rows])
            q, _ = predict(dev[target_dev], index)
            curve[str(fraction)].append(float(np.mean((q - ds.scores[dev][target_dev]) ** 2)))
    brier = {f: float(np.mean(v)) for f, v in curve.items()}
    relative_drop = 1.0 - brier["1.0"] / brier["0.5"]
    target_stats = per_source[source]
    scarcity = {
        "train_share": target_stats["train_items"] / len(train),
        "per_source_dev": per_source,
        "other_sources_median_support": other_support,
        "other_sources_median_same_source_share": other_same,
        "learning_curve_dev_brier": brier,
        "learning_curve_repeats": LEARNING_CURVE_REPEATS,
        "relative_brier_drop_50_to_100": relative_drop,
        "indicated": bool(
            relative_drop > SCARCITY_BRIER_DROP
            and (
                target_stats["mean_effective_support"] < other_support
                or target_stats["mean_same_source_neighbour_share"] < other_same
            )
        ),
    }

    # 2-3. discrimination and calibration (dev primary, test labelled) -----------------------
    test_q, _ = predict(test)
    target_test = sources[test] == source

    def discrimination_calibration(
        q: FloatArray, rows: IntArray, mask: NDArray[np.bool_]
    ) -> dict[str, Any]:
        observed = ds.scores[rows]
        per_model: dict[str, dict[str, Any]] = {}
        for j, model in enumerate(models):
            per_model[model] = {
                "auc_target": auc(q[mask, j], observed[mask, j] >= 0.5),
                "positives_target": int((observed[mask, j] >= 0.5).sum()),
                "negatives_target": int((observed[mask, j] < 0.5).sum()),
                "auc_other": auc(q[~mask, j], observed[~mask, j] >= 0.5),
                "bias_target": float(q[mask, j].mean() - observed[mask, j].mean()),
            }
        return {
            "per_model": per_model,
            "median_auc_target": _median_or_none([v["auc_target"] for v in per_model.values()]),
            "median_auc_other": _median_or_none([v["auc_other"] for v in per_model.values()]),
            "median_abs_bias_target": float(
                np.median([abs(v["bias_target"]) for v in per_model.values()])
            ),
        }

    dev_dc = discrimination_calibration(dev_q, dev, target_dev)
    test_dc = discrimination_calibration(test_q, test, target_test)
    router_mu = _certified_mu(fit, config)
    chosen_bias = None
    if router_mu is not None:
        dev_cost = predictor.predict(dev_neighbours, knn).cost
        choice = select_models(dev_q, dev_cost / fit.cost_scale, router_mu)[target_dev]
        rows = np.arange(int(target_dev.sum()))
        chosen_bias = float(
            np.mean(dev_q[target_dev][rows, choice] - ds.scores[dev][target_dev][rows, choice])
        )
    median_auc = dev_dc["median_auc_target"]
    discrimination = {
        "dev": dev_dc | {"indicated": median_auc is not None and median_auc < AUC_FAILURE},
        "test_informed": test_dc,
    }
    calibration = {
        "dev_median_abs_bias": dev_dc["median_abs_bias_target"],
        "dev_bias_of_router_chosen_models": chosen_bias,
        "router_mu_used": router_mu,
        "indicated": bool(
            dev_dc["median_abs_bias_target"] > CALIBRATION_BIAS
            or (chosen_bias is not None and chosen_bias > CALIBRATION_BIAS)
        ),
        "test_informed_median_abs_bias": test_dc["median_abs_bias_target"],
    }

    # 4. distribution shift -------------------------------------------------------------------
    is_target_train = sources[train] == source
    target_train = train[is_target_train]
    train_clusters = assignment.clusters[train]
    # Leave-cluster-out: dev/test items never have same-cluster neighbours in train.
    train_nearest = leave_cluster_out_neighbours(emb[train], train_clusters, 1).similarity[
        is_target_train, 0
    ]
    shift_rng = np.random.default_rng(config.seed)
    shift: dict[str, Any] = {}
    for name, rows in (("dev", dev[target_dev]), ("test_informed", test[target_test])):
        nearest = predictor.neighbours(emb[rows], 1).similarity[:, 0]
        ks = stats.ks_2samp(train_nearest, nearest)
        score_shift = _cluster_bootstrap_difference(
            ds.scores[target_train, reference],
            assignment.clusters[target_train],
            ds.scores[rows, reference],
            assignment.clusters[rows],
            rng=shift_rng,
        )
        low, high = float(score_shift["ci95_low"]), float(score_shift["ci95_high"])
        excludes = low > 0 or high < 0
        shift[name] = {
            "ks_statistic_nearest_train_similarity": float(ks.statistic),
            "ks_p": float(ks.pvalue),
            "ks_note": "train similarities are leave-cluster-out; KS assumes iid items, so p is "
            "approximate (items are clustered)",
            "reference_score_minus_train": score_shift,
            "criterion_met": bool(ks.pvalue < SHIFT_P or excludes),
        }
    shift["indicated"] = shift["dev"]["criterion_met"]  # the dev row decides (protocol §8)

    # Objective-induced trade-off: per-family loss against the pooled slack -----------------------
    slack = {}
    policy = _certified_router_policy(fit, config)
    for split, positions in (("calib", fit.calib_pos), ("test_informed", fit.test_pos)):
        q_ref = fit.reference_scores[positions]
        q_router = fit.router.scores[policy, positions]
        allowed = (1 - config.alpha) * q_ref.sum()
        pool_sources = np.array([fit.pool_sources[i] for i in positions.tolist()])
        slack[split] = {
            s: {
                "item_share": float((pool_sources == s).mean()),
                "loss_share_of_pooled_slack": float(
                    (q_ref[pool_sources == s] - q_router[pool_sources == s]).sum() / allowed
                ),
            }
            for s in sorted(set(pool_sources.tolist()))
        }
    return {
        "source": source,
        "evidence_status": "exploratory (motivated by M2 test results)",
        "data_scarcity": scarcity,
        "prediction_failure": discrimination,
        "calibration": calibration,
        "distribution_shift": shift,
        "objective_trade_off": {
            "router_policy": fit.router.labels[policy],
            "definition": "loss_share_of_pooled_slack = sum over the family's items of "
            "(q_ref - q_router) divided by the permitted pooled loss (1 - alpha) * sum q_ref; "
            "shares sum to 1 - surplus / permitted and can be negative or exceed 1",
            "per_family": slack,
        },
    }


def _certified_router_policy(fit: LabFit, config: M2Config) -> int:
    d = (
        fit.router.scores[:, fit.calib_pos]
        - config.alpha * fit.reference_scores[None, fit.calib_pos]
    )
    totals, _ = cluster_totals(d, fit.pool_clusters[fit.calib_pos])
    selected = learn_then_test(totals, config.delta).selected
    return 0 if selected is None else selected


def _certified_mu(fit: LabFit, config: M2Config) -> float | None:
    label = fit.router.labels[_certified_router_policy(fit, config)]
    return float(label.removeprefix("mu=")) if label.startswith("mu=") else None
