"""Loader for the second G1 suite: AutoBench Router Benchmark (ARB) 2026-10.

Pre-registered in benchmarks/protocols/m2b_g1_completion.md §1. Only ``pool.json``,
``questions.csv`` and ``matrix.csv`` are read; model answers are never used. Quality is the
judge-committee mean on a 1-5 scale mapped linearly to [0, 1]; cost is the billed USD per cell.
Every drop is counted in the load report so that data loss is visible, never silent.
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from nexus.evaluation.data import DatasetValidationError, RoutingDataset

AUTOBENCH_NAME = "autobench-arb-2026-10"
# Every file of the pinned commit that the manifest covers (README and holes are provenance only).
AUTOBENCH_FILES: tuple[str, ...] = (
    "README.md",
    "pool.json",
    "frozen_params.json",
    "questions.csv",
    "matrix.csv",
    "holes.csv",
)
SCORE_MIN, SCORE_MAX = 1.0, 5.0
SCORE_TOLERANCE = 1e-9  # upstream committee means such as 5.000000000000001


@dataclass
class AutoBenchLoadReport:
    questions: int = 0
    pool_models: int = 0
    rows_ignored_other_model: int = 0
    cells_missing_score_per_model: dict[str, int] = field(default_factory=dict)
    cells_missing_row_per_model: dict[str, int] = field(default_factory=dict)
    items_dropped_incomplete: int = 0
    items_kept_per_family: dict[str, int] = field(default_factory=dict)
    invalid_cost_cells: int = 0
    cells_missing_tokens: int = 0
    files_sha256: dict[str, str] = field(default_factory=dict)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _float(text: str, what: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError) as error:
        msg = f"{what}: not a number: {text!r}"
        raise DatasetValidationError(msg) from error
    if not np.isfinite(value):
        msg = f"{what}: non-finite value {text!r}"
        raise DatasetValidationError(msg)
    return value


def _read_questions(path: Path) -> dict[str, tuple[str, str]]:
    """prompt_id -> (question text, intended_skill), in file order."""
    questions: dict[str, tuple[str, str]] = {}
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            prompt_id, text, family = row["prompt_id"], row["question"], row["intended_skill"]
            if prompt_id in questions:
                msg = f"duplicate prompt_id {prompt_id} in questions.csv"
                raise DatasetValidationError(msg)
            if not text.strip() or not family.strip():
                msg = f"{prompt_id}: empty question or intended_skill"
                raise DatasetValidationError(msg)
            questions[prompt_id] = (text, family)
    return questions


def load_autobench(root: Path) -> tuple[RoutingDataset, AutoBenchLoadReport]:  # noqa: PLR0915 (one linear parse)
    """Complete-case item x model matrix of the 20 pool models, in questions.csv order."""
    report = AutoBenchLoadReport(
        files_sha256={name: _sha256(root / name) for name in AUTOBENCH_FILES}
    )
    pool: list[str] = json.loads((root / "pool.json").read_text(encoding="utf-8"))["answer_models"]
    if len(set(pool)) != len(pool) or not pool:
        raise DatasetValidationError("pool.json answer_models must be unique and non-empty")
    models = tuple(pool)
    column = {m: j for j, m in enumerate(models)}
    report.pool_models = len(models)

    questions = _read_questions(root / "questions.csv")
    report.questions = len(questions)

    order = list(questions)
    position = {p: i for i, p in enumerate(order)}
    shape = (len(order), len(models))
    scores = np.full(shape, np.nan)
    costs = np.zeros(shape)
    prompt_tokens = np.zeros(shape)
    completion_tokens = np.zeros(shape)
    invalid = np.zeros(shape, dtype=bool)
    seen = np.zeros(shape, dtype=bool)
    missing_score: Counter[str] = Counter()
    with (root / "matrix.csv").open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            model, prompt_id = row["model"], row["prompt_id"]
            if model not in column:
                report.rows_ignored_other_model += 1
                continue
            if prompt_id not in position:
                msg = f"matrix.csv references unknown prompt_id {prompt_id}"
                raise DatasetValidationError(msg)
            i, j = position[prompt_id], column[model]
            if seen[i, j]:
                msg = f"duplicate matrix cell ({prompt_id}, {model})"
                raise DatasetValidationError(msg)
            seen[i, j] = True
            where = f"({prompt_id}, {model})"
            if row["score"] == "":
                missing_score[model] += 1
                continue
            score = _float(row["score"], f"score {where}")
            if not SCORE_MIN - SCORE_TOLERANCE <= score <= SCORE_MAX + SCORE_TOLERANCE:
                msg = f"score {where} = {score} outside [{SCORE_MIN}, {SCORE_MAX}]"
                raise DatasetValidationError(msg)
            score = min(max(score, SCORE_MIN), SCORE_MAX)  # judge means carry float round-off
            scores[i, j] = (score - SCORE_MIN) / (SCORE_MAX - SCORE_MIN)
            costs[i, j] = _float(row["cost"], f"cost {where}")
            if row["input_tokens"] == "" or row["output_tokens"] == "":
                # Without token counts the cell's cost accounting cannot be checked: flag it
                # cost-invalid, so the primary analysis imputes it from train donors and the
                # cost study excludes it.
                report.cells_missing_tokens += 1
                invalid[i, j] = True
            else:
                prompt_tokens[i, j] = _float(row["input_tokens"], f"input_tokens {where}")
                # output_tokens includes reasoning tokens (OpenRouter completion accounting).
                completion_tokens[i, j] = _float(row["output_tokens"], f"output_tokens {where}")
    report.cells_missing_score_per_model = {m: missing_score.get(m, 0) for m in models}
    report.cells_missing_row_per_model = dict(
        zip(models, (~seen).sum(axis=0).tolist(), strict=True)
    )

    # Billed cost <= 0 is not a plausible price for a generated answer: flag for imputation.
    invalid |= costs <= 0
    complete = np.all(np.isfinite(scores), axis=1)
    report.items_dropped_incomplete = int((~complete).sum())
    rows = np.flatnonzero(complete)
    report.invalid_cost_cells = int(invalid[rows].sum())
    families = tuple(questions[order[i]][1] for i in rows.tolist())
    report.items_kept_per_family = dict(sorted(Counter(families).items()))
    dataset = RoutingDataset(
        name=AUTOBENCH_NAME,
        models=models,
        item_ids=tuple(order[i] for i in rows.tolist()),
        sources=families,
        prompts=tuple(questions[order[i]][0] for i in rows.tolist()),
        scores=scores[rows],
        costs=np.maximum(costs[rows], 0.0),
        prompt_tokens=np.maximum(prompt_tokens[rows], 0.0),
        completion_tokens=np.maximum(completion_tokens[rows], 0.0),
        cost_imputed=np.zeros((len(rows), len(models)), dtype=bool),
        cost_invalid=invalid[rows],
    )
    return dataset, report
