"""M2b: G1 decision rule, floor groups, certification engine and the suite pipeline."""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest

from nexus.evaluation.m2 import LabInputs, _json_safe, build_inputs, fit_lab, run_lab
from nexus.evaluation.m2b import (
    FLOOR_ALPHA,
    SMALL_GROUP,
    Constraint,
    all_families,
    cross_suite_duplicates,
    floor_groups,
    g1_decision,
    make_certifiable,
    reproduces_committed,
    run_suite,
)
from nexus.routing.calibration import learn_then_test_all
from tests.evaluation.test_m2 import CONFIG, synthetic


def _suite(point: float, low: float, high: float, p: float, verdict: str) -> dict[str, Any]:
    return {
        "point_delta_usd": point,
        "ci95_delta_usd": (low, high),
        "bootstrap_p_two_sided": p,
        "verdict": verdict,
    }


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (_suite(1, 0.5, 2, 0.001, "supported"), _suite(1, 0.1, 2, 0.04, "supported"), "PASS"),
        # Holm: the larger p must be <= 0.05 only after the smaller passed at 0.025.
        (
            _suite(1, 0.5, 2, 0.03, "supported"),
            _suite(1, 0.1, 2, 0.04, "supported"),
            "INCONCLUSIVE",
        ),
        (
            _suite(1, 0.5, 2, 0.001, "supported"),
            _suite(1, -0.1, 2, 0.06, "inconclusive"),
            "INCONCLUSIVE",
        ),
        (_suite(1, 0.5, 2, 0.001, "supported"), _suite(-1, -2, 0.1, 0.9, "not supported"), "FAIL"),
        (
            _suite(1, 0.5, 2, 0.001, "supported"),
            _suite(0.0, -0.1, 0.1, 1.0, "not supported"),
            "FAIL",
        ),
    ],
)
def test_g1_decision_rule(a: dict[str, Any], b: dict[str, Any], expected: str) -> None:
    assert g1_decision({"s1": a, "s2": b})["verdict"] == expected


def test_g1_holm_rejects_in_order_of_p() -> None:
    decision = g1_decision(
        {"s1": _suite(1, 0.5, 2, 0.04, "supported"), "s2": _suite(1, 0.5, 2, 0.02, "supported")}
    )
    assert decision["per_suite"]["s2"]["holm_rejected"]
    assert decision["per_suite"]["s1"]["holm_rejected"]
    assert decision["verdict"] == "PASS"


def test_floor_groups_merge_families_below_twenty_calib_items() -> None:
    sources = ("a",) * 25 + ("b",) * 19 + ("c",) * 3 + ("d",) * 20
    assert floor_groups(sources) == {"a": ["a"], SMALL_GROUP: ["b", "c"], "d": ["d"]}


def test_cross_suite_duplicates_flags_only_near_copies() -> None:
    other = np.eye(4, dtype=np.float32)
    target = np.array([[1, 0, 0, 0], [0.6, 0.8, 0, 0]], dtype=np.float32)
    flagged, best = cross_suite_duplicates(target, other, 0.9)
    assert flagged.tolist() == [True, False]
    assert best == pytest.approx([1.0, 0.8])


@pytest.fixture(scope="module")
def inputs() -> LabInputs:
    return build_inputs(*synthetic(n=1500, seed=3), CONFIG)


def test_pooled_certification_matches_m2_and_floors_are_never_looser(inputs: LabInputs) -> None:
    fit = fit_lab(inputs, CONFIG)
    families = all_families(inputs, fit)
    assert set(families) == {"router", "hull", "best_single", "rule", "always_reference"}
    sources = tuple(fit.pool_sources[i] for i in fit.calib_pos.tolist())
    groups = floor_groups(sources)
    pooled = make_certifiable(families["router"], fit, Constraint("p", CONFIG.alpha, None), groups)
    floors = make_certifiable(
        families["router"], fit, Constraint("f", CONFIG.alpha, FLOOR_ALPHA), groups
    )
    assert len(pooled.calib_statistics) == 1
    assert len(floors.calib_statistics) == 1 + len(groups)
    # The pooled statistic is shared, so the floor-constrained policy is at most as aggressive.
    np.testing.assert_array_equal(pooled.calib_statistics[0].sums, floors.calib_statistics[0].sums)
    # Group counts partition the calib items.
    total = sum(t.counts.sum() for t in floors.calib_statistics[1:])
    assert total == len(fit.calib_pos)
    pooled_index = learn_then_test_all(list(pooled.calib_statistics), CONFIG.delta).selected
    floor_index = learn_then_test_all(list(floors.calib_statistics), CONFIG.delta).selected
    assert (floor_index or 0) <= (pooled_index or 0)


def test_reproduction_check_compares_everything_but_the_new_p_value(inputs: LabInputs) -> None:
    results = run_lab(inputs, CONFIG).results
    committed = json.loads(json.dumps(_json_safe(results)))
    committed["e2"].pop("bootstrap_p_two_sided")
    assert reproduces_committed(results, committed) == []
    committed["e4"]["router"]["coverage_pool"] += 1e-12
    committed["e2"]["point_delta_usd"] += 1e-12
    assert reproduces_committed(results, committed) == ["e2", "e4", "e2.point_delta_usd"]


@pytest.fixture(scope="module")
def suite(inputs: LabInputs) -> dict[str, Any]:
    return run_suite(inputs, CONFIG, hle_source="src0").results


def test_suite_reproduces_primary_bootstrap_and_is_deterministic(
    inputs: LabInputs, suite: dict[str, Any]
) -> None:
    assert suite["pooled_bootstrap_matches_primary"]
    primary = run_lab(inputs, CONFIG).results["e2"]
    assert suite["primary_g1"]["point_delta_usd"] == primary["point_delta_usd"]
    assert 0 < suite["primary_g1"]["bootstrap_p_two_sided"] <= 1
    pooled = suite["pooled_constraint"]["comparisons"]["hull_minus_router"]
    assert pooled["ci95_delta_usd"] == primary["ci95_delta_usd"]


def test_floor_constraint_never_certifies_a_policy_violating_its_bounds(
    suite: dict[str, Any],
) -> None:
    for name, policy in suite["floors_constraint"]["policies"].items():
        if policy["certified"]:
            assert policy["calib_min_lower_bound"] >= 0, name


def test_suite_reports_every_preregistered_analysis(suite: dict[str, Any]) -> None:
    assert set(suite["pooled_constraint"]["comparisons"]) == {
        "hull_minus_router",
        "best_single_minus_router",
        "rule_minus_router",
        "always_reference_minus_router",
    }
    assert suite["fit"]["reference_model"] in {"cheap", "mid", "strong"}
    assert set(suite["cost_study"]["dev_metrics"]) == {"C0", "C1", "C2", "C3"}
    assert suite["sensitivity"]["robustness"] in {"insensitive", "sensitive"}
    assert any("m2_selected" in e["tags"] for e in suite["sensitivity"]["evaluated"])
    diagnosis = suite["hle_diagnosis"]
    for cause in ("data_scarcity", "prediction_failure", "calibration", "distribution_shift"):
        assert cause in diagnosis
