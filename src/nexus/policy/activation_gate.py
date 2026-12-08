"""The evaluation gate on route activation (M7 follow-up, ADR-025). I/O-free.

A route version may become active only with a registered evaluation run that evaluated *that*
version. The policy, in order (the first failure is the reason given):

1. **compatible**: the report carries the binding fields (``gate_schema``) and a quality gate
   (``thresholds.max_quality_drop``); older or quality-blind runs are incompatible.
2. **fresh**: the run was registered within ``max_age``.
3. **bound to the version**: a non-baseline arm's route fingerprint equals the fingerprint of
   the version being activated (canonical definition, so name and version number do not count).
4. **bound to the baseline**: when the route already has an active version, the run's baseline
   arm must be a route arm with *that* version's fingerprint: evidence against some other
   baseline says nothing about this change.
5. **passing**: every matching arm's overall verdict is ``pass``. ``regression`` is rejected,
   and so is ``inconclusive``: no evidence is not evidence of no regression.

Model-arm baselines are accepted only for a route's first activation (nothing active to
compare with). Runs are content-free and platform-wide; the check reads only verdicts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

GATE_SCHEMA = 1
PASSED = "pass"


class GateRejectedError(Exception):
    """The evidence does not support activating this route version."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason  # stable code: incompatible, stale, unbound, baseline, regression,
        self.detail = detail  # inconclusive


@dataclass(frozen=True, slots=True)
class GateEvidence:
    """What the activation is approved on; recorded in the audit details."""

    run_id: str
    arm: str
    baseline: str
    dataset_fingerprint: str
    config_fingerprint: str
    route_fingerprint: str

    def audit(self) -> dict[str, str]:
        return {
            "evaluation_run": self.run_id,
            "evaluated_arm": self.arm,
            "evaluation_baseline": self.baseline,
            "dataset_fingerprint": self.dataset_fingerprint,
            "config_fingerprint": self.config_fingerprint,
            "route_fingerprint": self.route_fingerprint,
        }


def check_evidence(
    run: Mapping[str, Any],
    *,
    candidate_fingerprint: str,
    active_fingerprint: str | None,
    now: datetime,
    max_age: timedelta,
) -> GateEvidence:
    """Approve or reject; see the module docstring for the policy."""
    report = run.get("report")
    if not isinstance(report, Mapping) or report.get("gate_schema") != GATE_SCHEMA:
        raise GateRejectedError("incompatible", "the run predates route binding; re-run it")
    thresholds = report.get("thresholds")
    if not isinstance(thresholds, Mapping) or thresholds.get("max_quality_drop") is None:
        raise GateRejectedError("incompatible", "the run has no quality gate")
    registered = run.get("registered_at")
    when = datetime.fromisoformat(registered) if isinstance(registered, str) else registered
    if not isinstance(when, datetime) or now - when > max_age:
        raise GateRejectedError("stale", f"the run is older than {max_age.days} days")
    fingerprints = report.get("route_fingerprints")
    comparisons = report.get("comparisons")
    baseline = report.get("baseline")
    if not isinstance(fingerprints, Mapping) or not isinstance(comparisons, Mapping):
        raise GateRejectedError("incompatible", "the run has no route fingerprints")
    matches = [
        arm
        for arm, fingerprint in sorted(fingerprints.items())
        if fingerprint == candidate_fingerprint and arm != baseline
    ]
    if not matches:
        raise GateRejectedError("unbound", "the run did not evaluate this route version")
    if active_fingerprint is not None and fingerprints.get(baseline) != active_fingerprint:
        raise GateRejectedError(
            "baseline", "the run's baseline is not the currently active version of this route"
        )
    verdicts = {arm: (comparisons.get(arm) or {}).get("verdict") for arm in matches}
    failed = sorted(arm for arm, v in verdicts.items() if v != PASSED)
    if failed:
        reason = "regression" if "regression" in verdicts.values() else "inconclusive"
        raise GateRejectedError(reason, f"arm(s) {', '.join(failed)}: verdict is not pass")
    return GateEvidence(
        run_id=str(run.get("run_id")),
        arm=matches[0],
        baseline=str(baseline),
        dataset_fingerprint=str(run.get("dataset_fingerprint")),
        config_fingerprint=str(report.get("config_fingerprint", "")),
        route_fingerprint=candidate_fingerprint,
    )
