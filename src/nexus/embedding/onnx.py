"""CPU sentence embeddings from a local, SHA-256-verified ONNX model (ADR-018, SECURITY §9).

This module never downloads anything. Model files are fetched once by
``scripts/fetch_embedding_model.py`` and verified here on every load.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import onnxruntime as ort
from numpy.typing import NDArray
from tokenizers import Tokenizer


@dataclass(frozen=True)
class EmbeddingModelSpec:
    name: str
    revision: str
    files_sha256: dict[str, str]
    max_tokens: int
    dimension: int


MINILM_L6_V2 = EmbeddingModelSpec(
    name="sentence-transformers/all-MiniLM-L6-v2",
    revision="1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
    files_sha256={
        "model.onnx": "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
        # Public file digest, not a credential (gitleaks keys on the word "token").
        "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",  # gitleaks:allow  # noqa: E501
    },
    max_tokens=256,
    dimension=384,
)


class ModelIntegrityError(RuntimeError):
    """A model file is missing or does not match its pinned SHA-256."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def verify_model_files(directory: Path, spec: EmbeddingModelSpec) -> None:
    for filename, expected in spec.files_sha256.items():
        path = directory / filename
        if not path.is_file():
            msg = f"missing model file {path}; run scripts/fetch_embedding_model.py"
            raise ModelIntegrityError(msg)
        actual = _sha256(path)
        if actual != expected:
            msg = f"{path} SHA-256 {actual} does not match pinned {expected}"
            raise ModelIntegrityError(msg)


class OnnxSentenceEmbedder:
    """Mean-pooled, L2-normalised sentence embeddings (sentence-transformers convention)."""

    def __init__(self, directory: Path, spec: EmbeddingModelSpec = MINILM_L6_V2) -> None:
        verify_model_files(directory, spec)
        self.spec = spec
        self._tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self._tokenizer.enable_truncation(max_length=spec.max_tokens)
        self._tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")  # noqa: S106 (token, not secret)
        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._session = ort.InferenceSession(
            str(directory / "model.onnx"), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self._input_names = {i.name for i in self._session.get_inputs()}

    def embed(self, texts: list[str], batch_size: int = 64) -> NDArray[np.float32]:
        if batch_size <= 0:
            msg = "batch_size must be positive"
            raise ValueError(msg)
        out = np.empty((len(texts), self.spec.dimension), dtype=np.float32)
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            encodings = self._tokenizer.encode_batch(batch)
            ids = np.array([e.ids for e in encodings], dtype=np.int64)
            mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._input_names:
                feeds["token_type_ids"] = np.zeros_like(ids)
            hidden = self._session.run(None, feeds)[0]  # (batch, tokens, dim)
            weights = mask[..., None].astype(np.float32)
            pooled = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            out[start : start + len(batch)] = pooled / np.clip(norms, 1e-12, None)
        return out
