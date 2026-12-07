"""M2b building blocks: masked totals, intersection-union LTT, rule router, p-value, cost study."""

from __future__ import annotations

import numpy as np
import pytest

from nexus.evaluation.baselines import rule_family
from nexus.evaluation.cost_study import (
    CostEstimators,
    choose_estimator,
    leave_cluster_out_neighbours,
)
from nexus.evaluation.hle import auc
from nexus.evaluation.stats import bootstrap_p_value
from nexus.routing.calibration import (
    cluster_totals,
    learn_then_test,
    learn_then_test_all,
    lower_confidence_bounds,
)
from nexus.routing.knn import KnnConfig, KnnPredictor


def test_masked_totals_give_the_same_bound_as_the_subset_alone() -> None:
    rng = np.random.default_rng(0)
    values = rng.normal(size=(3, 60))
    clusters = np.repeat(np.arange(20), 3)
    mask = np.zeros(60, dtype=bool)
    mask[:30] = True  # clusters 0..9 only
    masked, labels = cluster_totals(values, clusters, mask)
    subset, _ = cluster_totals(values[:, mask], clusters[mask])
    assert len(labels) == 20  # columns still cover every cluster
    np.testing.assert_allclose(
        lower_confidence_bounds(masked, 0.05), lower_confidence_bounds(subset, 0.05)
    )


def test_mask_must_align_with_items() -> None:
    with pytest.raises(ValueError, match="one entry per item"):
        cluster_totals(np.zeros((1, 3)), np.arange(3), np.ones(2, dtype=bool))


def test_intersection_union_equals_ltt_for_one_statistic_and_stops_at_any_failure() -> None:
    rng = np.random.default_rng(1)
    clusters = np.arange(40)
    good = rng.normal(1.0, 0.1, size=(4, 40))
    good[3] = -1.0
    totals, _ = cluster_totals(good, clusters)
    single = learn_then_test(totals, 0.05)
    combined = learn_then_test_all([totals], 0.05)
    assert single.selected == combined.selected == 2
    failing = good.copy()
    failing[1] = -1.0
    other, _ = cluster_totals(failing, clusters)
    assert learn_then_test_all([totals, other], 0.05).selected == 0
    with pytest.raises(ValueError, match="at least one"):
        learn_then_test_all([], 0.05)


def test_rule_family_picks_cheapest_qualifying_model_per_family() -> None:
    scores = np.array([[1.0, 0.0, 1.0], [1.0, 1.0, 0.0], [0.0, 1.0, 1.0]])
    costs = np.tile([10.0, 1.0, 2.0], (3, 1))
    family, chosen = rule_family(
        np.array([1.0, 0.5]),
        reference=0,
        item_families=("x", "y", "z"),
        dev_family_scores={"x": np.array([0.8, 0.7, 0.8]), "y": np.array([0.8, 0.3, 0.2])},
        dev_family_costs={"x": np.array([10.0, 1.0, 2.0]), "y": np.array([10.0, 1.0, 2.0])},
        models=("ref", "cheap", "mid"),
        scores=scores,
        costs=costs,
    )
    assert family.labels == ("reference", "a=1.00", "a=0.50")
    # x: at a=1 only ref and mid qualify -> mid; at a=0.5 cheap qualifies. y: only ref, then ref.
    # z is absent from dev -> reference.
    assert chosen.tolist() == [[0, 0, 0], [2, 0, 0], [1, 0, 0]]
    np.testing.assert_array_equal(family.costs[1], [2.0, 10.0, 10.0])
    with pytest.raises(ValueError, match="strictly decreasing"):
        rule_family(
            np.array([0.5, 1.0]),
            reference=0,
            item_families=("x", "y", "z"),
            dev_family_scores={},
            dev_family_costs={},
            models=("a", "b", "c"),
            scores=scores,
            costs=costs,
        )


