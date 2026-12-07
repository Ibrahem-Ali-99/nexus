"""The adopted-estimator branch of the M2b cost study re-runs E2 with the new estimator."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from nexus.evaluation import m2b
from nexus.evaluation.m2 import build_inputs, fit_lab
from tests.evaluation.test_m2 import CONFIG, synthetic


def test_adopted_estimator_reruns_e2_with_that_estimator(monkeypatch: pytest.MonkeyPatch) -> None:
    def force_c3(metrics: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return {"best_alternative": "C3", "adopted": "C3"}

    monkeypatch.setattr(m2b, "choose_estimator", force_c3)
    inputs = build_inputs(*synthetic(n=900, seed=5), CONFIG)
    fit = fit_lab(inputs, CONFIG)
    study = m2b.cost_study(inputs, fit, CONFIG)
    adopted = study["e2_with_adopted_estimator"]
    assert adopted["estimator"] == "C3"
    assert adopted["hull_minus_router"]["verdict"] in {"supported", "inconclusive", "not supported"}
    assert adopted["router"]["certified"] in {True, False}


def test_fit_lab_uses_the_supplied_cost_estimator_and_keeps_quality() -> None:
    inputs = build_inputs(*synthetic(n=900, seed=5), CONFIG)
    base = fit_lab(inputs, CONFIG)

    def doubled(predictor: Any, neighbours: Any, config: Any) -> Any:
        return 2 * predictor.predict(neighbours, config).cost

    other = fit_lab(inputs, CONFIG, cost_estimator=doubled)
    np.testing.assert_array_equal(other.predicted_cost, 2 * base.prediction.cost)
    np.testing.assert_array_equal(other.prediction.quality, base.prediction.quality)
    np.testing.assert_array_equal(other.families["hull"].costs, base.families["hull"].costs)
