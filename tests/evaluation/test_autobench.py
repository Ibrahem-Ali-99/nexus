"""AutoBench loader: score mapping, complete-case rule, invalid costs and malformed input."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import pytest

from nexus.evaluation.autobench import AUTOBENCH_FILES, load_autobench
from nexus.evaluation.data import DatasetValidationError

MATRIX_FIELDS = ["prompt_id", "model", "score", "cost", "input_tokens", "output_tokens"]


def _write(root: Path, matrix: list[dict[str, str]], questions: list[tuple[str, str]]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name in AUTOBENCH_FILES:
        (root / name).write_text("x", encoding="utf-8")
    (root / "pool.json").write_text(json.dumps({"answer_models": ["m1", "m2"]}), encoding="utf-8")
    with (root / "questions.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["prompt_id", "question", "intended_skill"])
        for prompt_id, skill in questions:
            writer.writerow([prompt_id, f"Question {prompt_id}\nwith two lines", skill])
    with (root / "matrix.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=MATRIX_FIELDS)
        writer.writeheader()
        writer.writerows(matrix)
    return root


def _cell(prompt: str, model: str, score: str = "3", cost: str = "0.01") -> dict[str, str]:
    return {
        "prompt_id": prompt,
        "model": model,
        "score": score,
        "cost": cost,
        "input_tokens": "10",
        "output_tokens": "20",
    }


QUESTIONS = [("q1", "coding"), ("q2", "math"), ("q3", "math")]


def test_loads_complete_cases_and_maps_scores(tmp_path: Path) -> None:
    matrix = [
        _cell("q1", "m1", "5.000000000000001"),
        _cell("q1", "m2", "1"),
        _cell("q2", "m1", "3", cost="0"),
        _cell("q2", "m2", "2"),
        _cell("q3", "m1", ""),  # unscored: q3 is dropped
        _cell("q3", "m2", "4"),
        _cell("q1", "other", "5"),  # not a pool model: ignored
    ]
    dataset, report = load_autobench(_write(tmp_path, matrix, QUESTIONS))
    assert dataset.item_ids == ("q1", "q2")
    assert dataset.sources == ("coding", "math")
    np.testing.assert_allclose(dataset.scores, [[1.0, 0.0], [0.5, 0.25]])
    assert dataset.cost_invalid.tolist() == [[False, False], [True, False]]
    assert report.items_dropped_incomplete == 1
    assert report.rows_ignored_other_model == 1
    assert report.cells_missing_score_per_model == {"m1": 1, "m2": 0}
    assert report.cells_missing_row_per_model == {"m1": 0, "m2": 0}
    assert report.invalid_cost_cells == 1
    assert set(report.files_sha256) == set(AUTOBENCH_FILES)
    assert "\n" in dataset.prompts[0]


@pytest.mark.parametrize(
    ("matrix", "message"),
    [
        ([_cell("q1", "m1"), _cell("q1", "m1")], "duplicate matrix cell"),
        ([_cell("q9", "m1")], "unknown prompt_id"),
        ([_cell("q1", "m1", "5.1")], "outside"),
        ([_cell("q1", "m1", "nan")], "non-finite"),
        ([_cell("q1", "m1", "good")], "not a number"),
    ],
)
def test_rejects_malformed_matrix(
    tmp_path: Path, matrix: list[dict[str, str]], message: str
) -> None:
    with pytest.raises(DatasetValidationError, match=message):
        load_autobench(_write(tmp_path, matrix, QUESTIONS))


def test_rejects_duplicate_questions(tmp_path: Path) -> None:
    with pytest.raises(DatasetValidationError, match="duplicate prompt_id"):
        load_autobench(_write(tmp_path, [], [("q1", "a"), ("q1", "b")]))


def test_missing_rows_and_tokens_are_counted(tmp_path: Path) -> None:
    no_tokens = _cell("q1", "m2") | {"input_tokens": "", "output_tokens": ""}
    matrix = [_cell("q1", "m1"), no_tokens, _cell("q2", "m1")]  # (q2, m2) and q3 have no rows
    dataset, report = load_autobench(_write(tmp_path, matrix, QUESTIONS))
    assert dataset.item_ids == ("q1",)
    assert report.cells_missing_row_per_model == {"m1": 1, "m2": 2}
    assert report.cells_missing_tokens == 1
    assert dataset.cost_invalid.tolist() == [[False, True]]
