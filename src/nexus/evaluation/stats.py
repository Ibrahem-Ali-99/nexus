"""Resampling and interval helpers for the offline lab (EVALUATION_STRATEGY §1.3, §3)."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray
from scipy import stats

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]


def stratified_cluster_resample(cluster_strata: list[str], rng: np.random.Generator) -> IntArray:
    """Resample cluster positions with replacement independently within each stratum.

    ``cluster_strata[g]`` is the stratum of cluster position ``g``; the result is a vector of
    cluster positions with the same per-stratum counts as the original sample.
    """
    positions: dict[str, list[int]] = {}
    for position, stratum in enumerate(cluster_strata):
        positions.setdefault(stratum, []).append(position)
    draws = [
        rng.choice(np.array(members, dtype=np.intp), size=len(members), replace=True)
        for _, members in sorted(positions.items())
    ]
    return np.concatenate(draws) if draws else np.empty(0, dtype=np.intp)


def percentile_interval(samples: FloatArray, level: float = 0.95) -> tuple[float, float]:
    if samples.size == 0 or not np.all(np.isfinite(samples)):
        msg = "bootstrap samples must be non-empty and finite"
        raise ValueError(msg)
    tail = (1.0 - level) / 2.0
    low, high = np.quantile(samples, [tail, 1.0 - tail])
    return float(low), float(high)


def clopper_pearson(successes: int, trials: int, level: float = 0.95) -> tuple[float, float]:
    if trials <= 0 or not 0 <= successes <= trials:
        msg = "need 0 <= successes <= trials and trials > 0"
        raise ValueError(msg)
    tail = (1.0 - level) / 2.0
    low = 0.0 if successes == 0 else float(stats.beta.ppf(tail, successes, trials - successes + 1))
    high = (
        1.0
        if successes == trials
        else float(stats.beta.ppf(1 - tail, successes + 1, trials - successes))
    )
    return low, high


def expected_calibration_error(
    predicted: FloatArray, observed: FloatArray, bins: int = 10
) -> float:
    """Equal-width-bin ECE of predicted P(acceptable) against observed scores (pooled)."""
    flat_p = predicted.ravel()
    flat_o = observed.ravel()
    edges = np.linspace(0.0, 1.0, bins + 1)
    which = np.clip(np.digitize(flat_p, edges[1:-1]), 0, bins - 1)
    error = 0.0
    for b in range(bins):
        mask = which == b
        if mask.any():
            error += mask.mean() * abs(flat_p[mask].mean() - flat_o[mask].mean())
    return float(error)


def bootstrap_p_value(samples: FloatArray) -> float:
    """Two-sided percentile-bootstrap p-value for H0: statistic = 0 (M2b protocol §3).

    ``p = min(1, 2 * min((#{x <= 0} + 1) / (B + 1), (#{x >= 0} + 1) / (B + 1)))``.
    """
    if samples.size == 0 or not np.all(np.isfinite(samples)):
        msg = "bootstrap samples must be non-empty and finite"
        raise ValueError(msg)
    total = samples.size + 1
    below = (int(np.sum(samples <= 0)) + 1) / total
    above = (int(np.sum(samples >= 0)) + 1) / total
    return min(1.0, 2.0 * min(below, above))
