"""Learn-then-Test certification of an ordered policy family (ROUTING_ENGINE_DESIGN §2.3).

The constraint mean_i(q_pi,i - alpha * q_ref,i) >= 0 is tested one-sidedly at level delta with a
cluster-robust t lower bound, in fixed sequence from the most to the least conservative policy.
Inputs are per-cluster totals, so a cluster bootstrap only needs to re-index columns.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from scipy import stats

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]


@dataclass(frozen=True)
class ClusterTotals:
    """Per-cluster sums of a per-item statistic for each policy, and cluster sizes."""

    sums: FloatArray  # (policies, clusters)
    counts: FloatArray  # (clusters,)

    def take(self, columns: IntArray) -> ClusterTotals:
        return ClusterTotals(sums=self.sums[:, columns], counts=self.counts[columns])

    def means(self) -> FloatArray:
        return self.sums.sum(axis=1) / self.counts.sum()


def cluster_totals(
    values: FloatArray, clusters: IntArray, mask: NDArray[np.bool_] | None = None
) -> tuple[ClusterTotals, IntArray]:
    """Aggregate ``values`` (policies, items) by ``clusters``; returns totals and cluster labels.

    With ``mask``, only masked items contribute to sums and counts, while the columns still
    cover every cluster in ``clusters`` (a subset statistic aligned with the pooled one).
    """
    labels, inverse = np.unique(clusters, return_inverse=True)
    if mask is not None:
        if mask.shape != clusters.shape:
            msg = "mask must have one entry per item"
            raise ValueError(msg)
        values = values * mask[None, :]
    sums = np.zeros((values.shape[0], len(labels)))
    np.add.at(sums.T, inverse, values.T)
    weights = None if mask is None else mask.astype(np.float64)
    counts = np.bincount(inverse, weights=weights, minlength=len(labels)).astype(np.float64)
    return ClusterTotals(sums=sums, counts=counts), labels.astype(np.intp)


def lower_confidence_bounds(totals: ClusterTotals, delta: float) -> FloatArray:
    """One-sided (1 - delta) cluster-robust t lower bound of each policy's per-item mean.

    Only clusters with at least one item count towards G, so a statistic restricted to a subset
    of items (a task family) can share the column layout of the pooled totals.
    """
    n_clusters = int(np.count_nonzero(totals.counts))
    if n_clusters < 2:
        return np.full(totals.sums.shape[0], -np.inf)
    n_items = totals.counts.sum()
    mean = totals.sums.sum(axis=1) / n_items
    residual = totals.sums - mean[:, None] * totals.counts[None, :]
    variance = n_clusters / (n_clusters - 1) * (residual**2).sum(axis=1) / n_items**2
    critical = float(stats.t.ppf(1.0 - delta, df=n_clusters - 1))
    bounds: FloatArray = mean - critical * np.sqrt(variance)
    return bounds


@dataclass(frozen=True)
class LttResult:
    """``selected`` is the last policy that passed, or None if policy 0 (the reference) failed."""

    selected: int | None
    lower_bounds: FloatArray  # NaN for policies not tested (after the first failure)


def learn_then_test(totals: ClusterTotals, delta: float) -> LttResult:
    """Fixed-sequence testing over policies ordered from most to least conservative."""
    return learn_then_test_all([totals], delta)


def learn_then_test_all(statistics: list[ClusterTotals], delta: float) -> LttResult:
    """Fixed-sequence intersection-union test: a policy passes iff every statistic's bound >= 0.

    Each statistic (e.g. the pooled constraint and one per-family floor) is tested at level
    delta; requiring all of them is an intersection-union test, valid at level delta without a
    multiplicity correction. ``lower_bounds`` reports the minimum bound over the statistics.
    """
    if not 0.0 < delta < 1.0:
        msg = "delta must lie in (0, 1)"
        raise ValueError(msg)
    if not statistics:
        msg = "at least one statistic is required"
        raise ValueError(msg)
    bounds = np.min(np.stack([lower_confidence_bounds(t, delta) for t in statistics]), axis=0)
    failed = np.flatnonzero(bounds < 0)
    stop = int(failed[0]) if failed.size else len(bounds)
    tested = np.full_like(bounds, np.nan)
    tested[: stop + 1] = bounds[: stop + 1]
    return LttResult(selected=stop - 1 if stop > 0 else None, lower_bounds=tested)
