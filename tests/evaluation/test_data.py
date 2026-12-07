"""Loader tests on synthetic LLMRouterBench-shaped files, plus an opt-in check on the real data."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from nexus.evaluation.data import (
    LLMROUTERBENCH_DATASET_SPLITS,
    LLMROUTERBENCH_MODELS,
    DatasetValidationError,
    RoutingDataset,
    load_llmrouterbench,
)

MODELS = ("m-a", "m-b")
SPLITS = {"ds1": "test", "ds2": "test"}
REAL_ROOT = Path("data/raw/llmrouterbench/extracted/bench-release")


def record(
    index: int, *, prompt: str = "", score: float = 1.0, cost: float = 0.01, **kw: Any
) -> dict[str, Any]:
    return {
        "index": index,
        "prompt": prompt or f"question {index}",
        "score": score,
        "cost": cost,
        "prompt_tokens": kw.get("prompt_tokens", 10),
        "completion_tokens": kw.get("completion_tokens", 5),
    }


def write(  # noqa: PLR0917 (test fixture builder)
    root: Path,
    folder: str,
    dataset: str,
    model: str,
    records: list[dict[str, Any]],
    split: str = "test",
) -> None:
    directory = root / dataset / split / folder
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"dataset_name": dataset, "split": split, "model_name": model, "records": records}
    (directory / f"{model}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_loads_complete_matrix_and_uses_model_name_not_directory(tmp_path: Path) -> None:
    write(tmp_path, "m-a", "ds1", "m-a", [record(0, score=1), record(1, score=0)])
    # Directory name is misleading; the JSON model_name is authoritative.
    write(
        tmp_path, "something-else", "ds1", "m-b", [record(0, score=0, cost=0.5), record(1, score=1)]
    )
    dataset, report = load_llmrouterbench(tmp_path, {"ds1": "test"}, MODELS)
    assert dataset.item_ids == ("ds1:test:0", "ds1:test:1")
    np.testing.assert_array_equal(dataset.scores, [[1, 0], [0, 1]])
    assert dataset.costs[0, 1] == pytest.approx(0.5)
    assert report.files_read == 2
    assert report.items_kept_per_source == {"ds1": 2}


def test_drops_source_missing_a_model_and_incomplete_or_mismatched_items(tmp_path: Path) -> None:
    write(tmp_path, "m-a", "ds1", "m-a", [record(0), record(1), record(2)])
    write(tmp_path, "m-b", "ds1", "m-b", [record(0), record(1, prompt="different")])
    write(tmp_path, "m-a", "ds2", "m-a", [record(0)])
    dataset, report = load_llmrouterbench(tmp_path, SPLITS, MODELS)
    assert dataset.item_ids == ("ds1:test:0",)
    assert report.sources_dropped_missing_model == {"ds2": ["m-b"]}
    assert report.items_dropped_incomplete == {"ds1": 1}
    assert report.items_dropped_prompt_mismatch == {"ds1": 1}


def test_duplicate_dataset_model_file_is_an_error(tmp_path: Path) -> None:
    write(tmp_path, "m-a", "ds1", "m-a", [record(0)])
    write(tmp_path, "copy", "ds1", "m-a", [record(0)])
    with pytest.raises(DatasetValidationError, match="two result files"):
        load_llmrouterbench(tmp_path, {"ds1": "test"}, ("m-a",))


def test_ignores_other_splits_models_and_non_result_json(tmp_path: Path) -> None:
    write(tmp_path, "m-a", "ds1", "m-a", [record(0)])
    write(tmp_path, "m-a", "ds1", "m-a", [record(0)], split="train")
    write(tmp_path, "m-z", "ds1", "m-z", [record(0)])
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    dataset, report = load_llmrouterbench(tmp_path, {"ds1": "test"}, ("m-a",))
    assert dataset.n_items == 1
    assert report.files_ignored_other_model == 1


def test_invalid_costs_are_imputed_by_source_model_median_and_flagged(tmp_path: Path) -> None:
    write(
        tmp_path,
        "m-a",
        "ds1",
        "m-a",
        [record(0, cost=0.0, score=1), record(1, cost=0.2), record(2, cost=0.4)],
    )
    write(tmp_path, "m-b", "ds1", "m-b", [record(0), record(1), record(2, completion_tokens=-3)])
    dataset, report = load_llmrouterbench(tmp_path, {"ds1": "test"}, MODELS)
    assert dataset.costs[0, 0] == pytest.approx(0.3)
    assert dataset.scores[0, 0] == 1.0  # score of an invalid-cost record is kept
    assert dataset.completion_tokens[2, 1] == pytest.approx(5.0)
    assert dataset.cost_imputed.sum() == 2
    assert report.invalid_cost_records == {"ds1": 2}


def test_as_recorded_policy_keeps_costs_and_clamps_negative_tokens(tmp_path: Path) -> None:
    write(tmp_path, "m-a", "ds1", "m-a", [record(0, cost=0.0, completion_tokens=-3), record(1)])
    dataset, _ = load_llmrouterbench(tmp_path, {"ds1": "test"}, ("m-a",), cost_policy="as_recorded")
    assert dataset.costs[0, 0] == 0.0
    assert dataset.completion_tokens[0, 0] == 0.0
    assert not dataset.cost_imputed.any()


def test_imputation_without_any_valid_record_is_an_error(tmp_path: Path) -> None:
    write(tmp_path, "m-a", "ds1", "m-a", [record(0, cost=0.0)])
    with pytest.raises(DatasetValidationError, match="cannot impute"):
        load_llmrouterbench(tmp_path, {"ds1": "test"}, ("m-a",))


def test_missing_numeric_field_is_an_error(tmp_path: Path) -> None:
    bad = record(0)
    del bad["cost"]
    write(tmp_path, "m-a", "ds1", "m-a", [bad])
    with pytest.raises(DatasetValidationError, match="cost"):
        load_llmrouterbench(tmp_path, {"ds1": "test"}, ("m-a",))


def _dataset(**overrides: Any) -> RoutingDataset:
    base: dict[str, Any] = {
        "name": "t",
        "models": ("a", "b"),
        "item_ids": ("x", "y"),
        "sources": ("s", "s"),
        "prompts": ("p", "q"),
        "scores": np.array([[1.0, 0.0], [0.5, 1.0]]),
        "costs": np.ones((2, 2)),
        "prompt_tokens": np.ones((2, 2)),
        "completion_tokens": np.ones((2, 2)),
        "cost_imputed": np.zeros((2, 2), dtype=bool),
    }
    base.update(overrides)
    return RoutingDataset(**base)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"item_ids": ("x", "x")}, "duplicate item"),
        ({"models": ("a", "a")}, "duplicate model"),
        ({"scores": np.array([[1.5, 0.0], [0.0, 0.0]])}, r"\[0, 1\]"),
        ({"costs": np.array([[-1.0, 0.0], [0.0, 0.0]])}, "negative"),
        ({"costs": np.array([[np.nan, 0.0], [0.0, 0.0]])}, "non-finite"),
        ({"costs": np.ones((3, 2))}, "shape"),
        ({"prompts": ("p",)}, "length"),
    ],
)
def test_validation_rejects_malformed_datasets(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(DatasetValidationError, match=message):
        _dataset(**overrides)


def test_subset_and_fingerprint() -> None:
    dataset = _dataset()
    sub = dataset.subset(np.array([1]))
    assert sub.item_ids == ("y",)
    np.testing.assert_array_equal(sub.scores, [[0.5, 1.0]])
    assert dataset.fingerprint() == _dataset().fingerprint()
    assert dataset.fingerprint() != sub.fingerprint()


@pytest.mark.data
@pytest.mark.skipif(not REAL_ROOT.is_dir(), reason="LLMRouterBench not fetched")
def test_real_llmrouterbench_loads_with_expected_shape() -> None:
    dataset, report = load_llmrouterbench(
        REAL_ROOT, LLMROUTERBENCH_DATASET_SPLITS, LLMROUTERBENCH_MODELS
    )
    assert dataset.n_models == 13
    assert dataset.n_items == 12_166
    assert set(report.sources_dropped_missing_model) == {"tau2"}
