"""Selection rule pi_mu(x) = argmax_m mu * q_hat - c_tilde (ROUTING_ENGINE_DESIGN §2.3)."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.intp]
BoolArray = NDArray[np.bool_]

_TIE_TOLERANCE = 1e-12


def select_models(
    quality: FloatArray,
    normalised_cost: FloatArray,
    mu: float,
    eligible: BoolArray | None = None,
) -> IntArray:
    """Return the chosen model index per row.

    Ties in utility go to the lower normalised cost, then to the lower model index. ``eligible``
    (rows x models) masks models that hard constraints exclude; every row needs one eligible
    model, otherwise the caller must not route the request at all.
    """
    if quality.shape != normalised_cost.shape or quality.ndim != 2:
        msg = "quality and normalised_cost must be matching (rows, models) arrays"
        raise ValueError(msg)
    if not np.isfinite(mu) or mu < 0:
        msg = "mu must be finite and non-negative"
        raise ValueError(msg)
    utility = mu * quality - normalised_cost
    if eligible is not None:
        if eligible.shape != quality.shape:
            msg = "eligible mask shape mismatch"
            raise ValueError(msg)
        if not eligible.any(axis=1).all():
            msg = "a row has no eligible model"
            raise ValueError(msg)
        utility = np.where(eligible, utility, -np.inf)
    best = utility.max(axis=1, keepdims=True)
    tied = utility >= best - _TIE_TOLERANCE * np.maximum(1.0, np.abs(best))
    choice: IntArray = np.argmin(np.where(tied, normalised_cost, np.inf), axis=1)
    return choice
