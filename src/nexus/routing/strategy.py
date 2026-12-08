"""Routing strategy interface (RT-1). I/O-free: receives eligible candidates, returns a decision.

The gateway depends only on :class:`RoutingStrategy`; strategies are interchangeable and the
learned router (``knn``, gated by G1, currently not adopted) would be one more implementation.
``static`` serves concrete aliases; routes (``nexus.routing.routes``) add ``cheapest`` and ``rule``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class Candidate:
    """An eligible model after the hard-constraint filter (all constraints already applied)."""

    name: str
    input_price_per_mtok: float
    output_price_per_mtok: float
    region: str = ""


@dataclass(frozen=True)
class RoutingRequest:
    requested: str  # the client's ``model`` field: a concrete alias or a route name
    features: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    strategy: str
    policy_version: str
    chosen: str | None
    reason_code: str  # coarse, safe to expose to the caller (SECURITY T17)
    ranked: tuple[str, ...] = ()


class RoutingStrategy(Protocol):
    name: str
    policy_version: str

    def decide(self, request: RoutingRequest, candidates: Sequence[Candidate]) -> Decision: ...


class StaticStrategy:
    """A concrete alias routes to itself if it survived the constraint filter."""

    name = "static"
    policy_version = "static-v1"

    def decide(self, request: RoutingRequest, candidates: Sequence[Candidate]) -> Decision:
        names = tuple(c.name for c in candidates)
        if request.requested in names:
            return Decision(
                self.name, self.policy_version, request.requested, "concrete_alias", names
            )
        return Decision(self.name, self.policy_version, None, "no_eligible_model", names)
