"""End-to-end tests of the M2 lab on synthetic data: determinism, leakage, artefacts, sanity."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from nexus.evaluation.data import RoutingDataset
from nexus.evaluation.m2 import (
    LabInputs,
    M2Config,
    _json_safe,
    _verdict,
    build_inputs,
    run_lab,
    verify_against_manifest,
    write_artifacts,
)
from nexus.evaluation.splits import Split

CONFIG = M2Config(
    cluster_threshold=0.999,
    k_grid=(5, 15),
    temperature_grid=(0.05,),
    prior_grid=(1.0, 5.0),
    mu_count=200,
    bootstrap_resamples=300,
    e4_repeats=20,
)


def synthetic(n: int = 2400, seed: int = 0) -> tuple[RoutingDataset, np.ndarray]:
    """Two item types: the cheap model solves type A, only the strong model solves type B.

    The first 300 items come in exact-duplicate triples (clusters of size 3 whose members come
    from different sources); about 3 % of cost records are flagged invalid (cost 0).
    """
    rng = np.random.default_rng(seed)
    kind = rng.integers(0, 2, size=n)
    p_correct = np.where(kind[:, None] == 0, [[0.95, 0.7, 0.97]], [[0.05, 0.5, 0.95]])
    scores = (rng.random((n, 3)) < p_correct).astype(float)
    costs = np.tile([0.001, 0.01, 0.1], (n, 1)) * rng.uniform(0.8, 1.2, size=(n, 3))
    invalid = rng.random((n, 3)) < 0.03
    costs[invalid] = 0.0
    directions = np.eye(8)[kind] * 3.0
    embeddings = directions + rng.normal(size=(n, 8))
    embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)
    prompts = tuple(f"prompt {i // 3}" if i < 300 else f"prompt {i}" for i in range(n))
    dataset = RoutingDataset(
        name="synthetic",
        models=("cheap", "mid", "strong"),
        item_ids=tuple(f"i{i}" for i in range(n)),
        sources=tuple(f"src{i % 3}" for i in range(n)),
        prompts=prompts,
        scores=scores,
        costs=costs,
        prompt_tokens=np.ones((n, 3)),
        completion_tokens=np.ones((n, 3)),
        cost_imputed=np.zeros((n, 3), dtype=bool),
        cost_invalid=invalid,
    )
    return dataset, embeddings.astype(np.float32)


Raw = tuple[RoutingDataset, np.ndarray]


@pytest.fixture(scope="module")
def raw() -> Raw:
    return synthetic()


@pytest.fixture(scope="module")
def inputs(raw: Raw) -> LabInputs:
    return build_inputs(*raw, CONFIG)


@pytest.fixture(scope="module")
def baseline_result(inputs: LabInputs) -> dict[str, Any]:
    return run_lab(inputs, CONFIG).results


def _rerun_with_raw_rows_perturbed(raw: Raw, rows: np.ndarray, seed: int) -> dict[str, Any]:
    """Perturb labels and costs of ``rows`` in the *raw* data, before imputation and splitting."""
    rng = np.random.default_rng(seed)
    ds, embeddings = raw
    scores, costs = ds.scores.copy(), ds.costs.copy()
    scores[rows] = rng.integers(0, 2, size=scores[rows].shape)
    new_costs = rng.uniform(0.001, 5, size=costs[rows].shape)
    costs[rows] = np.where(ds.cost_invalid[rows], 0.0, new_costs)
    perturbed = replace(ds, scores=scores, costs=costs)
    return run_lab(build_inputs(perturbed, embeddings, CONFIG), CONFIG).results


def test_synthetic_fixture_has_multi_item_cross_source_clusters(inputs: LabInputs) -> None:
    clusters = inputs.assignment.clusters
    sizes = np.bincount(clusters)
    assert sizes.max() == 3
    big = int(np.argmax(sizes))
    assert len({inputs.dataset.sources[i] for i in np.flatnonzero(clusters == big)}) == 3
    assert inputs.dataset.cost_imputed.any()


def test_results_are_deterministic(inputs: LabInputs, baseline_result: dict[str, Any]) -> None:
    assert run_lab(inputs, CONFIG).results == baseline_result


def test_sealed_split_has_no_influence_even_through_imputation(
    raw: Raw, inputs: LabInputs, baseline_result: dict[str, Any]
) -> None:
    sealed = inputs.assignment.indices(Split.SEALED)
    assert sealed.size > 0
    assert _rerun_with_raw_rows_perturbed(raw, sealed, seed=1) == baseline_result


@pytest.mark.parametrize("split", [Split.TEST, Split.CALIB])
def test_evaluation_labels_do_not_leak_into_fitting_or_selection(
    raw: Raw, inputs: LabInputs, baseline_result: dict[str, Any], split: Split
) -> None:
    result = _rerun_with_raw_rows_perturbed(raw, inputs.assignment.indices(split), seed=2)
    for key in (
        "knn",
        "reference_model",
        "hull_vertices_dev",
        "pareto_frontier_dev",
        "cost_scale_reference_train_mean_usd",
    ):
        assert result[key] == baseline_result[key]
    if split is Split.TEST:  # certification uses calib only
        for family in ("router", "hull"):
            got, base = result["e2"][family], baseline_result["e2"][family]
            assert got["policy"] == base["policy"]
            assert got["calib_lower_bound"] == base["calib_lower_bound"]


def test_router_beats_hull_when_routing_signal_exists(baseline_result: dict[str, Any]) -> None:
    e2 = baseline_result["e2"]
    assert e2["router"]["certified"]
    assert e2["point_delta_usd"] > 0
    assert e2["ci95_delta_usd"][0] > 0
    assert e2["verdict"] == "supported"
    assert e2["router"]["test_qr"] >= 0.9


def test_e4_coverage_is_plausible_with_intervals(baseline_result: dict[str, Any]) -> None:
    for family in ("router", "hull"):
        e4 = baseline_result["e4"][family]
        low, high = e4["coverage_pool_ci95_clopper_pearson"]
        assert 0.0 <= low <= e4["coverage_pool"] <= high <= 1.0
        assert e4["repeats"] == CONFIG.e4_repeats
        assert e4["coverage_pool"] >= 0.8  # LTT at delta=0.05 on an easy problem
        assert 0 <= e4["uncertified_repeats"] <= CONFIG.e4_repeats


def test_artifacts_are_strict_json_and_complete(
    tmp_path: Path, inputs: LabInputs, baseline_result: dict[str, Any]
) -> None:
    lab = run_lab(inputs, CONFIG)
    out = tmp_path / "run"
    write_artifacts(out, config=CONFIG, inputs=inputs, result=lab, provenance={"run_id": "x"})
    assert sorted(p.name for p in out.iterdir()) == [
        "hyperparameters_dev.csv",
        "per_item_test.csv",
        "results.json",
        "run.json",
        "splits.csv",
    ]
    run = json.loads((out / "run.json").read_text(encoding="utf-8"))
    assert run["sealed_split"]["items"] == len(inputs.assignment.indices(Split.SEALED))
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert results["e2"]["verdict"] == baseline_result["e2"]["verdict"]
    for path in out.iterdir():  # LF on every platform, so recorded hashes match the bytes
        assert b"\r\n" not in path.read_bytes()
    splits_bytes = (out / "splits.csv").read_bytes()
    assert hashlib.sha256(splits_bytes).hexdigest() == run["splits_csv_sha256"]
    with pytest.raises(FileExistsError):
        write_artifacts(out, config=CONFIG, inputs=inputs, result=lab, provenance={})


def test_json_safe_maps_non_finite_and_rejects_unknown_types() -> None:
    converted = _json_safe({"a": float("-inf"), "b": (np.float64(1.5), np.int64(2))})
    assert converted == {"a": None, "b": [1.5, 2]}
    with pytest.raises(TypeError, match="unexpected type"):
        _json_safe({"a": object()})


def test_manifest_verification_detects_extra_missing_and_changed_files(tmp_path: Path) -> None:
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"files_sha256": {"a": "1", "b": "2"}}), encoding="utf-8")
    assert verify_against_manifest({"a": "1", "b": "2"}, manifest)
    for files in ({"a": "1"}, {"a": "1", "b": "2", "c": "3"}, {"a": "1", "b": "X"}):
        with pytest.raises(ValueError, match="does not match"):
            verify_against_manifest(files, manifest)


@pytest.mark.parametrize(
    ("point", "low", "high", "expected"),
    [
        (1.0, 0.5, 1.5, "supported"),
        (-1.0, -1.5, -0.5, "not supported"),
        (0.0, -0.1, 0.1, "not supported"),
        (-0.01, 0.01, 0.2, "not supported"),
        (0.1, -0.1, 0.3, "inconclusive"),
    ],
)
def test_verdict_rule(point: float, low: float, high: float, expected: str) -> None:
    assert _verdict(point, low, high) == expected
