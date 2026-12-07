from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.routing.policy import select_models

QUALITY = np.array([[0.2, 0.6, 0.9], [0.5, 0.5, 0.5]])
COST = np.array([[0.1, 0.5, 2.0], [0.3, 0.1, 0.2]])


def test_mu_zero_picks_cheapest_and_large_mu_picks_best_quality() -> None:
    assert select_models(QUALITY, COST, 0.0).tolist() == [0, 1]
    assert select_models(QUALITY, COST, 1e6).tolist() == [2, 1]  # row 2: tie in quality -> cheapest


def test_intermediate_mu_trades_quality_for_cost() -> None:
    # utilities at mu=2: [0.3, 0.7, -0.2] -> model 1
    assert select_models(QUALITY, COST, 2.0).tolist()[0] == 1


def test_exact_ties_go_to_lower_cost_then_lower_index() -> None:
    quality = np.array([[0.5, 0.5, 0.5]])
    cost = np.array([[0.2, 0.2, 0.2]])
    assert select_models(quality, cost, 1.0).tolist() == [0]


def test_eligibility_mask_is_respected() -> None:
    eligible = np.array([[True, True, False], [False, False, True]])
    assert select_models(QUALITY, COST, 1e6, eligible).tolist() == [1, 2]
    with pytest.raises(ValueError, match="no eligible"):
        select_models(QUALITY, COST, 1.0, np.zeros_like(eligible))


@pytest.mark.parametrize("mu", [-1.0, float("inf"), float("nan")])
def test_invalid_mu_is_rejected(mu: float) -> None:
    with pytest.raises(ValueError, match="mu"):
        select_models(QUALITY, COST, mu)


@settings(max_examples=60, deadline=None)
@given(seed=st.integers(0, 10_000))
def test_quality_and_cost_are_monotone_in_mu(seed: int) -> None:
    rng = np.random.default_rng(seed)
    quality = rng.random((30, 5))
    cost = rng.random((30, 5))
    rows = np.arange(30)
    previous_q, previous_c = -np.inf, -np.inf
    for mu in np.geomspace(1e-3, 1e3, 25):
        choice = select_models(quality, cost, float(mu))
        mean_q = quality[rows, choice].mean()
        mean_c = cost[rows, choice].mean()
        assert mean_q >= previous_q - 1e-12
        assert mean_c >= previous_c - 1e-12
        previous_q, previous_c = mean_q, mean_c