def test_bootstrap_p_value() -> None:
    assert bootstrap_p_value(np.ones(1999)) == pytest.approx(2 / 2000)
    assert bootstrap_p_value(np.r_[np.ones(50), -np.ones(50)]) == 1.0
    assert bootstrap_p_value(np.zeros(10)) == 1.0
    with pytest.raises(ValueError, match="finite"):
        bootstrap_p_value(np.array([np.nan]))


def _index(n: int = 30, seed: int = 0) -> tuple[KnnPredictor, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    emb = rng.normal(size=(n, 4)).astype(np.float32)
    emb /= np.linalg.norm(emb, axis=1, keepdims=True)
    costs = rng.lognormal(mean=-4, sigma=0.5, size=(n, 2))
    return KnnPredictor(emb, rng.random((n, 2)), costs), emb, costs


def test_leave_cluster_out_neighbours_exclude_the_whole_cluster() -> None:
    _, emb, _ = _index()
    emb = np.concatenate([emb, emb[:5]])  # exact duplicates of items 0..4
    clusters = np.r_[np.arange(30), np.arange(5)]
    loo = leave_cluster_out_neighbours(emb, clusters, 5)
    assert loo.index.shape == (35, 5)
    assert not np.any(clusters[loo.index] == clusters[:, None])
    assert np.all(loo.similarity < 1.0 - 1e-9)  # duplicates are never each other's neighbour
    assert np.all(np.diff(loo.similarity, axis=1) <= 0)


def test_cost_estimators() -> None:
    predictor, emb, costs = _index()
    config = KnnConfig(k=5, temperature=0.05, prior_strength=1.0)
    estimators = CostEstimators(predictor, emb, costs, config, np.arange(30))
    neighbours = predictor.neighbours(emb[:3], 5)
    np.testing.assert_allclose(estimators.predict("C1", neighbours), np.tile(costs.mean(0), (3, 1)))
    np.testing.assert_array_equal(
        estimators.predict("C0", neighbours), predictor.predict(neighbours, config).cost
    )
    median = estimators.predict("C3", neighbours)
    for q in range(3):  # the weighted median is one of the neighbours' costs
        for m in range(2):
            assert median[q, m] in costs[neighbours.index[q, :5], m]
    assert np.all(estimators.predict("C2", neighbours) > 0)
    with pytest.raises(ValueError, match="unknown"):
        estimators.predict("C9", neighbours)
    with pytest.raises(ValueError, match="positive"):
        CostEstimators(predictor, emb, np.zeros_like(costs), config, np.arange(30))


def test_weighted_median_with_one_dominant_neighbour() -> None:
    emb = np.array([[1, 0], [0.99, 0.141], [0, 1]], dtype=np.float32)
    costs = np.array([[1.0], [2.0], [3.0]])
    predictor = KnnPredictor(emb, np.zeros((3, 1)), costs)
    config = KnnConfig(k=3, temperature=0.01, prior_strength=0.0)
    estimators = CostEstimators(predictor, emb, costs, config, np.arange(3))
    neighbours = predictor.neighbours(emb[[0]], 3)
    assert estimators.predict("C3", neighbours)[0, 0] == 1.0


@pytest.mark.parametrize(
    ("maes", "adopted"),
    [
        ({"C0": 1.0, "C1": 0.95, "C2": 0.91, "C3": 2.0}, "C0"),
        ({"C0": 1.0, "C1": 0.9, "C2": 0.95, "C3": 2.0}, "C1"),
    ],
)
def test_adoption_requires_ten_percent(maes: dict[str, float], adopted: str) -> None:
    metrics = {name: {"normalised_mae": value} for name, value in maes.items()}
    assert choose_estimator(metrics)["adopted"] == adopted


def test_auc() -> None:
    labels = np.array([True, True, False, False])
    assert auc(np.array([0.9, 0.8, 0.2, 0.1]), labels) == 1.0
    assert auc(np.array([0.1, 0.2, 0.8, 0.9]), labels) == 0.0
    assert auc(np.array([0.5, 0.5, 0.5, 0.5]), labels) == 0.5
    assert auc(np.array([0.1, 0.2]), np.array([True, True])) is None
