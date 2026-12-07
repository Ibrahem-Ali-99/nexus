"""Policy families evaluated per item (ROUTING_ENGINE_DESIGN §7).

A *family* is an ordered list of policies, most to least conservative, with element 0 the
reference policy, as Learn-then-Test requires. For every policy we store the per-item realised
(or, for randomised mixtures, analytically expected) score and cost.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise

import numpy as np
from numpy.typing import NDArray

from nexus.routing.policy import select_models

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]


@dataclass(frozen=True)
class PolicyFamily:
    name: str
    labels: tuple[str, ...]  # human-readable description per policy
    scores: FloatArray  # (policies, items)
    costs: FloatArray  # (policies, items)

    def __post_init__(self) -> None:
        if self.scores.shape != self.costs.shape or self.scores.shape[0] != len(self.labels):
            msg = f"family {self.name}: labels, scores and costs are misaligned"
            raise ValueError(msg)

    def columns(self, items: IntArray) -> PolicyFamily:
        return PolicyFamily(self.name, self.labels, self.scores[:, items], self.costs[:, items])


def pareto_frontier(mean_costs: FloatArray, mean_scores: FloatArray) -> list[int]:
    """Non-dominated models (no other model is at most as costly and strictly better).

    Returned in descending cost order (best-scoring model first). Ties in cost keep the higher
    score, ties in score keep the lower cost.
    """
    order = sorted(range(len(mean_costs)), key=lambda m: (mean_costs[m], -mean_scores[m], m))
    frontier: list[int] = []
    for model in order:  # strictly increasing score along increasing cost
        if not frontier or mean_scores[model] > mean_scores[frontier[-1]]:
            frontier.append(model)
    return frontier[::-1]


def upper_hull_vertices(mean_costs: FloatArray, mean_scores: FloatArray) -> list[int]:
    """Model indices on the upper convex hull from the cheapest model to the best-scoring one.

    Returned in descending cost order (reference first). Dominated and interior points are
    dropped; ties in cost keep the higher score, ties in score keep the lower cost.
    """
    frontier = pareto_frontier(mean_costs, mean_scores)[::-1]  # ascending cost
    hull: list[int] = []
    for model in frontier:
        while len(hull) >= 2:
            a, b = hull[-2], hull[-1]
            cross = (mean_costs[b] - mean_costs[a]) * (mean_scores[model] - mean_scores[a]) - (
                mean_scores[b] - mean_scores[a]
            ) * (mean_costs[model] - mean_costs[a])
            if cross >= 0:  # b lies on or below the chord a -> model
                hull.pop()
            else:
                break
        hull.append(model)
    return hull[::-1]


def single_model_family(
    name: str, vertices: list[int], models: tuple[str, ...], scores: FloatArray, costs: FloatArray
) -> PolicyFamily:
    return PolicyFamily(
        name=name,
        labels=tuple(models[m] for m in vertices),
        scores=scores[:, vertices].T.copy(),
        costs=costs[:, vertices].T.copy(),
    )


def hull_mixture_family(
    vertices: list[int],
    models: tuple[str, ...],
    scores: FloatArray,
    costs: FloatArray,
    step: float = 0.02,
) -> PolicyFamily:
    """Randomised two-model mixtures along the hull, reference first, expected per-item values."""
    steps = round(1.0 / step)
    if not np.isclose(steps * step, 1.0):
        msg = "step must divide 1"
        raise ValueError(msg)
    labels: list[str] = []
    rows_q: list[FloatArray] = []
    rows_c: list[FloatArray] = []
    for upper, lower in pairwise(vertices):
        for i in range(steps):
            weight = 1.0 - i * step
            labels.append(f"{weight:.2f}*{models[upper]}+{1 - weight:.2f}*{models[lower]}")
            rows_q.append(weight * scores[:, upper] + (1 - weight) * scores[:, lower])
            rows_c.append(weight * costs[:, upper] + (1 - weight) * costs[:, lower])
    last = vertices[-1]
    labels.append(f"1.00*{models[last]}")
    rows_q.append(scores[:, last].copy())
    rows_c.append(costs[:, last].copy())
    return PolicyFamily("hull", tuple(labels), np.stack(rows_q), np.stack(rows_c))


def router_family(
    mu_grid: FloatArray,
    *,
    reference: int,
    predicted_quality: FloatArray,
    normalised_predicted_cost: FloatArray,
    scores: FloatArray,
    costs: FloatArray,
) -> tuple[PolicyFamily, IntArray]:
    """[reference, pi_mu for mu in mu_grid]; returns the family and the chosen model per policy."""
    if np.any(np.diff(mu_grid) >= 0):
        msg = "mu_grid must be strictly decreasing (most to least conservative)"
        raise ValueError(msg)
    rows = np.arange(scores.shape[0])
    choices = [np.full(scores.shape[0], reference, dtype=np.intp)]
    choices += [
        select_models(predicted_quality, normalised_predicted_cost, float(mu)) for mu in mu_grid
    ]
    chosen = np.stack(choices)
    labels = ("reference", *(f"mu={mu:.6g}" for mu in mu_grid))
    family = PolicyFamily(
        "router", labels, scores[rows[None, :], chosen], costs[rows[None, :], chosen]
    )
    return family, chosen


def rule_family(
    targets: FloatArray,
    *,
    reference: int,
    item_families: tuple[str, ...],
    dev_family_scores: dict[str, FloatArray],
    dev_family_costs: dict[str, FloatArray],
    models: tuple[str, ...],
    scores: FloatArray,
    costs: FloatArray,
) -> tuple[PolicyFamily, IntArray]:
    """Static task-family -> model maps: [reference, rule_a for a in targets] (M2b §5).

    ``rule_a`` sends a family to its cheapest model (dev family mean cost) whose dev family mean
    score is at least ``a`` times the reference's; families absent from dev use the reference.
    Ties in cost go to the lower model index. Returns the family and the chosen model per item.
    """
    if np.any(np.diff(targets) >= 0):
        msg = "targets must be strictly decreasing (most to least conservative)"
        raise ValueError(msg)
    if len(item_families) != scores.shape[0]:
        msg = "one family label per item is required"
        raise ValueError(msg)
    rows = np.arange(scores.shape[0])
    labels = ["reference"]
    choices = [np.full(scores.shape[0], reference, dtype=np.intp)]
    item_family_array = np.array(item_families)
    for target in targets:
        chosen = np.full(scores.shape[0], reference, dtype=np.intp)
        for task in sorted(set(item_families)):
            if task not in dev_family_scores:
                continue
            family_scores, family_costs = dev_family_scores[task], dev_family_costs[task]
            eligible = np.flatnonzero(family_scores >= target * family_scores[reference])
            best = min(eligible.tolist(), key=lambda m: (family_costs[m], m))
            chosen[item_family_array == task] = best
        labels.append(f"a={target:.2f}")
        choices.append(chosen)
    chosen_all = np.stack(choices)
    family = PolicyFamily(
        "rule",
        tuple(labels),
        scores[rows[None, :], chosen_all],
        costs[rows[None, :], chosen_all],
    )
    return family, chosen_all
