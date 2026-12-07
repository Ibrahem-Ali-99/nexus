"""Canonical precomputed routing dataset and the LLMRouterBench loader.

A routing dataset is a complete item x model matrix of quality scores and costs. Items missing
for any model are dropped (pre-registered rule, EVALUATION_STRATEGY / benchmarks protocol), and
every drop is counted in the load report so that data loss is visible, never silent.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

FloatMatrix = NDArray[np.float64]
BoolMatrix = NDArray[np.bool_]
CostPolicy = Literal["impute_median", "as_recorded"]

# LLMRouterBench performance-cost suite (NPULH/LLMRouterBench @ b95870f9e6).
# Exactly the authors' config/baseline_config_performance_cost.yaml (upstream GitHub, 2026-11).
LLMROUTERBENCH_DATASET_SPLITS: dict[str, str] = {
    "aime": "hybrid",
    "livemathbench": "test",
    "gpqa": "test",
    "hle": "test",
    "livecodebench": "test",
    "mmlupro": "test_3000",
    "swe-bench": "verified",
    "simpleqa": "test",
    "tau2": "test",
    "arenahard": "test",
}
LLMROUTERBENCH_MODELS: tuple[str, ...] = (
    "claude-sonnet-4",
    "deepseek-v3-0324",
    "deepseek-v3.1-terminus",
    "deepseek-r1-0528",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gpt-5-chat",
    "gpt-5",
    "qwen3-235b-a22b-2507",
    "qwen3-235b-a22b-thinking-2507",
    "glm-4.6",
    "kimi-k2-0905",
    "intern-s1",
)


class DatasetValidationError(ValueError):
    """Raised when a dataset violates the canonical schema."""


@dataclass(frozen=True)
class RoutingDataset:
    """Complete item x model outcome matrix.

    ``scores`` are in [0, 1] (probability-of-acceptable scale), ``costs`` in USD per item.
    Prompts are kept in memory for embedding only and are never written to committed artefacts.
    """

    name: str
    models: tuple[str, ...]
    item_ids: tuple[str, ...]
    sources: tuple[str, ...]
    prompts: tuple[str, ...]
    scores: FloatMatrix
    costs: FloatMatrix
    prompt_tokens: FloatMatrix
    completion_tokens: FloatMatrix
    cost_imputed: BoolMatrix
    cost_invalid: BoolMatrix  # records whose upstream cost accounting is unreliable

    def __post_init__(self) -> None:
        self.validate()

    @property
    def n_items(self) -> int:
        return len(self.item_ids)

    @property
    def n_models(self) -> int:
        return len(self.models)

    def validate(self) -> None:
        shape = (len(self.item_ids), len(self.models))
        if len(set(self.item_ids)) != len(self.item_ids):
            raise DatasetValidationError("duplicate item ids")
        if len(set(self.models)) != len(self.models):
            raise DatasetValidationError("duplicate model ids")
        if not (len(self.sources) == len(self.prompts) == shape[0]):
            raise DatasetValidationError("sources/prompts length does not match item count")
        for label, matrix in (
            ("scores", self.scores),
            ("costs", self.costs),
            ("prompt_tokens", self.prompt_tokens),
            ("completion_tokens", self.completion_tokens),
        ):
            if matrix.shape != shape:
                raise DatasetValidationError(f"{label} has shape {matrix.shape}, expected {shape}")
            if not np.all(np.isfinite(matrix)):
                raise DatasetValidationError(f"{label} contains non-finite values")
            if np.any(matrix < 0):
                raise DatasetValidationError(f"{label} contains negative values")
        if self.cost_imputed.shape != shape or self.cost_invalid.shape != shape:
            raise DatasetValidationError("cost_imputed/cost_invalid shape mismatch")
        if np.any(self.scores > 1):
            raise DatasetValidationError("scores must lie in [0, 1]")

    def subset(self, rows: NDArray[np.intp]) -> RoutingDataset:
        """Return the dataset restricted to ``rows`` (order preserved)."""
        index = [int(i) for i in rows]
        return RoutingDataset(
            name=self.name,
            models=self.models,
            item_ids=tuple(self.item_ids[i] for i in index),
            sources=tuple(self.sources[i] for i in index),
            prompts=tuple(self.prompts[i] for i in index),
            scores=self.scores[rows],
            costs=self.costs[rows],
            prompt_tokens=self.prompt_tokens[rows],
            completion_tokens=self.completion_tokens[rows],
            cost_imputed=self.cost_imputed[rows],
            cost_invalid=self.cost_invalid[rows],
        )

    def fingerprint(self) -> str:
        """SHA-256 over ids, models, prompts, numeric matrices and the imputation mask."""
        digest = hashlib.sha256()
        digest.update(
            json.dumps([self.models, self.item_ids, self.sources, self.prompts]).encode("utf-8")
        )
        for matrix in (self.scores, self.costs, self.prompt_tokens, self.completion_tokens):
            digest.update(np.ascontiguousarray(matrix, dtype=np.float64).tobytes())
        digest.update(np.ascontiguousarray(self.cost_imputed, dtype=np.uint8).tobytes())
        digest.update(np.ascontiguousarray(self.cost_invalid, dtype=np.uint8).tobytes())
        return digest.hexdigest()


@dataclass
class LoadReport:
    """Counts of everything the loader dropped or reconciled, by reason."""

    files_read: int = 0
    files_ignored_other_model: int = 0
    items_per_source_raw: dict[str, int] = field(default_factory=dict)
    items_dropped_incomplete: dict[str, int] = field(default_factory=dict)
    items_dropped_prompt_mismatch: dict[str, int] = field(default_factory=dict)
    sources_dropped_missing_model: dict[str, list[str]] = field(default_factory=dict)
    items_kept_per_source: dict[str, int] = field(default_factory=dict)
    invalid_cost_records: dict[str, int] = field(default_factory=dict)
    files_skipped_not_selected: int = 0
    files_sha256: dict[str, str] = field(default_factory=dict)  # every *.json under root


@dataclass(frozen=True)
class _Outcome:
    prompt: str
    score: float
    cost: float
    prompt_tokens: float
    completion_tokens: float


def _as_float(record: dict[str, Any], key: str) -> float:
    value = record.get(key)
    if value is None or value == "":
        msg = f"record missing {key!r}"
        raise DatasetValidationError(msg)
    return float(value)


def load_llmrouterbench(
    root: Path,
    dataset_splits: dict[str, str],
    models: tuple[str, ...],
) -> tuple[RoutingDataset, LoadReport]:
    """Load the LLMRouterBench result files under ``root`` (the extracted ``bench-release``).

    The authoritative model id is the ``model_name`` field inside each file, not the directory
    name (upstream directory names are not always the model id). Two files claiming the same
    (dataset, model) are an error. A source benchmark with no file for some model is dropped
    entirely; within a source, items missing for any model, or whose prompt differs between
    models, are dropped.

    Records with non-positive cost, zero prompt tokens or negative completion tokens are
    unreliable *cost* measurements (failed calls or missing accounting upstream). Their score is
    kept; they are flagged in ``cost_invalid`` and kept as recorded, except that negative token
    counts are clamped to zero. Imputation needs a split (donors must come from training data
    only), so it is a separate step: :func:`impute_invalid_costs`.
    """
    report = LoadReport()
    per_source = _read_result_files(root, dataset_splits, set(models), report)
    item_ids, sources, prompts, rows = _align_items(per_source, dataset_splits, models, report)

    def matrix(attribute: str) -> FloatMatrix:
        return np.array(
            [[getattr(o, attribute) for o in row] for row in rows], dtype=np.float64
        ).reshape(len(rows), len(models))

    costs = matrix("cost")
    prompt_tokens = matrix("prompt_tokens")
    completion_tokens = matrix("completion_tokens")
    invalid = (costs <= 0) | (prompt_tokens <= 0) | (completion_tokens < 0)
    source_array = np.array(sources)
    for source in sorted(set(sources)):
        report.invalid_cost_records[source] = int(invalid[source_array == source].sum())
    completion_tokens = np.maximum(completion_tokens, 0.0)

    dataset_obj = RoutingDataset(
        name="llmrouterbench-performance-cost",
        models=models,
        item_ids=tuple(item_ids),
        sources=tuple(sources),
        prompts=tuple(prompts),
        scores=matrix("score"),
        costs=costs,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_imputed=np.zeros_like(invalid),
        cost_invalid=invalid,
    )
    return dataset_obj, report


def _read_result_files(
    root: Path, dataset_splits: dict[str, str], wanted_models: set[str], report: LoadReport
) -> dict[str, dict[str, dict[str, _Outcome]]]:
    per_source: dict[str, dict[str, dict[str, _Outcome]]] = defaultdict(dict)
    for path in sorted(root.rglob("*.json")):
        raw = path.read_bytes()
        report.files_sha256[path.relative_to(root.parent).as_posix()] = hashlib.sha256(
            raw
        ).hexdigest()
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or "records" not in payload:
            report.files_skipped_not_selected += 1
            continue
        dataset = str(payload["dataset_name"])
        split = str(payload["split"])
        model = str(payload["model_name"])
        if dataset_splits.get(dataset) != split or bool(payload.get("demo")):
            report.files_skipped_not_selected += 1
            continue
        if model not in wanted_models:
            report.files_ignored_other_model += 1
            continue
        if model in per_source[dataset]:
            msg = f"two result files claim ({dataset}, {model}): second is {path}"
            raise DatasetValidationError(msg)
        report.files_read += 1
        outcomes: dict[str, _Outcome] = {}
        for record in payload["records"]:
            index = str(record["index"])
            if index in outcomes:
                msg = f"{path}: duplicate record index {index!r}"
                raise DatasetValidationError(msg)
            prompt = str(record.get("prompt") or record.get("origin_query") or "")
            if not prompt.strip():
                msg = f"{path}: record {index!r} has no prompt"
                raise DatasetValidationError(msg)
            outcomes[index] = _Outcome(
                prompt=prompt,
                score=_as_float(record, "score"),
                cost=_as_float(record, "cost"),
                prompt_tokens=_as_float(record, "prompt_tokens"),
                completion_tokens=_as_float(record, "completion_tokens"),
            )
        per_source[dataset][model] = outcomes
    return per_source


def _align_items(
    per_source: dict[str, dict[str, dict[str, _Outcome]]],
    dataset_splits: dict[str, str],
    models: tuple[str, ...],
    report: LoadReport,
) -> tuple[list[str], list[str], list[str], list[list[_Outcome]]]:
    item_ids: list[str] = []
    sources: list[str] = []
    prompts: list[str] = []
    rows: list[list[_Outcome]] = []
    for dataset in sorted(dataset_splits):
        by_model = per_source.get(dataset, {})
        missing = sorted(set(models) - set(by_model))
        all_indices: set[str] = set().union(*(set(o) for o in by_model.values()))
        report.items_per_source_raw[dataset] = len(all_indices)
        if missing:
            report.sources_dropped_missing_model[dataset] = missing
            continue
        complete = set.intersection(*(set(by_model[m]) for m in models))
        report.items_dropped_incomplete[dataset] = len(all_indices) - len(complete)
        mismatched = 0
        kept = 0
        for index in sorted(complete, key=_natural_key):
            row = [by_model[m][index] for m in models]
            if any(o.prompt != row[0].prompt for o in row[1:]):
                mismatched += 1
                continue
            item_ids.append(f"{dataset}:{dataset_splits[dataset]}:{index}")
            sources.append(dataset)
            prompts.append(row[0].prompt)
            rows.append(row)
            kept += 1
        report.items_dropped_prompt_mismatch[dataset] = mismatched
        report.items_kept_per_source[dataset] = kept
    return item_ids, sources, prompts, rows


def impute_invalid_costs(dataset: RoutingDataset, donor_rows: NDArray[np.intp]) -> RoutingDataset:
    """Replace invalid cost records by the (source, model) median of *valid donor* records.

    ``donor_rows`` must be training rows only, so that evaluation and sealed data never influence
    any value used for fitting (leakage control). Imputed cells are flagged in ``cost_imputed``.
    """
    costs = dataset.costs.copy()
    prompt_tokens = dataset.prompt_tokens.copy()
    completion_tokens = dataset.completion_tokens.copy()
    sources = np.array(dataset.sources)
    donor = np.zeros(dataset.n_items, dtype=bool)
    donor[donor_rows] = True
    invalid = dataset.cost_invalid
    for source in sorted(set(dataset.sources)):
        in_source = sources == source
        for j, model in enumerate(dataset.models):
            bad = in_source & invalid[:, j]
            if not bad.any():
                continue
            good = in_source & donor & ~invalid[:, j]
            if not good.any():
                msg = f"no valid donor cost records for ({source}, {model}); cannot impute"
                raise DatasetValidationError(msg)
            costs[bad, j] = float(np.median(costs[good, j]))
            prompt_tokens[bad, j] = float(np.median(prompt_tokens[good, j]))
            completion_tokens[bad, j] = float(np.median(completion_tokens[good, j]))
    return replace(
        dataset,
        costs=costs,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_imputed=invalid.copy(),
    )


def _natural_key(index: str) -> tuple[int, str]:
    return (int(index), index) if index.isdigit() else (1 << 62, index)
