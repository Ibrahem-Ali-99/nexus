from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.routing.knn import KnnConfig, KnnPredictor


def unit(vectors: list[list[float]]) -> np.ndarray:
    array = np.array(vectors, dtype=np.float32)
    return array / np.linalg.norm(array, axis=1, keepdims=True)


INDEX = unit([[1, 0], [0.8, 0.6], [0, 1]])
SCORES = np.array([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
COSTS = np.array([[1.0, 4.0], [3.0, 4.0], [1.0, 8.0]])


def test_neighbours_are_sorted_and_deterministic() -> None:
    predictor = KnnPredictor(INDEX, SCORES, COSTS)
    neighbours = predictor.neighbours(unit([[1, 0.1]]), k=2)
    assert neighbours.index.tolist() == [[0, 1]]
    assert neighbours.similarity[0, 0] >= neighbours.similarity[0, 1]


def test_prediction_matches_hand_computation() -> None:
    predictor = KnnPredictor(INDEX, SCORES, COSTS)
    query = unit([[1, 0]])
    config = KnnConfig(k=2, temperature=0.1, prior_strength=1.0)
    prediction = predictor.predict(predictor.neighbours(query, 2), config)
    weights = np.exp(np.array([1.0, 0.8]) / 0.1)
    p = weights / weights.sum()
    n_eff = weights.sum() ** 2 / (weights**2).sum()
    prior_q = SCORES.mean(axis=0)
    expected_q0 = (n_eff * 1.0 + 1.0 * prior_q[0]) / (n_eff + 1.0)
    expected_c0 = (n_eff * (p[0] * 1 + p[1] * 3) + COSTS[:, 0].mean()) / (n_eff + 1.0)
    assert prediction.effective_support[0] == pytest.approx(n_eff)
    assert prediction.quality[0, 0] == pytest.approx(expected_q0)
    assert prediction.cost[0, 0] == pytest.approx(expected_c0)


def test_prior_strength_limits() -> None:
    predictor = KnnPredictor(INDEX, SCORES, COSTS)
    neighbours = predictor.neighbours(unit([[0, 1]]), k=1)
    no_prior = predictor.predict(neighbours, KnnConfig(k=1, temperature=0.05, prior_strength=0))
    np.testing.assert_allclose(no_prior.quality[0], SCORES[2])
    strong = predictor.predict(neighbours, KnnConfig(k=1, temperature=0.05, prior_strength=1e9))
    np.testing.assert_allclose(strong.quality[0], SCORES.mean(axis=0), atol=1e-6)


@settings(max_examples=50, deadline=None)
@given(
    seed=st.integers(0, 10_000),
    k=st.integers(1, 12),
    temperature=st.floats(0.01, 1.0),
    beta=st.floats(0.0, 50.0),
)
def test_predictions_stay_in_label_range_and_support_bounded_by_k(
    seed: int, k: int, temperature: float, beta: float
) -> None:
    rng = np.random.default_rng(seed)
    index = unit(rng.normal(size=(20, 3)).tolist())
    scores = rng.integers(0, 2, size=(20, 4)).astype(float)
    costs = rng.uniform(0.001, 1.0, size=(20, 4))
    predictor = KnnPredictor(index, scores, costs)
    queries = unit(rng.normal(size=(5, 3)).tolist())
    prediction = predictor.predict(
        predictor.neighbours(queries, k), KnnConfig(k, temperature, beta)
    )
    assert np.all((prediction.quality >= -1e-12) & (prediction.quality <= 1 + 1e-12))
    assert np.all(prediction.cost >= costs.min() - 1e-12)
    assert np.all(prediction.cost <= costs.max() + 1e-12)
    assert np.all(
        (prediction.effective_support >= 1 - 1e-9) & (prediction.effective_support <= k + 1e-9)
    )


def test_neighbour_block_size_does_not_change_results() -> None:
    rng = np.random.default_rng(3)
    index = unit(rng.normal(size=(50, 4)).tolist())
    predictor = KnnPredictor(index, rng.random((50, 2)), rng.random((50, 2)))
    queries = unit(rng.normal(size=(17, 4)).tolist())
    a = predictor.neighbours(queries, 5, block_size=4)
    b = predictor.neighbours(queries, 5, block_size=100)
    np.testing.assert_array_equal(a.index, b.index)


def test_invalid_inputs_are_rejected() -> None:
    with pytest.raises(ValueError, match="invalid kNN"):
        KnnConfig(k=0, temperature=0.1, prior_strength=1)
    with pytest.raises(ValueError, match="align"):
        KnnPredictor(INDEX, SCORES[:2], COSTS[:2])
    with pytest.raises(ValueError, match="empty"):
        KnnPredictor(INDEX[:0], SCORES[:0], COSTS[:0])
    predictor = KnnPredictor(INDEX, SCORES, COSTS)
    with pytest.raises(ValueError, match="neighbours hold"):
        predictor.predict(predictor.neighbours(INDEX, 1), KnnConfig(2, 0.1, 1))


def test_ties_at_the_k_boundary_resolve_to_lowest_index_and_prefixes_agree() -> None:
    # Rows 1..6 are exact duplicates: which of them enters the top 3 must be deterministic.
    base = [[1.0, 0.0]] + [[0.6, 0.8]] * 6 + [[0.0, 1.0]]
    predictor = KnnPredictor(unit(base), np.zeros((8, 1)), np.ones((8, 1)))
    query = unit([[0.6, 0.8]])
    top3 = predictor.neighbours(query, 3)
    assert top3.index.tolist() == [[1, 2, 3]]
    top8 = predictor.neighbours(query, 8)
    np.testing.assert_array_equal(top8.index[:, :3], top3.index)
    np.testing.assert_array_equal(top8.similarity[:, :3], top3.similarity)
