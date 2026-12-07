from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from nexus.embedding.onnx import (
    MINILM_L6_V2,
    ModelIntegrityError,
    OnnxSentenceEmbedder,
    verify_model_files,
)

MODEL_DIR = Path("data/cache/models/all-MiniLM-L6-v2")


def test_missing_model_files_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ModelIntegrityError, match="missing model file"):
        verify_model_files(tmp_path, MINILM_L6_V2)


def test_tampered_model_file_is_rejected(tmp_path: Path) -> None:
    spec = replace(MINILM_L6_V2, files_sha256={"model.onnx": "0" * 64})
    (tmp_path / "model.onnx").write_bytes(b"not the model")
    with pytest.raises(ModelIntegrityError, match="does not match"):
        verify_model_files(tmp_path, spec)


@pytest.mark.data
@pytest.mark.skipif(not MODEL_DIR.is_dir(), reason="embedding model not fetched")
def test_embeddings_are_normalised_deterministic_and_semantic() -> None:
    embedder = OnnxSentenceEmbedder(MODEL_DIR)
    texts = ["How do I reverse a list in Python?", "Python: reverse a list", "Capital of France?"]
    first = embedder.embed(texts, batch_size=2)
    assert first.shape == (3, 384)
    np.testing.assert_allclose(np.linalg.norm(first, axis=1), 1.0, atol=1e-5)
    np.testing.assert_allclose(embedder.embed(texts), first, atol=1e-5)  # batching-invariant
    similarity = first @ first.T
    assert similarity[0, 1] > 0.9
    assert similarity[0, 2] < 0.3
    with pytest.raises(ValueError, match="batch_size"):
        embedder.embed(texts, batch_size=0)
