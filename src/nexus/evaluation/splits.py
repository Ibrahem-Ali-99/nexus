"""Near-duplicate clustering and cluster-level, source-stratified data splits.

Leakage control (ROUTING_ENGINE_DESIGN §5, EVALUATION_STRATEGY §1.5): items are clustered by exact
normalised-prompt hash plus embedding cosine similarity, and whole clusters are assigned to one
split, so no near-duplicate pair can straddle train and evaluation data.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

import numpy as np
from numpy.typing import NDArray

IntArray = NDArray[np.intp]
_WHITESPACE = re.compile(r"\s+")


class Split(StrEnum):
    TRAIN = "train"
    DEV = "dev"
    CALIB = "calib"
    TEST = "test"
    SEALED = "sealed"


def normalise_prompt(text: str) -> str:
    return _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", text)).strip().casefold()


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = np.arange(size)

    def find(self, item: int) -> int:
        root = item
        while self.parent[root] != root:
            root = int(self.parent[root])
        while self.parent[item] != root:  # path compression
            self.parent[item], item = root, int(self.parent[item])
        return root

    def union(self, a: int, b: int) -> None:
        root_a, root_b = self.find(a), self.find(b)
        if root_a != root_b:
            self.parent[max(root_a, root_b)] = min(root_a, root_b)


def cluster_items(
    prompts: tuple[str, ...] | list[str],
    embeddings: NDArray[np.float32],
    threshold: float,
    block_size: int = 1024,
) -> IntArray:
    """Return a cluster id per item (single linkage over exact matches and cosine >= threshold).

    ``embeddings`` must be L2-normalised. Cluster ids are the smallest member index, so they are
    deterministic and independent of block size.
    """
    n = len(prompts)
    if embeddings.shape[0] != n:
        msg = "embeddings and prompts differ in length"
        raise ValueError(msg)
    if not 0.0 < threshold <= 1.0:
        msg = "threshold must lie in (0, 1]"
        raise ValueError(msg)
    groups = _UnionFind(n)
    vectors = np.asarray(embeddings, dtype=np.float64)  # float64: stable near the threshold
    first_by_hash: dict[str, int] = {}
    for index, prompt in enumerate(prompts):
        key = hashlib.sha256(normalise_prompt(prompt).encode("utf-8")).hexdigest()
        groups.union(first_by_hash.setdefault(key, index), index)
    for start in range(0, n, block_size):
        similarity = vectors[start : start + block_size] @ vectors.T
        rows, cols = np.nonzero(similarity >= threshold)
        for row, col in zip(rows.tolist(), cols.tolist(), strict=True):
            if col > start + row:
                groups.union(start + row, col)
    return np.array([groups.find(i) for i in range(n)], dtype=np.intp)


@dataclass(frozen=True)
class SplitAssignment:
    """Split label and cluster id per item, plus the fractions and seed that produced them."""

    labels: tuple[Split, ...]
    clusters: IntArray
    fractions: tuple[tuple[Split, float], ...]
    seed: int

    def indices(self, split: Split) -> IntArray:
        return np.array([i for i, s in enumerate(self.labels) if s is split], dtype=np.intp)


def assign_splits(
    clusters: IntArray,
    strata: tuple[str, ...] | list[str],
    fractions: dict[Split, float],
    seed: int,
) -> SplitAssignment:
    """Assign whole clusters to splits, stratified by the cluster's majority stratum.

    Within each stratum clusters are shuffled with ``seed`` and allocated greedily so that the
    item counts per split track ``fractions`` (largest remaining deficit first).
    """
    if not np.isclose(sum(fractions.values()), 1.0) or min(fractions.values()) < 0:
        msg = "fractions must be non-negative and sum to 1"
        raise ValueError(msg)
    if len(strata) != len(clusters):
        msg = "strata and clusters differ in length"
        raise ValueError(msg)
    members: dict[int, list[int]] = {}
    for index, cluster in enumerate(clusters.tolist()):
        members.setdefault(cluster, []).append(index)
    by_stratum: dict[str, list[int]] = {}
    for cluster, items in sorted(members.items()):
        majority = Counter(strata[i] for i in items).most_common()
        stratum = min(s for s, c in majority if c == majority[0][1])  # deterministic tie-break
        by_stratum.setdefault(stratum, []).append(cluster)

    rng = np.random.default_rng(seed)
    order = list(fractions)
    labels: list[Split | None] = [None] * len(clusters)
    for stratum in sorted(by_stratum):
        stratum_clusters = by_stratum[stratum]
        permutation = rng.permutation(len(stratum_clusters))
        total = sum(len(members[c]) for c in stratum_clusters)
        filled = dict.fromkeys(order, 0)
        for position in permutation.tolist():
            cluster = stratum_clusters[position]
            target = max(order, key=lambda s: fractions[s] * total - filled[s])
            filled[target] += len(members[cluster])
            for item in members[cluster]:
                labels[item] = target
    resolved = tuple(label for label in labels if label is not None)
    if len(resolved) != len(clusters):
        msg = "internal error: unassigned items"
        raise RuntimeError(msg)
    return SplitAssignment(
        labels=resolved,
        clusters=clusters,
        fractions=tuple((s, fractions[s]) for s in order),
        seed=seed,
    )
