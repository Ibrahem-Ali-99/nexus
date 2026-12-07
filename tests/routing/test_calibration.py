from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scipy import stats

from nexus.routing.calibration import (
    ClusterTotals,
    cluster_totals,
    learn_then_test,
    lower_confidence_bounds,
)


def test_cluster_totals_aggregates_by_cluster() -> None:
    values = np.array([[1.0, 2.0, 3.0, 4.0]])
    totals, labels = cluster_totals(values, np.array([7, 3, 7, 3]))
    assert labels.tolist() == [3, 7]
    assert totals.sums.tolist() == [[6.0, 4.0]]
    assert totals.counts.tolist() == [2.0, 2.0]
    assert totals.means().tolist() == [2.5]


def test_singleton_clusters_reduce_to_the_one_sample_t_bound() -> None:
    rng = np.random.default_rng(0)
    d = rng.normal(0.1, 1.0, size=40)
    totals, _ = cluster_totals(d[None, :], np.arange(40))
    expected = d.mean() - stats.t.ppf(0.95, 39) * d.std(ddof=1) / np.sqrt(40)
    assert lower_confidence_bounds(totals, 0.05)[0] == pytest.approx(expected)


def test_fewer_than_two_clusters_never_certifies() -> None:
    totals = ClusterTotals(sums=np.array([[5.0]]), counts=np.array([5.0]))
    assert learn_then_test(totals, 0.05).selected is None


def test_fixed_sequence_stops_at_first_failure() -> None:
    # policy means 0.5, 0.3, -0.5, 0.4 with tiny noise: the 4th must not be selected.
    clusters = np.arange(200)
    rng = np.random.default_rng(1)
    noise = rng.normal(0, 0.01, size=200)
    values = np.stack([0.5 + noise, 0.3 + noise, -0.5 + noise, 0.4 + noise])
    totals, _ = cluster_totals(values, clusters)
    result = learn_then_test(totals, 0.05)
    assert result.selected == 1
    assert np.isnan(result.lower_bounds[3])
    assert result.lower_bounds[2] < 0


def test_reference_failure_returns_none() -> None:
    values = np.full((2, 50), -0.1) + np.random.default_rng(2).normal(0, 0.01, (2, 50))
    totals, _ = cluster_totals(values, np.arange(50))
    assert learn_then_test(totals, 0.05).selected is None


def test_invalid_delta_is_rejected() -> None:
    totals = ClusterTotals(sums=np.zeros((1, 3)), counts=np.ones(3))
    with pytest.raises(ValueError, match="delta"):
        learn_then_test(totals, 0.0)


@settings(max_examples=40, deadline=None)
@given(seed=st.integers(0, 10_000), delta=st.floats(0.01, 0.2))
def test_bound_never_exceeds_the_mean(seed: int, delta: float) -> None:
    rng = np.random.default_rng(seed)
    values = rng.normal(size=(3, 60))
    totals, _ = cluster_totals(values, rng.integers(0, 15, size=60))
    assert np.all(lower_confidence_bounds(totals, delta) <= totals.means() + 1e-12)


@pytest.mark.slow
def test_false_certification_rate_is_near_delta_at_the_boundary() -> None:
    """At the H0 boundary (true mean 0) with clustered data, passes occur ~delta of the time."""
    rng = np.random.default_rng(42)
    passes = 0
    runs = 2000
    for _ in range(runs):
        cluster_effect = rng.normal(0, 0.5, size=80)
        sizes = rng.integers(1, 4, size=80)
        clusters = np.repeat(np.arange(80), sizes)
        d = cluster_effect[clusters] + rng.normal(0, 1, size=clusters.size)
        totals, _ = cluster_totals(d[None, :], clusters)
        passes += int(lower_confidence_bounds(totals, 0.05)[0] >= 0)
    rate = passes / runs
    assert rate < 0.075  # nominal 0.05; Monte Carlo SE ~0.005
