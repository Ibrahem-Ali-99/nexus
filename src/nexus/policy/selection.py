"""Model selection: the hard-constraint filter followed by a deterministic strategy (M3a).

This is the one function both the gateway and offline replay (``nexus.evaluation.replay``) call,
so the same inputs always give the same decision online and offline. It is pure: the inputs are
a snapshot of the registry, the active route and the request's requirements, and
:func:`snapshot` / :func:`from_snapshot` turn them into the JSON stored with each decision record
and back, so any persisted decision can be re-derived and audited.

Invariant (ADR-013): the chosen model is always one that passed every hard constraint; a
strategy can only order eligible candidates. The check after the strategy is deliberate defence
in depth against a faulty strategy.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from nexus.policy.constraints import Requirements, exclusion
from nexus.policy.model import Deployment, Price
from nexus.routing.routes import RouteFeatures, RoutePolicy, decide_route, parse_policy
from nexus.routing.strategy import Candidate, Decision, RoutingRequest, StaticStrategy
from nexus.tiers import PrivacyTier

UNKNOWN_MODEL = "unknown_model"
SNAPSHOT_VERSION = 1


class IneligibleChoiceError(RuntimeError):
    """A strategy returned a model outside the eligible set (a bug; the request fails closed)."""


@dataclass(frozen=True)
class Selection:
    decision: Decision
    route: RoutePolicy | None
    considered: tuple[str, ...]  # candidate names in declared order
    excluded: dict[str, str]  # candidate -> first violated constraint
    requirements: Requirements  # effective requirements (route regions applied)


def select_model(
    *,
    requested: str,
    route: RoutePolicy | None,
    deployments: Mapping[str, Deployment],
    requirements: Requirements,
) -> Selection:
    """Filter the route's candidates (or the concrete alias) and let the strategy choose."""
    if route is None:
        considered: tuple[str, ...] = (requested,)
    else:
        considered = route.candidates
        requirements = replace(requirements, route_regions=route.allowed_regions)
    excluded: dict[str, str] = {}
    eligible: list[Candidate] = []
    for name in considered:
        deployment = deployments.get(name)
        if deployment is None:
            excluded[name] = UNKNOWN_MODEL
            continue
        reason = exclusion(deployment, requirements)
        if reason is None:
            eligible.append(_candidate(deployment))
        else:
            excluded[name] = reason.value
    if route is None:
        decision = StaticStrategy().decide(RoutingRequest(requested=requested), eligible)
    else:
        features = RouteFeatures(
            input_tokens=requirements.estimated_input_tokens,
            output_tokens=requirements.requested_output_tokens,
            capabilities=requirements.capabilities,
            classification=requirements.classification,
        )
        decision = decide_route(route, features, eligible)
    if decision.chosen is not None and decision.chosen not in {c.name for c in eligible}:
        raise IneligibleChoiceError(decision.chosen)
    return Selection(decision, route, considered, excluded, requirements)


def _candidate(deployment: Deployment) -> Candidate:
    price = deployment.price
    return Candidate(
        name=deployment.alias,
        input_price_per_mtok=float(price.input_per_mtok) if price else 0.0,
        output_price_per_mtok=float(price.output_per_mtok) if price else 0.0,
        region=deployment.region,
    )


# --- Shadow evaluation (M7): a candidate route decided beside the live one, never served ------


