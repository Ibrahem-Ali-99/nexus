from __future__ import annotations

from collections import Counter

import numpy as np
import pytest

from nexus.evaluation.stats import (
    clopper_pearson,
    expected_calibration_error,
    percentile_interval,
    stratified_cluster_resample,
)


def test_stratified_resample_preserves_stratum_counts_and_membership() -> None:
    strata = ["a", "a", "a", "b", "b", "c"]
    rng = np.random.default_rng(0)
    for _ in range(20):
        draw = stratified_cluster_resample(strata, rng)
        assert Counter(strata[i] for i in draw.tolist()) == Counter(strata)


def test_stratified_resample_is_seed_deterministic() -> None:
    strata = [f"s{i % 3}" for i in range(30)]
    a = stratified_cluster_resample(strata, np.random.default_rng(5))
    b = stratified_cluster_resample(strata, np.random.default_rng(5))
    np.testing.assert_array_equal(a, b)


def test_percentile_interval() -> None:
    assert percentile_interval(np.arange(101, dtype=float)) == pytest.approx((2.5, 97.5))
    with pytest.raises(ValueError, match="finite"):
        percentile_interval(np.array([1.0, np.nan]))


def test_clopper_pearson_known_values_and_edges() -> None:
    low, high = clopper_pearson(190, 200)
    assert low == pytest.approx(0.9100, abs=5e-4)  # reference: R binom.test(190, 200)
    assert high == pytest.approx(0.9757, abs=5e-4)
    assert clopper_pearson(0, 10)[0] == 0.0
    assert clopper_pearson(10, 10)[1] == 1.0
    with pytest.raises(ValueError, match="successes"):
        clopper_pearson(3, 2)


def test_expected_calibration_error() -> None:
    predicted = np.array([0.05, 0.05, 0.95, 0.95])
    assert expected_calibration_error(predicted, np.array([0.0, 0.0, 1.0, 1.0])) == pytest.approx(
        0.05
    )
    assert expected_calibration_error(predicted, np.array([1.0, 1.0, 0.0, 0.0])) == pytest.approx(
        0.95
    )
