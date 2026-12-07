from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.evaluation.splits import Split, assign_splits, cluster_items, normalise_prompt

FRACTIONS = {
    Split.TRAIN: 0.45,
    Split.DEV: 0.15,
    Split.CALIB: 0.15,
    Split.TEST: 0.15,
    Split.SEALED: 0.10,
}


def unit(vectors: list[list[float]]) -> np.ndarray:
    array = np.array(vectors, dtype=np.float32)
    return array / np.linalg.norm(array, axis=1, keepdims=True)


def test_normalise_prompt_collapses_case_whitespace_and_unicode_forms() -> None:
    assert normalise_prompt("  Hello\n\tWORLD ") == normalise_prompt("hello world")
    assert normalise_prompt("ﬁle") == normalise_prompt("file")  # NFKC ligature


def test_exact_duplicates_and_near_duplicates_share_a_cluster_transitively() -> None:
    prompts = ["What is 2+2?", "what is 2+2? ", "a", "b", "c"]
    embeddings = unit([[1, 0, 0], [0, 1, 0], [0, 0, 1], [0.0, 0.05, 1], [0, 0.1, 1]])
    clusters = cluster_items(prompts, embeddings, threshold=0.99, block_size=2)
    assert clusters[0] == clusters[1] == 0
    assert clusters[2] == clusters[3] == clusters[4] == 2  # chained single linkage


def test_cluster_ids_do_not_depend_on_block_size() -> None:
    rng = np.random.default_rng(0)
    embeddings = unit(rng.normal(size=(60, 4)).tolist())
    prompts = [f"p{i}" for i in range(60)]
    reference = cluster_items(prompts, embeddings, threshold=0.9, block_size=60)
    for block in (1, 7, 16):
        np.testing.assert_array_equal(cluster_items(prompts, embeddings, 0.9, block), reference)


@pytest.mark.parametrize("threshold", [0.0, 1.5])
def test_cluster_threshold_is_validated(threshold: float) -> None:
    with pytest.raises(ValueError, match="threshold"):
        cluster_items(["a"], unit([[1, 0]]), threshold)


@settings(max_examples=60, deadline=None)
@given(
    cluster_sizes=st.lists(st.integers(min_value=1, max_value=6), min_size=5, max_size=80),
    n_strata=st.integers(min_value=1, max_value=4),
    seed=st.integers(min_value=0, max_value=2**31),
)
def test_no_cluster_spans_two_splits_and_assignment_is_deterministic(
    cluster_sizes: list[int], n_strata: int, seed: int
) -> None:
    clusters = np.repeat(np.arange(len(cluster_sizes)), cluster_sizes)
    strata = [f"s{(c * 7) % n_strata}" for c in clusters.tolist()]
    first = assign_splits(clusters, strata, FRACTIONS, seed)
    assert first.labels == assign_splits(clusters, strata, FRACTIONS, seed).labels
    for cluster in set(clusters.tolist()):
        assert len({first.labels[i] for i in np.nonzero(clusters == cluster)[0]}) == 1
    all_indices = np.concatenate([first.indices(s) for s in Split])
    assert sorted(all_indices.tolist()) == list(range(len(clusters)))


def test_split_sizes_track_fractions_per_stratum() -> None:
    clusters = np.arange(2000)
    strata = ["a"] * 1000 + ["b"] * 1000
    assignment = assign_splits(clusters, strata, FRACTIONS, seed=1)
    for split, fraction in FRACTIONS.items():
        for stratum in ("a", "b"):
            count = sum(
                1 for i, s in enumerate(assignment.labels) if s is split and strata[i] == stratum
            )
            assert abs(count - fraction * 1000) <= 1


def test_assign_splits_validates_inputs() -> None:
    with pytest.raises(ValueError, match="sum to 1"):
        assign_splits(np.arange(3), ["a"] * 3, {Split.TRAIN: 0.5}, seed=0)
    with pytest.raises(ValueError, match="length"):
        assign_splits(np.arange(3), ["a"] * 2, FRACTIONS, seed=0)
