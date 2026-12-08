"""Hard-constraint filter (RT-3a): allow-list, capability, context window, tier, region.

Pure function over the registry; it never relaxes a constraint. The same tier/region predicate
is re-checked when the egress permit is built (TN-7), so the filter is not the only guard.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from nexus.policy.model import Deployment
from nexus.tiers import PrivacyTier, region_allows, tier_allows


class Exclusion(StrEnum):
    DISABLED = "disabled"
    NOT_ALLOWED_FOR_TENANT = "not_allowed_for_tenant"
    NOT_ALLOWED_FOR_KEY = "not_allowed_for_key"
    PRIVACY_TIER = "privacy_tier"
    REGION = "region"
    ROUTE_REGION = "route_region"
    CAPABILITY = "capability"
    CONTEXT_WINDOW = "context_window"
    NO_PRICE = "no_price"


@dataclass(frozen=True)
class Requirements:
    classification: PrivacyTier
    allowed_regions: tuple[str, ...]
    key_allowed_models: tuple[str, ...]  # empty = no key restriction
    capabilities: frozenset[str]
    estimated_input_tokens: int
    requested_output_tokens: int
    tenant_allowed_models: tuple[str, ...] = ()  # empty = no tenant restriction
    route_regions: tuple[str, ...] = ()  # a route narrows the tenant's regions; empty = none


def exclusion(deployment: Deployment, req: Requirements) -> Exclusion | None:  # noqa: PLR0911
    """The first violated constraint, or None if the deployment is eligible."""
    if not deployment.enabled:
        return Exclusion.DISABLED
    if req.tenant_allowed_models and deployment.alias not in req.tenant_allowed_models:
        return Exclusion.NOT_ALLOWED_FOR_TENANT
    if req.key_allowed_models and deployment.alias not in req.key_allowed_models:
        return Exclusion.NOT_ALLOWED_FOR_KEY
    if not tier_allows(deployment.privacy_tier, req.classification):
        return Exclusion.PRIVACY_TIER
    if not region_allows(deployment.region, req.allowed_regions):
        return Exclusion.REGION
    if not region_allows(deployment.region, req.route_regions):
        return Exclusion.ROUTE_REGION
    if not req.capabilities <= deployment.capabilities:
        return Exclusion.CAPABILITY
    if (
        req.estimated_input_tokens + req.requested_output_tokens > deployment.context_window
        or req.requested_output_tokens > deployment.max_output_tokens
    ):
        return Exclusion.CONTEXT_WINDOW
    if deployment.price is None:  # unpriced deployments cannot be metered
        return Exclusion.NO_PRICE
    return None


def filter_candidates(
    deployments: Iterable[Deployment], req: Requirements
) -> tuple[list[Deployment], dict[str, Exclusion]]:
    eligible: list[Deployment] = []
    excluded: dict[str, Exclusion] = {}
    for deployment in deployments:
        reason = exclusion(deployment, req)
        if reason is None:
            eligible.append(deployment)
        else:
            excluded[deployment.alias] = reason
    return eligible, excluded
