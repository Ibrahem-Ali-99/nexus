"""The evaluation gate on route activation (ADR-025): binding, staleness and verdict policy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nexus.policy.activation_gate import GateRejectedError, check_evidence
from nexus.routing.routes import parse_policy, policy_definition, route_fingerprint

NOW = datetime(2026, 12, 8, tzinfo=UTC)
AGE = timedelta(days=30)
OLD = {"strategy": "static", "candidates": ["a"], "default_model": "a"}
NEW = {"strategy": "cheapest", "candidates": ["a", "b"], "default_model": "a"}


def fp(definition: dict[str, Any]) -> str:
    return route_fingerprint(parse_policy("r", 1, definition))


def run(
    verdict: str = "pass", *, registered: datetime = NOW, schema: int = 1, **report: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "gate_schema": schema,
        "thresholds": {"max_quality_drop": 0.02},
        "baseline": "current",
        "route_fingerprints": {"current": fp(OLD), "candidate": fp(NEW)},
        "comparisons": {"candidate": {"verdict": verdict}},
        "config_fingerprint": "c" * 64,
    }
    body.update(report)
    return {
        "run_id": "eval-x",
        "dataset_fingerprint": "d" * 64,
        "registered_at": registered.isoformat(),
        "report": body,
    }


def check(r: dict[str, Any], *, active: str | None = None) -> Any:
    return check_evidence(
        r, candidate_fingerprint=fp(NEW), active_fingerprint=active, now=NOW, max_age=AGE
    )


def test_passing_run_bound_to_the_version_and_active_baseline_is_approved() -> None:
    evidence = check(run(), active=fp(OLD))
    assert evidence.arm == "candidate"
    assert evidence.audit()["route_fingerprint"] == fp(NEW)
    assert evidence.audit()["dataset_fingerprint"] == "d" * 64


@pytest.mark.parametrize(
    ("verdict", "reason"), [("regression", "regression"), ("inconclusive", "inconclusive")]
)
def test_regressing_and_inconclusive_evidence_is_rejected(verdict: str, reason: str) -> None:
    with pytest.raises(GateRejectedError) as error:
        check(run(verdict), active=fp(OLD))
    assert error.value.reason == reason


def test_stale_run_is_rejected() -> None:
    with pytest.raises(GateRejectedError) as error:
        check(run(registered=NOW - AGE - timedelta(seconds=1)))
    assert error.value.reason == "stale"


def test_older_schema_and_quality_blind_runs_are_incompatible() -> None:
    for bad in (run(schema=0), run(thresholds={"max_quality_drop": None})):
        with pytest.raises(GateRejectedError) as error:
            check(bad)
        assert error.value.reason == "incompatible"


def test_run_of_another_version_is_unbound() -> None:
    other = run(route_fingerprints={"current": fp(OLD), "candidate": fp(OLD)})
    with pytest.raises(GateRejectedError) as error:
        check(other)
    assert error.value.reason == "unbound"


def test_the_baseline_arm_itself_never_approves() -> None:
    r = run(baseline="candidate")
    with pytest.raises(GateRejectedError) as error:
        check(r)
    assert error.value.reason == "unbound"


def test_baseline_must_be_the_currently_active_version() -> None:
    with pytest.raises(GateRejectedError) as error:
        check(run(), active=fp({"strategy": "static", "candidates": ["z"], "default_model": "z"}))
    assert error.value.reason == "baseline"


def test_first_activation_accepts_a_model_baseline() -> None:
    r = run(route_fingerprints={"candidate": fp(NEW)}, baseline="gpt")
    assert check(r, active=None).baseline == "gpt"


def test_fingerprint_ignores_name_and_version_but_not_definition() -> None:
    a = parse_policy("eval/arm", 1, NEW)
    b = parse_policy("prod/route", 7, policy_definition(a))
    assert route_fingerprint(a) == route_fingerprint(b)
    assert route_fingerprint(a) != fp(OLD)


@given(st.sampled_from(["pass", "regression", "inconclusive", None, "PASS"]))
def test_only_an_exact_pass_is_ever_approved(verdict: str | None) -> None:
    r = run()
    r["report"]["comparisons"]["candidate"]["verdict"] = verdict
    if verdict == "pass":
        assert check(r, active=fp(OLD)).run_id == "eval-x"
    else:
        with pytest.raises(GateRejectedError):
            check(r, active=fp(OLD))
