"""Cost-prediction study (M2b protocol §6): candidate estimators, dev metrics, diagnosis.

Every estimator is fitted on train only and returns predicted USD per (query, model). C0 is the
production estimator; an alternative is adopted only if it lowers dev normalised MAE by at least
``ADOPTION_IMPROVEMENT`` relative to C0.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy import stats

from nexus.routing.knn import KnnConfig, KnnPredictor, Neighbours, neighbour_weights

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]
IntArray = NDArray[np.intp]
ADOPTION_IMPROVEMENT = 0.10
ESTIMATORS = ("C0", "C1", "C2", "C3")


def _smooth(
    local: FloatArray, prior: FloatArray, effective_support: FloatArray, beta: float
) -> FloatArray:
    result: FloatArray = (effective_support[:, None] * local + beta * prior[None, :]) / (
        effective_support[:, None] + beta
    )
    return result


def leave_cluster_out_neighbours(
    embeddings: NDArray[np.float32], clusters: IntArray, k: int, block_size: int = 512
) -> Neighbours:
    """Neighbours of each index item among items of *other* clusters (same total order as kNN).

    Train items' own near-duplicates sit in their cluster, while dev/test items never have
    same-cluster neighbours in train (splits are by cluster); excluding the whole cluster makes
    train-side quantities comparable with dev/test ones.
    """
    e64 = np.ascontiguousarray(embeddings, dtype=np.float64)
    n = len(e64)
    k = min(k, n - int(np.max(np.bincount(np.unique(clusters, return_inverse=True)[1]))))
    if k < 1:
        msg = "no item has a neighbour outside its own cluster"
        raise ValueError(msg)
    similarity = np.empty((n, k))
    index = np.empty((n, k), dtype=np.intp)
    positions = np.arange(n)
    for start in range(0, n, block_size):
        block = e64[start : start + block_size] @ e64.T
        rows = slice(start, start + len(block))
        block[clusters[rows][:, None] == clusters[None, :]] = -np.inf
        order = np.lexsort((np.broadcast_to(positions, block.shape), -block), axis=1)[:, :k]
        index[rows] = order
        similarity[rows] = np.take_along_axis(block, order, axis=1)
    return Neighbours(similarity=similarity, index=index)


class CostEstimators:
    """C0-C3 sharing one train index and one neighbour structure per query set."""

    def __init__(
        self,
        predictor: KnnPredictor,
        train_embeddings: NDArray[np.float32],
        train_costs: FloatArray,
        config: KnnConfig,
        train_clusters: IntArray,
    ) -> None:
        if np.any(train_costs <= 0):
            msg = "train costs must be positive (impute invalid cells first)"
            raise ValueError(msg)
        self._predictor = predictor
        self._costs = train_costs
        self._log_costs = np.log(train_costs)
        self._config = config
        # C2 variance correction: per-model residual variance of log cost around the
        # leave-cluster-out smoothed kNN log-cost prediction on train (matches the dev setting,
        # where no neighbour shares the query's cluster).
        loo = leave_cluster_out_neighbours(train_embeddings, train_clusters, config.k)
        loo_config = KnnConfig(
            min(config.k, loo.index.shape[1]), config.temperature, config.prior_strength
        )
        residual = self._log_costs - self._log_mean(loo, loo_config)
        self.log_residual_variance: FloatArray = residual.var(axis=0)

    def _log_mean(self, neighbours: Neighbours, config: KnnConfig) -> FloatArray:
        weights, support = neighbour_weights(neighbours, config)
        index = neighbours.index[:, : config.k]
        local: FloatArray = np.einsum("qk,qkm->qm", weights, self._log_costs[index])
        return _smooth(local, self._log_costs.mean(axis=0), support, config.prior_strength)

    def predict(self, name: str, neighbours: Neighbours) -> FloatArray:
        config = self._config
        if name == "C0":
            return self._predictor.predict(neighbours, config).cost
        if name == "C1":
            return np.broadcast_to(
                self._costs.mean(axis=0), (len(neighbours.index), self._costs.shape[1])
            ).copy()
        if name == "C2":
            log_mean = self._log_mean(neighbours, config)
            predicted: FloatArray = np.exp(log_mean + self.log_residual_variance[None, :] / 2)
            return predicted
        if name == "C3":
            return self._weighted_median(neighbours)
        msg = f"unknown cost estimator {name}"
        raise ValueError(msg)

    def _weighted_median(self, neighbours: Neighbours) -> FloatArray:
        weights, _ = neighbour_weights(neighbours, self._config)
        values = self._costs[neighbours.index[:, : self._config.k]]  # (q, k, m)
        order = np.argsort(values, axis=1, kind="stable")
        sorted_values = np.take_along_axis(values, order, axis=1)
        sorted_weights = np.take_along_axis(
            np.broadcast_to(weights[:, :, None], values.shape), order, axis=1
        )
        cumulative = np.cumsum(sorted_weights, axis=1)
        position = np.argmax(cumulative >= 0.5 - 1e-12, axis=1)  # first index reaching half
        median: FloatArray = np.take_along_axis(sorted_values, position[:, None, :], axis=1)[
            :, 0, :
        ]
        return median


def _spearman(predicted: FloatArray, observed: FloatArray) -> float | None:
    if predicted.size < 3 or np.ptp(predicted) == 0 or np.ptp(observed) == 0:
        return None
    return float(stats.spearmanr(predicted, observed).statistic)


def estimator_metrics(
    predicted: FloatArray,
    observed: FloatArray,
    valid: BoolArray,
    reference_cost_scale: float,
    models: tuple[str, ...],
) -> dict[str, Any]:
    """Dev metrics over valid cells: normalised MAE (selection), MAPE, bias, Spearman."""
    error = np.abs(predicted - observed)
    per_model = {}
    for j, model in enumerate(models):
        cells = valid[:, j]
        per_model[model] = {
            "n": int(cells.sum()),
            "mape": float(np.mean(error[cells, j] / observed[cells, j])) if cells.any() else None,
            "bias_usd": float(predicted[cells, j].mean() - observed[cells, j].mean())
            if cells.any()
            else None,
            "spearman": _spearman(predicted[cells, j], observed[cells, j]),
        }
    return {
        "normalised_mae": float(error[valid].mean() / reference_cost_scale),
        "mape_pooled": float(np.mean(error[valid] / observed[valid])),
        "per_model": per_model,
    }


def choose_estimator(metrics: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Adopt the best alternative only if its normalised MAE is >= 10 % below C0's."""
    baseline = metrics["C0"]["normalised_mae"]
    best = min((n for n in metrics if n != "C0"), key=lambda n: (metrics[n]["normalised_mae"], n))
    improvement = 1.0 - metrics[best]["normalised_mae"] / baseline
    # Compared as MAE <= 0.9 * MAE_C0, so an exact 10 % improvement is not lost to round-off.
    adopted = (
        best if metrics[best]["normalised_mae"] <= (1 - ADOPTION_IMPROVEMENT) * baseline else "C0"
    )
    return {
        "best_alternative": best,
        "relative_mae_improvement_vs_c0": improvement,
        "threshold": ADOPTION_IMPROVEMENT,
        "adopted": adopted,
    }


