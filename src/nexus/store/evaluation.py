"""Evaluation-run history in Postgres (M7, ADR-024): operator only, content-free reports."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

import asyncpg

from nexus.store.db import Database, unavailable_as_error

RUN_ID = re.compile(r"^eval-[a-z0-9-]{1,160}$")
SHA = re.compile(r"^[0-9a-f]{40}$")
FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")


class EvalRunConflictError(Exception):
    """The run is already registered."""


class EvalRunStore:
    """Registered evaluation runs (operator only). Reports are content-free summaries."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def register(self, report: Mapping[str, Any], provenance: Mapping[str, Any]) -> None:
        run_id = str(provenance.get("run_id", ""))
        if not RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must match eval-[a-z0-9-]+")
        if not SHA.fullmatch(str(provenance.get("git_sha", ""))):
            raise ValueError("git_sha must be a full commit SHA")
        if not FINGERPRINT.fullmatch(str(provenance.get("dataset_fingerprint", ""))):
            raise ValueError("dataset_fingerprint must be a sha256 hex digest")
        if provenance.get("git_dirty"):
            raise ValueError("runs from a dirty tree are not registered")
        for key in ("experiment", "dataset", "regression", "arms", "comparisons"):
            if key not in report:
                msg = f"report is missing {key!r}"
                raise ValueError(msg)
        if not 1 <= len(str(report["experiment"])) <= 128:
            raise ValueError("experiment must be 1..128 characters")
        if not 3 <= len(str(report["dataset"])) <= 130:
            raise ValueError("dataset must be 3..130 characters")
        if len(json.dumps(report)) > 1_000_000:
            raise ValueError("report exceeds 1 MB")
        try:
            async with unavailable_as_error(), self._database.operator_transaction() as conn:
                await conn.execute(
                    "INSERT INTO nexus.eval_run (run_id, experiment, dataset, dataset_fingerprint, "
                    "git_sha, regression, report) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)",
                    run_id,
                    str(report["experiment"]),
                    str(report["dataset"]),
                    provenance["dataset_fingerprint"],
                    provenance["git_sha"],
                    bool(report["regression"]),
                    json.dumps(report, sort_keys=True),
                )
        except asyncpg.UniqueViolationError as error:
            raise EvalRunConflictError("run already registered") from error

    async def list(self, *, experiment: str | None, limit: int) -> list[dict[str, Any]]:
        async with unavailable_as_error(), self._database.operator_transaction() as conn:
            rows = await conn.fetch(
                "SELECT run_id, experiment, dataset, dataset_fingerprint, git_sha, regression, "
                "registered_at FROM nexus.eval_run WHERE $1::text IS NULL OR experiment = $1 "
                "ORDER BY registered_at DESC, run_id LIMIT $2",
                experiment,
                limit,
            )
        return [{**dict(r), "registered_at": r["registered_at"].isoformat()} for r in rows]

    async def get(self, run_id: str) -> dict[str, Any] | None:
        async with unavailable_as_error(), self._database.operator_transaction() as conn:
            row = await conn.fetchrow(
                "SELECT run_id, experiment, dataset, dataset_fingerprint, git_sha, regression, "
                "report, registered_at FROM nexus.eval_run WHERE run_id = $1",
                run_id,
            )
        if row is None:
            return None
        data = dict(row)
        if isinstance(data["report"], str):
            data["report"] = json.loads(data["report"])
        data["registered_at"] = row["registered_at"].isoformat()
        return data
