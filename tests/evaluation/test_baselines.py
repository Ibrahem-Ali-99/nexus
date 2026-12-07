from __future__ import annotations

from itertools import pairwise

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.evaluation.baselines import (
    hull_mixture_family,
    pareto_frontier,
    router_family,
    single_model_family,
    upper_hull_vertices,
)

MODELS = ("cheap", "mid", "interior", "best", "dominated")


def test_upper_hull_drops_interior_and_dominated_points() -> None:
    costs = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    scores = np.array([0.2, 0.7, 0.75, 0.9, 0.5])
    # interior (3, 0.75) lies below chord mid(2,0.7)->best(4,0.9) at 0.8; dominated costs more.
    assert upper_hull_vertices(costs, scores) == [3, 1, 0]


def test_upper_hull_single_best_and_cheapest_model() -> None:
    assert upper_hull_vertices(np.array([1.0, 2.0]), np.array([0.9, 0.5])) == [0]


@settings(max_examples=80, deadline=None)
@given(st.lists(st.tuples(st.floats(0.01, 10), st.floats(0, 1)), min_size=1, max_size=12))
def test_upper_hull_is_concave_monotone_and_spans_cheapest_to_best(
    points: list[tuple[float, float]],
) -> None:
    costs = np.array([p[0] for p in points])
    scores = np.array([p[1] for p in points])
    hull = upper_hull_vertices(costs, scores)
    assert scores[hull[0]] == scores.max()
    assert costs[hull[-1]] == costs.min()
    ascending = hull[::-1]
    assert all(costs[a] < costs[b] and scores[a] < scores[b] for a, b in pairwise(ascending))
    slopes = [(scores[b] - scores[a]) / (costs[b] - costs[a]) for a, b in pairwise(ascending)]
    assert all(s1 > s2 - 1e-9 for s1, s2 in pairwise(slopes))
    for m in range(len(points)):  # every model lies on or below the hull's piecewise line
        assert scores[m] <= np.interp(costs[m], costs[ascending], scores[ascending]) + 1e-9


def test_hull_mixture_family_is_ordered_with_exact_expected_values() -> None:
    scores = np.array([[1.0, 0.0, 0.5], [0.0, 1.0, 0.5]])
    costs = np.array([[10.0, 1.0, 5.0], [10.0, 1.0, 5.0]])
    family = hull_mixture_family([0, 2, 1], ("a", "b", "c"), scores, costs, step=0.5)
    assert family.labels == (
        "1.00*a+0.00*c",
        "0.50*a+0.50*c",
        "1.00*c+0.00*b",
        "0.50*c+0.50*b",
        "1.00*b",
    )
    np.testing.assert_allclose(family.scores[1], [0.75, 0.25])
    np.testing.assert_allclose(family.costs[:, 0], [10.0, 7.5, 5.0, 3.0, 1.0])
    with pytest.raises(ValueError, match="divide"):
        hull_mixture_family([0, 1], ("a", "b", "c"), scores, costs, step=0.3)


def test_single_model_family_and_router_family() -> None:
    scores = np.array([[1.0, 0.0], [0.0, 1.0]])
    costs = np.array([[2.0, 1.0], [2.0, 1.0]])
    single = single_model_family("best_single", [0, 1], ("a", "b"), scores, costs)
    np.testing.assert_allclose(single.scores, [[1.0, 0.0], [0.0, 1.0]])
    q_hat = np.array([[0.9, 0.1], [0.2, 0.8]])
    c_hat = np.array([[1.0, 0.5], [1.0, 0.5]])
    family, chosen = router_family(
        np.array([100.0, 0.0001]),
        reference=0,
        predicted_quality=q_hat,
        normalised_predicted_cost=c_hat,
        scores=scores,
        costs=costs,
    )
    assert family.labels[0] == "reference"
    assert chosen.tolist() == [[0, 0], [0, 1], [1, 1]]
    np.testing.assert_allclose(family.scores[1], [1.0, 1.0])
    with pytest.raises(ValueError, match="decreasing"):
        router_family(
            np.array([1.0, 2.0]),
            reference=0,
            predicted_quality=q_hat,
            normalised_predicted_cost=c_hat,
            scores=scores,
            costs=costs,
        )


def test_pareto_frontier_keeps_interior_but_not_dominated_models() -> None:
    costs = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    scores = np.array([0.2, 0.7, 0.75, 0.9, 0.5])
    assert pareto_frontier(costs, scores) == [3, 2, 1, 0]
