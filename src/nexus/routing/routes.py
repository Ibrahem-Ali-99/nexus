"""Versioned route policies and the deterministic route strategies (RT-1, RT-2, M3a).

I/O-free. A route is an immutable, versioned, data-only policy: a client sends its name as
``model`` and the gateway picks one of the route's candidates. The hard-constraint filter runs
first (``nexus.policy``); strategies here only ever choose among the eligible candidates they
receive, and :func:`decide_route` re-checks that before returning (defence in depth).

Strategies are deterministic: the same policy, features and eligible set always give the same
decision, which is what the online/offline parity check relies on. Learned strategies (``knn``)
are deliberately not representable here: gate G1 failed and RT-1 keeps them out of production.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from nexus.routing.strategy import Candidate, Decision
from nexus.tiers import PrivacyTier

NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
MAX_CANDIDATES = 32
MAX_RULES = 32
MAX_DEFINITION_BYTES = 16 * 1024  # copied into every decision record (ADR-021)


class RouteStrategy(StrEnum):
    STATIC = "static"  # the first eligible candidate in declared order
    CHEAPEST = "cheapest"  # lowest estimated request cost
    RULE = "rule"  # first matching rule with an eligible target, else the default model


class PolicyError(ValueError):
    """A route definition is invalid; raised before anything is stored."""


@dataclass(frozen=True)
class Condition:
    """All set fields must hold. An empty condition always matches."""

    min_input_tokens: int | None = None
    max_input_tokens: int | None = None
    capability: str | None = None
    classification_at_least: PrivacyTier | None = None

    def matches(self, features: RouteFeatures) -> bool:
        if self.min_input_tokens is not None and features.input_tokens < self.min_input_tokens:
            return False
        if self.max_input_tokens is not None and features.input_tokens > self.max_input_tokens:
            return False
        if self.capability is not None and self.capability not in features.capabilities:
            return False
        return not (
            self.classification_at_least is not None
            and features.classification.rank < self.classification_at_least.rank
        )


@dataclass(frozen=True)
class Rule:
    name: str
    targets: tuple[str, ...]
    when: Condition = field(default_factory=Condition)


@dataclass(frozen=True)
class Preferences:
    """Soft preferences: they order eligible candidates and never make one eligible."""

    prefer_regions: tuple[str, ...] = ()  # ties in cost go to these regions first
    assumed_output_tokens: int = 256  # cost estimate when the client sets no output limit


@dataclass(frozen=True)
class RoutePolicy:
    name: str
    version: int
    strategy: RouteStrategy
    candidates: tuple[str, ...]
    default_model: str | None = None
    rules: tuple[Rule, ...] = ()
    allowed_regions: tuple[str, ...] = ()  # narrows the tenant's regions; empty = no narrowing
    preferences: Preferences = field(default_factory=Preferences)

    @property
    def policy_version(self) -> str:
        return f"{self.name}@v{self.version}"


@dataclass(frozen=True)
class RouteFeatures:
    """Request features a route may condition on. Content-free by construction."""

    input_tokens: int
    output_tokens: int  # 0 when the client gave no limit
    capabilities: frozenset[str]
    classification: PrivacyTier


def decide_route(
    policy: RoutePolicy, features: RouteFeatures, eligible: Sequence[Candidate]
) -> Decision:
    """Choose among ``eligible`` (already filtered and restricted to the route's candidates).

    Fails closed: ``chosen`` is None with reason ``no_eligible_model`` when nothing qualifies.
    """
    by_name = {c.name: c for c in eligible}
    ordered = [by_name[n] for n in policy.candidates if n in by_name]  # declared order
    if policy.strategy is RouteStrategy.STATIC:
        chosen, reason = (ordered[0].name, "static") if ordered else (None, "no_eligible_model")
        ranked = tuple(c.name for c in ordered)
    elif policy.strategy is RouteStrategy.CHEAPEST:
        ranked = tuple(c.name for c in _by_cost(policy, features, ordered))
        chosen, reason = (ranked[0], "cheapest") if ranked else (None, "no_eligible_model")
    else:
        chosen, reason = _by_rules(policy, features, by_name)
        ranked = tuple(c.name for c in ordered)
    if chosen is not None and chosen not in by_name:  # unreachable by construction
        msg = f"strategy chose an ineligible model: {chosen}"
        raise AssertionError(msg)
    return Decision(policy.strategy.value, policy.policy_version, chosen, reason, ranked)


def _by_cost(
    policy: RoutePolicy, features: RouteFeatures, ordered: Sequence[Candidate]
) -> list[Candidate]:
    output_tokens = features.output_tokens or policy.preferences.assumed_output_tokens
    preferred = policy.preferences.prefer_regions

    def key(item: tuple[int, Candidate]) -> tuple[float, int, int]:
        position, candidate = item
        cost = (
            candidate.input_price_per_mtok * features.input_tokens
            + candidate.output_price_per_mtok * output_tokens
        )
        region_rank = (
            preferred.index(candidate.region) if candidate.region in preferred else len(preferred)
        )
        return (cost, region_rank, position)

    return [c for _, c in sorted(enumerate(ordered), key=key)]


def _by_rules(
    policy: RoutePolicy, features: RouteFeatures, by_name: Mapping[str, Candidate]
) -> tuple[str | None, str]:
    for rule in policy.rules:
        if not rule.when.matches(features):
            continue
        for target in rule.targets:
            if target in by_name:
                return target, "rule_match"
    if policy.default_model is not None and policy.default_model in by_name:
        return policy.default_model, "default_model"
    return None, "no_eligible_model"


# --- Parsing and validation of stored or submitted definitions ----------------------------


def parse_policy(name: str, version: int, definition: Mapping[str, Any]) -> RoutePolicy:
    """Build and validate a policy from its stored JSON-compatible definition."""
    if not NAME_PATTERN.fullmatch(name):
        raise PolicyError("route name must be 1-128 characters of [A-Za-z0-9._:/-]")
    try:
        size = len(json.dumps(definition, sort_keys=True))
    except (TypeError, ValueError) as error:
        raise PolicyError("definition must be JSON") from error
    if size > MAX_DEFINITION_BYTES:
        raise PolicyError(f"definition exceeds {MAX_DEFINITION_BYTES} bytes")
    if version < 1:
        raise PolicyError("version must be >= 1")
    unknown = set(definition) - {
        "strategy",
        "candidates",
        "default_model",
        "rules",
        "allowed_regions",
        "preferences",
    }
    if unknown:
        raise PolicyError(f"unknown route fields: {sorted(unknown)}")
    try:
        strategy = RouteStrategy(str(definition.get("strategy")))
    except ValueError as error:
        raise PolicyError(f"strategy must be one of {[s.value for s in RouteStrategy]}") from error
    candidates = _names(definition.get("candidates"), "candidates", MAX_CANDIDATES)
    if not candidates:
        raise PolicyError("a route needs at least one candidate")
    default_model = definition.get("default_model")
    if default_model is not None and default_model not in candidates:
        raise PolicyError("default_model must be one of the candidates")
    rules = tuple(_rule(r, candidates) for r in _list(definition.get("rules"), "rules"))
    if len({r.name for r in rules}) != len(rules):
        raise PolicyError("rule names must not repeat")
    if len(rules) > MAX_RULES:
        raise PolicyError(f"at most {MAX_RULES} rules")
    if strategy is RouteStrategy.RULE and not rules and default_model is None:
        raise PolicyError("a rule route needs rules or a default_model")
    if strategy is not RouteStrategy.RULE and rules:
        raise PolicyError("rules are only valid with the rule strategy")
    return RoutePolicy(
        name=name,
        version=version,
        strategy=strategy,
        candidates=candidates,
        default_model=default_model,
        rules=rules,
        allowed_regions=_names(definition.get("allowed_regions"), "allowed_regions", 64),
        preferences=_preferences(definition.get("preferences")),
    )


def policy_definition(policy: RoutePolicy) -> dict[str, Any]:
    """The canonical JSON-compatible definition; ``parse_policy`` inverts it."""
    prefs = policy.preferences
    return {
        "strategy": policy.strategy.value,
        "candidates": list(policy.candidates),
        "default_model": policy.default_model,
        "rules": [
            {
                "name": r.name,
                "targets": list(r.targets),
                "when": {
                    k: (str(v) if isinstance(v, PrivacyTier) else v)
                    for k, v in vars(r.when).items()
                    if v is not None
                },
            }
            for r in policy.rules
        ],
        "allowed_regions": list(policy.allowed_regions),
        "preferences": {
            "prefer_regions": list(prefs.prefer_regions),
            "assumed_output_tokens": prefs.assumed_output_tokens,
        },
    }


def _list(value: object, what: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise PolicyError(f"{what} must be a list")
    return value


def _names(value: object, what: str, limit: int) -> tuple[str, ...]:
    items = _list(value, what)
    if len(items) > limit:
        raise PolicyError(f"at most {limit} {what}")
    if not all(isinstance(i, str) and NAME_PATTERN.fullmatch(i) for i in items):
        raise PolicyError(f"{what} must be names of [A-Za-z0-9._:/-]")
    if len(set(items)) != len(items):
        raise PolicyError(f"{what} must not repeat")
    return tuple(items)


def _int(value: object, what: str, *, minimum: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise PolicyError(f"{what} must be an integer >= {minimum}")
    return value


def _rule(value: object, candidates: tuple[str, ...]) -> Rule:
    if not isinstance(value, dict) or set(value) - {"name", "targets", "when"}:
        raise PolicyError("a rule is an object with name, targets and when")
    name = value.get("name")
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        raise PolicyError("rule name must be 1-128 characters of [A-Za-z0-9._:/-]")
    targets = _names(value.get("targets"), "targets", MAX_CANDIDATES)
    if not targets or not set(targets) <= set(candidates):
        raise PolicyError(f"rule {name}: targets must be non-empty and among the candidates")
    when = {} if value.get("when") is None else value["when"]
    if not isinstance(when, dict) or set(when) - {
        "min_input_tokens",
        "max_input_tokens",
        "capability",
        "classification_at_least",
    }:
        raise PolicyError(f"rule {name}: unknown condition")
    capability = when.get("capability")
    if capability is not None and (
        not isinstance(capability, str) or not NAME_PATTERN.fullmatch(capability)
    ):
        raise PolicyError(f"rule {name}: capability must be a name of [A-Za-z0-9._:/-]")
    tier = when.get("classification_at_least")
    try:
        classification = None if tier is None else PrivacyTier(tier)
    except ValueError as error:
        raise PolicyError(f"rule {name}: unknown classification") from error
    low = _int(when.get("min_input_tokens"), "min_input_tokens", minimum=0)
    high = _int(when.get("max_input_tokens"), "max_input_tokens", minimum=0)
    if low is not None and high is not None and low > high:
        raise PolicyError(f"rule {name}: min_input_tokens exceeds max_input_tokens")
    return Rule(
        name=name,
        targets=targets,
        when=Condition(
            min_input_tokens=low,
            max_input_tokens=high,
            capability=capability,
            classification_at_least=classification,
        ),
    )


def _preferences(value: object) -> Preferences:
    if value is None:
        return Preferences()
    if not isinstance(value, dict) or set(value) - {"prefer_regions", "assumed_output_tokens"}:
        raise PolicyError("preferences accepts prefer_regions and assumed_output_tokens")
    assumed = _int(value.get("assumed_output_tokens"), "assumed_output_tokens", minimum=1)
    return Preferences(
        prefer_regions=_names(value.get("prefer_regions"), "prefer_regions", 64),
        assumed_output_tokens=256 if assumed is None else assumed,
    )


def definition_fingerprint(definition: Mapping[str, Any]) -> str:
    """SHA-256 of a canonical definition (sorted keys, compact separators): the identity an
    evaluation run and a stored route version are bound by (M7 follow-up, ADR-024)."""
    payload = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def route_fingerprint(policy: RoutePolicy) -> str:
    """The fingerprint of a parsed policy's canonical definition; independent of name and
    version, so an offline route arm and the stored version it evaluated match."""
    return definition_fingerprint(policy_definition(policy))