def shadow_sampled(name: str, request_id: uuid.UUID, rate: float) -> bool:
    """Deterministic per (shadow, request): replaying a request gives the same answer."""
    digest = hashlib.sha256(f"{name}:{request_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 < rate


def estimated_cost(deployment: Deployment, input_tokens: int, output_tokens: int) -> float:
    candidate = _candidate(deployment)
    return (
        input_tokens * candidate.input_price_per_mtok
        + output_tokens * candidate.output_price_per_mtok
    ) / 1e6


def shadow_decision(
    *,
    name: str,
    policy: RoutePolicy,
    requested: str,
    deployments: Mapping[str, Deployment],
    requirements: Requirements,
    primary: Selection,
) -> dict[str, Any]:
    """What ``policy`` would have chosen for this request, through the same constraint filter.

    Pure and content-free. The predicted cost delta uses list prices and the request's token
    estimate (the client's output limit, else the shadow route's assumed output); it is a
    prediction, never a realised saving.
    """
    selection = select_model(
        requested=requested, route=policy, deployments=deployments, requirements=requirements
    )
    chosen = selection.decision.chosen
    live = primary.decision.chosen
    out_tokens = requirements.requested_output_tokens or policy.preferences.assumed_output_tokens
    delta = None
    if chosen is not None and live is not None:
        delta = round(
            estimated_cost(deployments[chosen], requirements.estimated_input_tokens, out_tokens)
            - estimated_cost(deployments[live], requirements.estimated_input_tokens, out_tokens),
            10,
        )
    return {
        "name": name,
        "policy_version": selection.decision.policy_version,
        "strategy": selection.decision.strategy,
        "chosen": chosen,
        "reason_code": selection.decision.reason_code,
        "agreement": chosen == live,
        "predicted_cost_delta_usd": delta,
        "excluded": dict(sorted(selection.excluded.items())),
    }


# --- Snapshots: the decision inputs as JSON, for the decision record and offline replay ------


def snapshot(
    *,
    requested: str,
    route: RoutePolicy | None,
    route_definition: Mapping[str, Any] | None,
    deployments: Mapping[str, Deployment],
    requirements: Requirements,
) -> dict[str, Any]:
    """Everything :func:`select_model` reads, restricted to the considered candidates.

    Content-free: only names, tiers, regions, limits, capabilities, prices and token counts.
    Endpoints and credential variable names are not part of a decision and are left out.
    """
    considered = (requested,) if route is None else route.candidates
    return {
        "v": SNAPSHOT_VERSION,
        "requested": requested,
        "route": None
        if route is None
        else {"name": route.name, "version": route.version, "definition": route_definition},
        "requirements": {
            "classification": requirements.classification.value,
            "allowed_regions": list(requirements.allowed_regions),
            "key_allowed_models": list(requirements.key_allowed_models),
            "tenant_allowed_models": list(requirements.tenant_allowed_models),
            "capabilities": sorted(requirements.capabilities),
            "estimated_input_tokens": requirements.estimated_input_tokens,
            "requested_output_tokens": requirements.requested_output_tokens,
        },
        "deployments": [_deployment_json(deployments[n]) for n in considered if n in deployments],
    }


def from_snapshot(
    data: Mapping[str, Any],
) -> tuple[str, RoutePolicy | None, dict[str, Deployment], Requirements]:
    """Inverse of :func:`snapshot`: the arguments of :func:`select_model`."""
    if data.get("v") != SNAPSHOT_VERSION:
        msg = f"unsupported decision snapshot version: {data.get('v')!r}"
        raise ValueError(msg)
    route_data = data["route"]
    route = (
        None
        if route_data is None
        else parse_policy(route_data["name"], route_data["version"], route_data["definition"])
    )
    req = data["requirements"]
    requirements = Requirements(
        classification=PrivacyTier(req["classification"]),
        allowed_regions=tuple(req["allowed_regions"]),
        key_allowed_models=tuple(req["key_allowed_models"]),
        tenant_allowed_models=tuple(req["tenant_allowed_models"]),
        capabilities=frozenset(req["capabilities"]),
        estimated_input_tokens=req["estimated_input_tokens"],
        requested_output_tokens=req["requested_output_tokens"],
    )
    deployments = {d["alias"]: _deployment_from_json(d) for d in data["deployments"]}
    return data["requested"], route, deployments, requirements


def _deployment_json(d: Deployment) -> dict[str, Any]:
    return {
        "alias": d.alias,
        "enabled": d.enabled,
        "privacy_tier": d.privacy_tier.value,
        "region": d.region,
        "context_window": d.context_window,
        "max_output_tokens": d.max_output_tokens,
        "capabilities": sorted(d.capabilities),
        "price": None
        if d.price is None
        else [str(d.price.input_per_mtok), str(d.price.output_per_mtok)],
    }


_REPLAY_NAMESPACE = uuid.UUID("6d1f3a0e-1b4b-4b8e-9a51-6f0c7f6c2a10")


def _deployment_from_json(d: Mapping[str, Any]) -> Deployment:
    price = d["price"]
    return Deployment(
        id=uuid.uuid5(_REPLAY_NAMESPACE, d["alias"]),  # identity is irrelevant to a decision
        alias=d["alias"],
        provider="replay",
        upstream_model="replay",
        endpoint="replay:",
        api_key_env=None,
        privacy_tier=PrivacyTier(d["privacy_tier"]),
        region=d["region"],
        context_window=d["context_window"],
        max_output_tokens=d["max_output_tokens"],
        capabilities=frozenset(d["capabilities"]),
        allow_private_network=False,
        enabled=d["enabled"],
        price=None if price is None else Price(Decimal(price[0]), Decimal(price[1])),
    )
