"""End-to-end tests of the M2 lab on synthetic data: determinism, leakage and a sanity signal."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from nexus.evaluation.data import RoutingDataset
from nexus.evaluation.m2 import LabInputs, M2Config, _verdict, build_inputs, run_lab
from nexus.evaluation.splits import Split

CONFIG = M2Config(
    cluster_threshold=0.999,
    k_grid=(5, 15),
    temperature_grid=(0.05,),
    prior_grid=(1.0, 5.0),
    mu_count=15,
    bootstrap_resamples=60,
    e4_repeats=12,
)


def synthetic(n: int = 1200, seed: int = 0) -> tuple[RoutingDataset, np.ndarray]:
    """Two item types: the cheap model solves type A, only the strong model solves type B."""
    rng = np.random.default_rng(seed)
    kind = rng.integers(0, 2, size=n)
    p_correct = np.where(kind[:, None] == 0, [[0.95, 0.7, 0.97]], [[0.05, 0.5, 0.95]])
    scores = (rng.random((n, 3)) < p_correct).astype(float)
    costs = np.tile([0.001, 0.01, 0.1], (n, 1)) * rng.uniform(0.8, 1.2, size=(n, 3))
    directions = np.eye(8)[kind] * 3.0
    embeddings = directions + rng.normal(size=(n, 8))
    embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)
    dataset = RoutingDataset(
        name="synthetic",
        models=("cheap", "mid", "strong"),
        item_ids=tuple(f"i{i}" for i in range(n)),
        sources=tuple(f"src{i % 3}" for i in range(n)),
        prompts=tuple(f"prompt {i}" for i in range(n)),
        scores=scores,
        costs=costs,
        prompt_tokens=np.ones((n, 3)),
        completion_tokens=np.ones((n, 3)),
        cost_imputed=np.zeros((n, 3), dtype=bool),
    )
    return dataset, embeddings.astype(np.float32)


@pytest.fixture(scope="module")
def inputs() -> LabInputs:
    dataset, embeddings = synthetic()
    return build_inputs(dataset, embeddings, CONFIG)


@pytest.fixture(scope="module")
def baseline_result(inputs: LabInputs) -> dict[str, object]:
    return run_lab(inputs, CONFIG).results


def _with_rows_perturbed(inputs: LabInputs, rows: np.ndarray, seed: int) -> LabInputs:
    rng = np.random.default_rng(seed)
    ds = inputs.dataset
    scores, costs = ds.scores.copy(), ds.costs.copy()
    scores[rows] = rng.integers(0, 2, size=scores[rows].shape)
    costs[rows] = rng.uniform(0, 5, size=costs[rows].shape)
    return replace(inputs, dataset=replace(ds, scores=scores, costs=costs))


def test_results_are_deterministic(inputs: LabInputs, baseline_result: dict[str, object]) -> None:
    assert run_lab(inputs, CONFIG).results == baseline_result


def test_sealed_split_has_no_influence(
    inputs: LabInputs, baseline_result: dict[str, object]
) -> None:
    sealed = inputs.assignment.indices(Split.SEALED)
    assert sealed.size > 0
    perturbed = _with_rows_perturbed(inputs, sealed, seed=1)
    assert run_lab(perturbed, CONFIG).results == baseline_result


def test_test_labels_do_not_leak_into_fitting_or_selection(
    inputs: LabInputs, baseline_result: dict[str, object]
) -> None:
    perturbed = _with_rows_perturbed(inputs, inputs.assignment.indices(Split.TEST), seed=2)
    lab = run_lab(perturbed, CONFIG)
    result = lab.results
    for key in (
        "knn",
        "reference_model",
        "hull_vertices_dev",
        "cost_scale_reference_train_mean_usd",
    ):
        assert result[key] == baseline_result[key]
    e2, base_e2 = result["e2"], baseline_result["e2"]
    assert isinstance(e2, dict)
    assert isinstance(base_e2, dict)
    for family in ("router", "hull"):  # certification uses calib only
        assert e2[family]["policy"] == base_e2[family]["policy"]
        assert e2[family]["calib_lower_bound"] == base_e2[family]["calib_lower_bound"]


def test_router_beats_hull_when_routing_signal_exists(baseline_result: dict[str, object]) -> None:
    e2 = baseline_result["e2"]
    assert isinstance(e2, dict)
    assert e2["router"]["certified"]
    assert e2["point_delta_usd"] > 0
    assert e2["ci95_delta_usd"][0] > 0
    assert e2["verdict"] == "supported"
    assert e2["router"]["test_qr"] >= 0.9


def test_e4_reports_coverage_with_intervals(baseline_result: dict[str, object]) -> None:
    e4 = baseline_result["e4"]
    assert isinstance(e4, dict)
    for family in ("router", "hull"):
        low, high = e4[family]["coverage_ci95_clopper_pearson"]
        assert 0.0 <= low <= e4[family]["coverage"] <= high <= 1.0
        assert e4[family]["repeats"] == CONFIG.e4_repeats


@pytest.mark.parametrize(
    ("point", "low", "high", "expected"),
    [
        (1.0, 0.5, 1.5, "supported"),
        (-1.0, -1.5, -0.5, "not supported"),
        (0.0, -0.1, 0.1, "not supported"),
        (0.1, -0.1, 0.3, "inconclusive"),
    ],
)
def test_verdict_rule(point: float, low: float, high: float, expected: str) -> None:
    assert _verdict(point, low, high) == expected
