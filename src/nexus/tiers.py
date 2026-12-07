"""Privacy tiers and the egress predicate (TN-2, TN-6, TN-7, SECURITY §3).

Dependency-free so that every module, including provider adapters, can re-check the egress
invariant without importing policy code.
"""

from __future__ import annotations

from enum import StrEnum


class PrivacyTier(StrEnum):
    PUBLIC = "public"
    ZDR = "zdr"
    RESTRICTED = "restricted"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {PrivacyTier.PUBLIC: 0, PrivacyTier.ZDR: 1, PrivacyTier.RESTRICTED: 2}


def max_tier(*tiers: PrivacyTier) -> PrivacyTier:
    if not tiers:
        msg = "at least one tier is required"
        raise ValueError(msg)
    return max(tiers, key=lambda t: t.rank)


def tier_allows(deployment_tier: PrivacyTier, classification: PrivacyTier) -> bool:
    """A deployment may receive content classified at most at its own tier."""
    return deployment_tier.rank >= classification.rank


def region_allows(deployment_region: str, allowed_regions: tuple[str, ...]) -> bool:
    """An empty allow-list means no region restriction."""
    return not allowed_regions or deployment_region in allowed_regions


def egress_allowed(
    *,
    deployment_tier: PrivacyTier,
    deployment_region: str,
    classification: PrivacyTier,
    allowed_regions: tuple[str, ...],
) -> bool:
    return tier_allows(deployment_tier, classification) and region_allows(
        deployment_region, allowed_regions
    )
