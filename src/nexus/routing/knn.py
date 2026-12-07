"""kNN quality and cost predictor (ROUTING_ENGINE_DESIGN §3B). Pure numpy, no I/O."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]


@dataclass(frozen=True)
class KnnConfig:
    k: int
    temperature: float
    prior_strength: float

    def __post_init__(self) -> None:
        if self.k < 1 or self.temperature <= 0 or self.prior_strength < 0:
            msg = f"invalid kNN configuration {self}"
            raise ValueError(msg)


@dataclass(frozen=True)
class Neighbours:
    """Top-``k`` neighbours per query, sorted by descending cosine similarity."""

    similarity: FloatArray  # (queries, k)
    index: IntArray  # (queries, k), rows of the index


@dataclass(frozen=True)
class KnnPrediction:
    quality: FloatArray  # (queries, models), predicted P(acceptable)
    cost: FloatArray  # (queries, models), predicted cost per request
    effective_support: FloatArray  # (queries,), n_eff = (sum w)^2 / sum w^2


def neighbour_weights(neighbours: Neighbours, config: KnnConfig) -> tuple[FloatArray, FloatArray]:
    """Normalised weights ``exp(cos / T)`` over the first ``k`` neighbours, and n_eff per query."""
    similarity = neighbours.similarity[:, : config.k]
    # Subtracting the row maximum leaves normalised weights and n_eff unchanged.
    logits = (similarity - similarity[:, :1]) / config.temperature
    weights = np.exp(logits)
    weight_sum = weights.sum(axis=1)
    effective_support: FloatArray = weight_sum**2 / (weights**2).sum(axis=1)
    normalised: FloatArray = weights / weight_sum[:, None]
    return normalised, effective_support


class KnnPredictor:
    """Similarity-weighted, prior-smoothed neighbour means.

    For each model ``m``: ``q_hat = (n_eff * s_w + beta * s_prior) / (n_eff + beta)``, where
    ``s_w`` is the neighbour mean weighted by ``w = exp(cos / T)``, ``s_prior`` the model's mean
    over the whole index and ``n_eff`` the effective sample size of the weights. Cost uses the
    same estimator on recorded per-request cost.
    """

    def __init__(
        self,
        embeddings: NDArray[np.float32],
        scores: FloatArray,
        costs: FloatArray,
    ) -> None:
        if (
            embeddings.ndim != 2
            or scores.shape != costs.shape
            or scores.shape[0] != len(embeddings)
        ):
            msg = "index embeddings, scores and costs must align on the item axis"
            raise ValueError(msg)
        if len(embeddings) == 0:
            msg = "the kNN index must not be empty"
            raise ValueError(msg)
        self._embeddings64 = np.ascontiguousarray(embeddings, dtype=np.float64)
        self._scores = scores
        self._costs = costs
        self.prior_quality: FloatArray = scores.mean(axis=0)
        self.prior_cost: FloatArray = costs.mean(axis=0)

    @property
    def size(self) -> int:
        return len(self._embeddings64)

    def neighbours(
        self, queries: NDArray[np.float32], k: int, block_size: int = 1024
    ) -> Neighbours:
        k = min(k, self.size)
        similarity = np.empty((len(queries), k), dtype=np.float64)
        index = np.empty((len(queries), k), dtype=np.intp)
        positions = np.broadcast_to(
            np.arange(self.size), (min(block_size, len(queries)), self.size)
        )
        for start in range(0, len(queries), block_size):
            block = queries[start : start + block_size].astype(np.float64) @ self._embeddings64.T
            # Total order (similarity desc, then index asc) over the whole index: neighbours at the
            # k boundary never depend on partition algorithms, numpy version or CPU SIMD kernels.
            order = np.lexsort((positions[: len(block)], -block), axis=1)[:, :k]
            index[start : start + len(block)] = order
            similarity[start : start + len(block)] = np.take_along_axis(block, order, axis=1)
        return Neighbours(similarity=similarity, index=index)

    def predict(self, neighbours: Neighbours, config: KnnConfig) -> KnnPrediction:
        if config.k > neighbours.index.shape[1] and neighbours.index.shape[1] < self.size:
            msg = f"neighbours hold {neighbours.index.shape[1]} < k={config.k} entries"
            raise ValueError(msg)
        index = neighbours.index[:, : config.k]
        normalised, effective_support = neighbour_weights(neighbours, config)
        beta = config.prior_strength

        def smoothed(values: FloatArray, prior: FloatArray) -> FloatArray:
            local: FloatArray = np.einsum("qk,qkm->qm", normalised, values[index])
            result: FloatArray = (effective_support[:, None] * local + beta * prior[None, :]) / (
                effective_support[:, None] + beta
            )
            return result

        return KnnPrediction(
            quality=smoothed(self._scores, self.prior_quality),
            cost=smoothed(self._costs, self.prior_cost),
            effective_support=effective_support,
        )
