"""Versioned evaluation datasets (M7).

A dataset is immutable once versioned: its identity is ``name@version`` plus a SHA-256
fingerprint over everything an experiment reads. Configurations may pin the fingerprint; a
dataset whose content no longer matches is refused, so a run can always be tied to the exact
data it used.

Two kinds:

* **JSONL** (``manifest.json`` + ``items.jsonl``): items with chat messages, a reference and
  a family, for live executors (an OpenAI-compatible endpoint). The manifest names the licence
  and pins the items file hash.
* **Precomputed** (LLMRouterBench, AutoBench): per item and model, a recorded score, cost and
  token counts. Experiments over them make no model calls at all. Prompts stay in memory (for
  token features) and are never written to artefacts.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from nexus.evaluation.data import RoutingDataset

NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_ITEMS = 100_000


class DatasetError(ValueError):
    pass


@dataclass(frozen=True)
class DatasetItem:
    id: str
    family: str
    messages: tuple[Mapping[str, Any], ...] = ()
    reference: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Precomputed:
    """Recorded outcomes: row = item (dataset order), column = model."""

    models: tuple[str, ...]
    scores: np.ndarray
    costs: np.ndarray
    prompt_tokens: np.ndarray
    completion_tokens: np.ndarray

    def column(self, model: str) -> int:
        try:
            return self.models.index(model)
        except ValueError:
            msg = f"model {model!r} is not in the dataset; known: {list(self.models)}"
            raise DatasetError(msg) from None


@dataclass(frozen=True)
class EvalDataset:
    name: str
    version: str
    licence: str
    source: str
    items: tuple[DatasetItem, ...]
    precomputed: Precomputed | None = None

    def __post_init__(self) -> None:
        if not NAME.fullmatch(self.name) or not NAME.fullmatch(self.version):
            msg = "dataset name and version must match [a-z0-9][a-z0-9._-]{0,63}"
            raise DatasetError(msg)
        if not self.items or len(self.items) > MAX_ITEMS:
            msg = f"a dataset needs 1..{MAX_ITEMS} items"
            raise DatasetError(msg)
        if len({i.id for i in self.items}) != len(self.items):
            raise DatasetError("duplicate item ids")
        if self.precomputed is not None and self.precomputed.scores.shape[0] != len(self.items):
            raise DatasetError("precomputed outcomes do not match the items")

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        for item in self.items:
            digest.update(
                json.dumps(
                    [item.id, item.family, list(item.messages), item.reference, item.metadata],
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")
            )
        p = self.precomputed
        if p is not None:
            digest.update(json.dumps(list(p.models)).encode("utf-8"))
            for matrix in (p.scores, p.costs, p.prompt_tokens, p.completion_tokens):
                digest.update(np.ascontiguousarray(matrix, dtype=np.float64).tobytes())
        return digest.hexdigest()

    def families(self) -> list[str]:
        return sorted({i.family for i in self.items})


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_jsonl(manifest_path: Path) -> EvalDataset:
    """A JSONL dataset; the items file must match the hash pinned in its manifest."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for key in ("name", "version", "licence", "source", "items", "items_sha256"):
        if not isinstance(manifest.get(key), str):
            msg = f"manifest {manifest_path}: missing {key!r}"
            raise DatasetError(msg)
    items_path = (manifest_path.parent / manifest["items"]).resolve()
    if manifest_path.parent.resolve() not in items_path.parents:
        raise DatasetError("the items file must sit next to its manifest")
    if _file_sha256(items_path) != manifest["items_sha256"]:
        msg = f"{items_path.name} does not match items_sha256 in the manifest (changed data?)"
        raise DatasetError(msg)
    items: list[DatasetItem] = []
    for number, line in enumerate(items_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            messages = raw["messages"]
            if not isinstance(messages, list) or not all(
                isinstance(m, dict) and isinstance(m.get("content"), str) for m in messages
            ):
                raise TypeError("messages")
            items.append(
                DatasetItem(
                    id=str(raw["id"]),
                    family=str(raw.get("family", "default")),
                    messages=tuple(messages),
                    reference=raw.get("reference"),
                    metadata=dict(raw.get("metadata") or {}),
                )
            )
        except (ValueError, KeyError, TypeError) as error:
            msg = f"{items_path.name}:{number}: invalid item ({error})"
            raise DatasetError(msg) from error
    return EvalDataset(
        manifest["name"], manifest["version"], manifest["licence"], manifest["source"],
        tuple(items),
    )  # fmt: skip


def from_routing_dataset(
    dataset: RoutingDataset,
    *,
    name: str,
    version: str,
    licence: str,
    source: str,
    sample: int | None = None,
    seed: int = 0,
) -> EvalDataset:
    """A precomputed dataset from a loaded routing matrix; ``sample`` items drawn without
    replacement with ``seed`` (deterministic), in dataset order."""
    rows = np.arange(dataset.n_items)
    if sample is not None and sample < dataset.n_items:
        rng = np.random.default_rng(seed)
        rows = np.sort(rng.choice(rows, size=sample, replace=False))
    items = tuple(DatasetItem(id=dataset.item_ids[i], family=dataset.sources[i]) for i in rows)
    precomputed = Precomputed(
        models=dataset.models,
        scores=dataset.scores[rows],
        costs=dataset.costs[rows],
        prompt_tokens=dataset.prompt_tokens[rows],
        completion_tokens=dataset.completion_tokens[rows],
    )
    return EvalDataset(name, version, licence, source, items, precomputed)


def write_jsonl(
    directory: Path, *, name: str, version: str, licence: str, source: str,
    items: list[dict[str, Any]],
) -> Path:  # fmt: skip
    """Create a versioned JSONL dataset (manifest pins the items hash). Refuses to overwrite."""
    directory.mkdir(parents=True, exist_ok=False)
    items_path = directory / "items.jsonl"
    items_path.write_text(
        "".join(json.dumps(item, sort_keys=True) + "\n" for item in items),
        encoding="utf-8",
        newline="\n",  # the pinned hash must not depend on the platform's line endings
    )
    manifest = {
        "name": name,
        "version": version,
        "licence": licence,
        "source": source,
        "items": "items.jsonl",
        "items_sha256": _file_sha256(items_path),
    }
    path = directory / "manifest.json"
    path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    return path
