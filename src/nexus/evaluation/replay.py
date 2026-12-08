"""Offline replay of persisted routing decisions (M3a online/offline parity).

A decision record stores the snapshot of everything the gateway's selection read
(``nexus.policy.selection.snapshot``). Replaying it through the same pure ``select_model`` must
reproduce the recorded choice, reason, policy version, exclusions and ranking exactly; any
difference is either a code change in routing (expected after an upgrade, and worth
reviewing) or a defect.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from nexus.policy.selection import from_snapshot, select_model


@dataclass(frozen=True)
class ReplayResult:
    chosen: str | None
    reason_code: str
    strategy: str
    policy_version: str
    excluded: dict[str, str]
    ranked: tuple[str, ...]


def replay(inputs: Mapping[str, Any]) -> ReplayResult:
    requested, route, deployments, requirements = from_snapshot(inputs)
    selection = select_model(
        requested=requested, route=route, deployments=deployments, requirements=requirements
    )
    d = selection.decision
    return ReplayResult(
        d.chosen, d.reason_code, d.strategy, d.policy_version, selection.excluded, d.ranked
    )


def mismatches(record: Mapping[str, Any]) -> list[str]:
    """Fields where replaying a stored decision record disagrees with what was recorded."""
    result = replay(record["inputs"])
    recorded_excluded = {
        c["model"]: c["status"] for c in record["candidates"] if c["status"] != "eligible"
    }
    recorded_ranked = sorted(
        (c["rank"], c["model"])
        for c in record["candidates"]
        if c["status"] == "eligible" and c.get("rank") is not None
    )
    diffs = []
    for name, recorded, replayed in (
        ("chosen", record["chosen"], result.chosen),
        ("reason_code", record["reason_code"], result.reason_code),
        ("strategy", record["strategy"], result.strategy),
        ("policy_version", record["policy_version"], result.policy_version),
        ("excluded", recorded_excluded, result.excluded),
        ("ranked", tuple(m for _, m in recorded_ranked), result.ranked),
    ):
        if recorded != replayed:
            diffs.append(name)
    return diffs