def cost_diagnosis(
    costs: FloatArray,
    prompt_tokens: FloatArray,
    completion_tokens: FloatArray,
    valid: BoolArray,
    models: tuple[str, ...],
) -> dict[str, Any]:
    """Descriptive per-model cost structure on train (valid cells only)."""
    out = {}
    for j, model in enumerate(models):
        cells = valid[:, j]
        c = costs[cells, j]
        out[model] = {
            "n": int(cells.sum()),
            "mean_usd": float(c.mean()),
            "coefficient_of_variation": float(c.std() / c.mean()),
            "skewness": float(stats.skew(c)) if np.ptp(c) > 0 else 0.0,
            "univariate_r2_prompt_tokens": _r_squared(prompt_tokens[cells, j], c),
            "univariate_r2_completion_tokens": _r_squared(completion_tokens[cells, j], c),
        }
    return out


def _r_squared(x: FloatArray, y: FloatArray) -> float | None:
    if x.size < 3 or np.ptp(x) == 0 or np.ptp(y) == 0:
        return None
    return float(np.corrcoef(x, y)[0, 1] ** 2)


def small_cost_dominance(
    predicted: FloatArray, observed: FloatArray, valid: BoolArray, models: tuple[str, ...]
) -> dict[str, float | None]:
    """Per model: share of the summed absolute percentage error from the cheapest 10 % of cells."""
    out: dict[str, float | None] = {}
    for j, model in enumerate(models):
        cells = valid[:, j]
        if cells.sum() < 10:
            out[model] = None
            continue
        o, p = observed[cells, j], predicted[cells, j]
        ape = np.abs(p - o) / o
        cheap = o <= np.quantile(o, 0.10)
        out[model] = float(ape[cheap].sum() / ape.sum()) if ape.sum() > 0 else None
    return out
