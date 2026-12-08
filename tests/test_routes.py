"""M3a: route policies, deterministic strategies, selection invariants and replay parity.

Property tests cover the ADR-013 invariant for every route strategy and the concrete-alias path:
the chosen model always satisfies every hard constraint (tenant and key allow-lists, privacy
tier, tenant and route regions, capabilities, context window, price), selection fails closed
when nothing is eligible, and a decision replayed offline from its stored snapshot is identical.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.evaluation.replay import mismatches, replay
from nexus.policy.constraints import Requirements, exclusion
from nexus.policy.model import Deployment, Price
from nexus.policy.selection import (
    from_snapshot,
    select_model,
    shadow_decision,
    shadow_sampled,
    snapshot,
)
from nexus.routing.routes import (
    PolicyError,
    RoutePolicy,
    RouteStrategy,
    parse_policy,
    policy_definition,
)
from nexus.tiers import PrivacyTier, region_allows, tier_allows

ALIASES = ["m/a", "m/b", "m/c", "m/d", "m/e"]
REGIONS = ["eu", "us", "ap"]
CAPABILITIES = ["tools", "seed", "logprobs"]
TIERS = list(PrivacyTier)


def _deployment(alias: str, **extra: Any) -> Deployment:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "alias": alias,
        "provider": "openai_compatible",
        "upstream_model": alias,
        "endpoint": "https://example.invalid/v1",
        "api_key_env": None,
        "privacy_tier": PrivacyTier.PUBLIC,
        "region": "eu",
        "context_window": 8000,
        "max_output_tokens": 2000,
        "capabilities": frozenset({"tools"}),
        "allow_private_network": False,
        "enabled": True,
        "price": Price(Decimal("1"), Decimal("2")),
    }
    values.update(extra)
    return Deployment(**values)


def _requirements(**extra: Any) -> Requirements:
    values: dict[str, Any] = {
        "classification": PrivacyTier.PUBLIC,
        "allowed_regions": (),
        "key_allowed_models": (),
        "capabilities": frozenset(),
        "estimated_input_tokens": 100,
        "requested_output_tokens": 0,
    }
    values.update(extra)
    return Requirements(**values)


# --- Hypothesis strategies -----------------------------------------------------------------

prices = st.decimals(min_value=0, max_value=50, places=3, allow_nan=False, allow_infinity=False)
deployments = st.builds(
    lambda alias, tier, region, ctx, out, caps, enabled, price: _deployment(
        alias,
        privacy_tier=tier,
        region=region,
        context_window=ctx,
        max_output_tokens=out,
        capabilities=frozenset(caps),
        enabled=enabled,
        price=None if price is None else Price(price[0], price[1]),
    ),
    st.sampled_from(ALIASES),
    st.sampled_from(TIERS),
    st.sampled_from(REGIONS),
    st.integers(1, 20000),
    st.integers(1, 4000),
    st.sets(st.sampled_from(CAPABILITIES)),
    st.booleans(),
    st.none() | st.tuples(prices, prices),
)
registries = st.lists(deployments, max_size=5).map(lambda ds: {d.alias: d for d in ds})
name_subsets = st.lists(st.sampled_from(ALIASES), unique=True, max_size=4).map(tuple)
requirements = st.builds(
    lambda tier, regions, key, tenant, caps, tokens_in, tokens_out: _requirements(
        classification=tier,
        allowed_regions=regions,
        key_allowed_models=key,
        tenant_allowed_models=tenant,
        capabilities=frozenset(caps),
        estimated_input_tokens=tokens_in,
        requested_output_tokens=tokens_out,
    ),
    st.sampled_from(TIERS),
    st.lists(st.sampled_from(REGIONS), unique=True, max_size=2).map(tuple),
    name_subsets,
    name_subsets,
    st.sets(st.sampled_from(CAPABILITIES), max_size=2),
    st.integers(0, 12000),
    st.integers(0, 3000),
)


@st.composite
def policies(draw: st.DrawFn) -> RoutePolicy:
    candidates = draw(st.lists(st.sampled_from(ALIASES), unique=True, min_size=1, max_size=5))
    strategy = draw(st.sampled_from(list(RouteStrategy)))
    default = draw(st.none() | st.sampled_from(candidates))
    definition: dict[str, Any] = {
        "strategy": strategy.value,
        "candidates": candidates,
        "default_model": default,
        "allowed_regions": draw(st.lists(st.sampled_from(REGIONS), unique=True, max_size=2)),
        "preferences": {
            "prefer_regions": draw(st.lists(st.sampled_from(REGIONS), unique=True, max_size=3)),
            "assumed_output_tokens": draw(st.integers(1, 2000)),
        },
    }
    if strategy is RouteStrategy.RULE:
        rules = []
        for i in range(draw(st.integers(0 if default else 1, 3))):
            when = draw(
                st.fixed_dictionaries(
                    {},
                    optional={
                        "min_input_tokens": st.integers(0, 10000),
                        "max_input_tokens": st.integers(0, 10000),
                        "capability": st.sampled_from(CAPABILITIES),
                        "classification_at_least": st.sampled_from([t.value for t in TIERS]),
                    },
                )
            )
            if when.get("min_input_tokens", 0) > when.get("max_input_tokens", 10**9):
                when["min_input_tokens"], when["max_input_tokens"] = (
                    when["max_input_tokens"],
                    when["min_input_tokens"],
                )
            targets = draw(st.lists(st.sampled_from(candidates), unique=True, min_size=1))
            rules.append({"name": f"r{i}", "targets": targets, "when": when})
        definition["rules"] = rules
    return parse_policy("route", draw(st.integers(1, 50)), definition)


def _hard_constraints_hold(d: Deployment, req: Requirements, route: RoutePolicy | None) -> bool:
    """Independent restatement of RT-3a / ADR-013 (not a call into the filter under test)."""
    return (
        d.enabled
        and (not req.tenant_allowed_models or d.alias in req.tenant_allowed_models)
        and (not req.key_allowed_models or d.alias in req.key_allowed_models)
        and tier_allows(d.privacy_tier, req.classification)
        and region_allows(d.region, req.allowed_regions)
        and (route is None or region_allows(d.region, route.allowed_regions))
        and req.capabilities <= d.capabilities
        and req.estimated_input_tokens + req.requested_output_tokens <= d.context_window
        and req.requested_output_tokens <= d.max_output_tokens
        and d.price is not None
    )


# --- Invariants ----------------------------------------------------------------------------


@settings(max_examples=1500)
@given(registries, requirements, st.none() | policies(), st.sampled_from(ALIASES))
def test_selection_never_relaxes_a_hard_constraint(
    registry: dict[str, Deployment],
    req: Requirements,
    route: RoutePolicy | None,
    requested: str,
) -> None:
    result = select_model(requested=requested, route=route, deployments=registry, requirements=req)
    chosen = result.decision.chosen
    considered = (requested,) if route is None else route.candidates
    eligible = [
        n for n in considered if n in registry and _hard_constraints_hold(registry[n], req, route)
    ]
    if chosen is not None:
        assert chosen in considered
        assert _hard_constraints_hold(registry[chosen], req, route)
    # Every considered candidate is either eligible or carries the reason it was excluded.
    assert set(result.excluded) | set(eligible) == set(considered)
    assert not set(result.excluded) & set(eligible)
    # Fail closed: no eligible candidate means no choice. Static and cheapest choose whenever
    # anything is eligible; a rule route may decline when no rule or default applies.
    if not eligible:
        assert chosen is None
        assert result.decision.reason_code == "no_eligible_model"
    elif route is None or route.strategy is not RouteStrategy.RULE:
        assert chosen is not None


@settings(max_examples=800)
@given(registries, requirements, st.none() | policies(), st.sampled_from(ALIASES))
def test_offline_replay_reproduces_the_online_decision(
    registry: dict[str, Deployment],
    req: Requirements,
    route: RoutePolicy | None,
    requested: str,
) -> None:
    """Online/offline parity: the stored snapshot (after a JSON round trip, as jsonb stores it)
    replays to exactly the same decision and exclusions."""
    online = select_model(requested=requested, route=route, deployments=registry, requirements=req)
    stored = json.loads(
        json.dumps(
            snapshot(
                requested=requested,
                route=route,
                route_definition=None if route is None else policy_definition(route),
                deployments=registry,
                requirements=req,
            )
        )
    )
    offline = replay(stored)
    assert (offline.chosen, offline.reason_code, offline.strategy, offline.policy_version) == (
        online.decision.chosen,
        online.decision.reason_code,
        online.decision.strategy,
        online.decision.policy_version,
    )
    assert offline.excluded == online.excluded
    assert offline.ranked == online.decision.ranked


# Most random registries leave nothing eligible; this strategy makes every deployment pass the
# hard constraints, so the strategies' choice and ranking are exercised as well.
TOP_TIER = max(TIERS, key=lambda t: t.rank)
eligible_registries = st.lists(
    st.builds(
        lambda alias, region, price: _deployment(
            alias,
            privacy_tier=TOP_TIER,
            region=region,
            context_window=100_000,
            max_output_tokens=10_000,
            capabilities=frozenset(CAPABILITIES),
            enabled=True,
            price=Price(price[0], price[1]),
        ),
        st.sampled_from(ALIASES),
        st.sampled_from(REGIONS),
        st.tuples(prices, prices),
    ),
    min_size=1,
    max_size=5,
).map(lambda ds: {d.alias: d for d in ds})


@settings(max_examples=500)
@given(eligible_registries, policies(), st.sampled_from(TIERS))
def test_parity_and_constraints_when_candidates_are_eligible(
    registry: dict[str, Deployment], route: RoutePolicy, tier: PrivacyTier
) -> None:
    req = _requirements(classification=tier)
    online = select_model(requested="route", route=route, deployments=registry, requirements=req)
    chosen = online.decision.chosen
    present = [
        c
        for c in route.candidates
        if c in registry and region_allows(registry[c].region, route.allowed_regions)
    ]
    if present and route.strategy is not RouteStrategy.RULE:
        assert chosen is not None
    if chosen is not None:
        assert _hard_constraints_hold(registry[chosen], req, route)
    stored = json.loads(
        json.dumps(
            snapshot(
                requested="route",
                route=route,
                route_definition=policy_definition(route),
                deployments=registry,
                requirements=req,
            )
        )
    )
    offline = replay(stored)
    assert (offline.chosen, offline.reason_code, offline.ranked, offline.excluded) == (
        chosen,
        online.decision.reason_code,
        online.decision.ranked,
        online.excluded,
    )


def test_replay_of_a_raw_non_canonical_definition_matches_online() -> None:
    """A definition as an operator wrote it (defaults omitted) replays identically."""
    raw = {"strategy": "cheapest", "candidates": ["m/a", "m/b"]}
    route = parse_policy("raw", 1, raw)
    registry = {
        "m/a": _deployment("m/a", price=Price(Decimal(2), Decimal(2))),
        "m/b": _deployment("m/b", price=Price(Decimal(1), Decimal(1))),
    }
    req = _requirements()
    online = select_model(requested="raw", route=route, deployments=registry, requirements=req)
    stored = json.loads(
        json.dumps(
            snapshot(
                requested="raw",
                route=route,
                route_definition=raw,
                deployments=registry,
                requirements=req,
            )
        )
    )
    offline = replay(stored)
    assert offline.chosen == online.decision.chosen == "m/b"
    assert offline.ranked == online.decision.ranked == ("m/b", "m/a")


@settings(max_examples=500)
@given(registries, requirements, policies())
def test_cheapest_chooses_a_minimum_cost_candidate(
    registry: dict[str, Deployment], req: Requirements, route: RoutePolicy
) -> None:
    route = parse_policy(
        route.name, route.version, policy_definition(route) | {"strategy": "cheapest", "rules": []}
    )
    result = select_model(requested="x", route=route, deployments=registry, requirements=req)
    if result.decision.chosen is None:
        return
    out = req.requested_output_tokens or route.preferences.assumed_output_tokens

    def cost(alias: str) -> float:
        price = registry[alias].price
        assert price is not None
        return (
            float(price.input_per_mtok) * req.estimated_input_tokens
            + float(price.output_per_mtok) * out
        )

    best = cost(result.decision.chosen)
    for name in route.candidates:
        if name in registry and _hard_constraints_hold(registry[name], req, route):
            assert best <= cost(name)


@settings(max_examples=300)
@given(policies())
def test_policy_definition_round_trips(policy: RoutePolicy) -> None:
    assert parse_policy(policy.name, policy.version, policy_definition(policy)) == policy


# --- Deterministic examples ------------------------------------------------------------------


def _rule_policy() -> RoutePolicy:
    return parse_policy(
        "support",
        2,
        {
            "strategy": "rule",
            "candidates": ["m/small", "m/large", "m/private"],
            "default_model": "m/small",
            "rules": [
                {
                    "name": "sensitive",
                    "when": {"classification_at_least": "zdr"},
                    "targets": ["m/private"],
                },
                {"name": "long", "when": {"min_input_tokens": 4000}, "targets": ["m/large"]},
            ],
        },
    )


def _rule_registry() -> dict[str, Deployment]:
    return {
        "m/small": _deployment("m/small", context_window=4096),
        "m/large": _deployment("m/large", context_window=128000),
        "m/private": _deployment("m/private", privacy_tier=PrivacyTier.ZDR, region="eu"),
    }


@pytest.mark.parametrize(
    ("req", "chosen", "reason"),
    [
        (_requirements(), "m/small", "default_model"),
        (_requirements(estimated_input_tokens=6000), "m/large", "rule_match"),
        (_requirements(classification=PrivacyTier.ZDR), "m/private", "rule_match"),
        # The sensitive rule matches but its only target is outside the allowed regions; the
        # large-input rule does not match; the default is public-tier -> fail closed.
        (
            _requirements(classification=PrivacyTier.ZDR, allowed_regions=("us",)),
            None,
            "no_eligible_model",
        ),
    ],
)
def test_rule_route_examples(req: Requirements, chosen: str | None, reason: str) -> None:
    result = select_model(
        requested="support", route=_rule_policy(), deployments=_rule_registry(), requirements=req
    )
    assert (result.decision.chosen, result.decision.reason_code) == (chosen, reason)
    assert result.decision.policy_version == "support@v2"


def test_static_route_takes_the_first_eligible_candidate_in_order() -> None:
    policy = parse_policy("s", 1, {"strategy": "static", "candidates": ["m/a", "m/b"]})
    registry = {"m/a": _deployment("m/a", enabled=False), "m/b": _deployment("m/b")}
    result = select_model(
        requested="s", route=policy, deployments=registry, requirements=_requirements()
    )
    assert (result.decision.chosen, result.excluded) == ("m/b", {"m/a": "disabled"})


def test_cheapest_breaks_ties_by_preferred_region_then_declared_order() -> None:
    policy = parse_policy(
        "c",
        1,
        {
            "strategy": "cheapest",
            "candidates": ["m/a", "m/b", "m/c"],
            "preferences": {"prefer_regions": ["us"]},
        },
    )
    registry = {
        "m/a": _deployment("m/a", region="eu"),
        "m/b": _deployment("m/b", region="us"),
        "m/c": _deployment("m/c", region="us"),
    }
    result = select_model(
        requested="c", route=policy, deployments=registry, requirements=_requirements()
    )
    assert result.decision.ranked == ("m/b", "m/c", "m/a")


def test_tenant_allow_list_excludes_before_the_key_allow_list() -> None:
    req = _requirements(tenant_allowed_models=("m/b",), key_allowed_models=("m/a",))
    assert exclusion(_deployment("m/a"), req) is not None
    assert str(exclusion(_deployment("m/a"), req)) == "not_allowed_for_tenant"
    assert str(exclusion(_deployment("m/b"), req)) == "not_allowed_for_key"


# --- Adversarial policy definitions ----------------------------------------------------------


@pytest.mark.parametrize(
    "definition",
    [
        {"strategy": "knn", "candidates": ["m/a"]},  # learned routing stays out of production
        {"strategy": "logistic", "candidates": ["m/a"]},
        {"strategy": None, "candidates": ["m/a"]},
        {"strategy": "static", "candidates": []},
        {"strategy": "static", "candidates": ["m/a", "m/a"]},
        {"strategy": "static", "candidates": ["m/a'; DROP TABLE nexus.route; --"]},
        {"strategy": "static", "candidates": [1]},
        {"strategy": "static", "candidates": "m/a"},
        {"strategy": "static", "candidates": ["m/a"], "default_model": "m/b"},
        {"strategy": "static", "candidates": ["m/a"], "unexpected": True},
        {"strategy": "static", "candidates": ["m/a"], "rules": [{"name": "r", "targets": ["m/a"]}]},
        {"strategy": "rule", "candidates": ["m/a"]},  # no rules and no default
        {"strategy": "rule", "candidates": ["m/a"], "rules": [{"name": "r", "targets": ["m/x"]}]},
        {
            "strategy": "rule",
            "candidates": ["m/a"],
            "rules": [{"name": "r", "targets": ["m/a"], "when": {"min_input_tokens": True}}],
        },
        {
            "strategy": "rule",
            "candidates": ["m/a"],
            "rules": [
                {"name": "r", "targets": ["m/a"], "when": {"classification_at_least": "top"}}
            ],
        },
        {
            "strategy": "rule",
            "candidates": ["m/a"],
            "rules": [{"name": "r", "targets": ["m/a"], "when": {"content_contains": "x"}}],
        },
        {
            "strategy": "cheapest",
            "candidates": ["m/a"],
            "preferences": {"assumed_output_tokens": 0},
        },
        {"strategy": "cheapest", "candidates": ["m/a"], "preferences": {"weights": {}}},
        {"strategy": "static", "candidates": ["m/a"] * 40},
    ],
)
def test_invalid_definitions_are_rejected(definition: dict[str, Any]) -> None:
    with pytest.raises(PolicyError):
        parse_policy("route", 1, definition)


@pytest.mark.parametrize("name", ["", "-lead", "has space", "x" * 129, "ünicode"])
def test_invalid_route_names_are_rejected(name: str) -> None:
    with pytest.raises(PolicyError):
        parse_policy(name, 1, {"strategy": "static", "candidates": ["m/a"]})


def test_snapshot_is_content_free_and_versioned() -> None:
    registry = _rule_registry()
    data = snapshot(
        requested="support",
        route=_rule_policy(),
        route_definition=policy_definition(_rule_policy()),
        deployments=registry,
        requirements=_requirements(),
    )
    text = json.dumps(data)
    assert "example.invalid" not in text  # endpoints are not decision inputs
    assert data["v"] == 1
    with pytest.raises(ValueError, match="snapshot version"):
        from_snapshot(data | {"v": 99})


def test_mismatches_detects_a_tampered_record() -> None:
    policy = _rule_policy()
    inputs = snapshot(
        requested="support",
        route=policy,
        route_definition=policy_definition(policy),
        deployments=_rule_registry(),
        requirements=_requirements(),
    )
    rank = {m: i + 1 for i, m in enumerate(replay(inputs).ranked)}
    record = {
        "chosen": "m/small",
        "reason_code": "default_model",
        "strategy": "rule",
        "policy_version": "support@v2",
        "candidates": [
            {"model": "m/small", "status": "eligible", "rank": rank.get("m/small")},
            {"model": "m/large", "status": "eligible", "rank": rank.get("m/large")},
            {"model": "m/private", "status": "privacy_tier"},
        ],
        "inputs": inputs,
    }
    # m/private is zdr-tier, which may receive public content: it is eligible, not excluded.
    # Marking it excluded also drops it from the recorded ranking.
    assert mismatches(record) == ["excluded", "ranked"]
    record["candidates"][2] = {
        "model": "m/private",
        "status": "eligible",
        "rank": rank["m/private"],
    }
    assert mismatches(record) == []
    assert mismatches(record | {"chosen": "m/large"}) == ["chosen"]
    record["candidates"][0]["rank"], record["candidates"][1]["rank"] = (
        record["candidates"][1]["rank"],
        record["candidates"][0]["rank"],
    )
    assert mismatches(record) == ["ranked"]


# --- Shadow evaluation (M7) -------------------------------------------------------------------


@settings(max_examples=1000)
@given(registries, requirements, policies(), policies(), st.sampled_from(ALIASES))
def test_a_shadow_decision_never_relaxes_a_constraint_or_changes_the_live_one(
    registry: dict[str, Deployment],
    req: Requirements,
    live_route: RoutePolicy,
    shadow_route: RoutePolicy,
    requested: str,
) -> None:
    primary = select_model(
        requested=requested, route=live_route, deployments=registry, requirements=req
    )
    before = primary.decision
    shadow = shadow_decision(
        name="s",
        policy=shadow_route,
        requested=requested,
        deployments=registry,
        requirements=req,
        primary=primary,
    )
    assert primary.decision == before  # the live decision is untouched
    if shadow["chosen"] is not None:
        assert shadow["chosen"] in shadow_route.candidates
        assert _hard_constraints_hold(registry[shadow["chosen"]], req, shadow_route)
    assert shadow["agreement"] == (shadow["chosen"] == before.chosen)
    if shadow["predicted_cost_delta_usd"] is not None:
        assert shadow["chosen"] is not None
        assert before.chosen is not None
    assert set(shadow) == {
        "name",
        "policy_version",
        "strategy",
        "chosen",
        "reason_code",
        "agreement",
        "predicted_cost_delta_usd",
        "excluded",
    }


def test_shadow_sampling_is_deterministic_and_close_to_the_rate() -> None:
    ids = [uuid.UUID(int=i) for i in range(20_000)]
    hits = [shadow_sampled("s", i, 0.1) for i in ids]
    assert hits == [shadow_sampled("s", i, 0.1) for i in ids]
    assert 0.09 < sum(hits) / len(ids) < 0.11
    assert all(shadow_sampled("s", i, 1.0) for i in ids[:100])
    assert hits != [shadow_sampled("other", i, 0.1) for i in ids]
