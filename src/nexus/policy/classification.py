"""Classification precedence (TN-2, SECURITY §3.3). Pure functions."""

from __future__ import annotations

from nexus.tiers import PrivacyTier, max_tier


def effective_classification(floor: PrivacyTier, requested: PrivacyTier | None) -> PrivacyTier:
    """``max(tenant floor, key floor, client-requested)``: a client can only raise the tier."""
    return floor if requested is None else max_tier(floor, requested)
