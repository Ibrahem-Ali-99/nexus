"""Fetch the pinned sentence-embedding model files once and verify their SHA-256.

Usage: ``uv run python scripts/fetch_embedding_model.py [--data-dir data]``
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

from nexus.embedding.onnx import MINILM_L6_V2, ModelIntegrityError, verify_model_files

REMOTE_PATHS = {"model.onnx": "onnx/model.onnx", "tokenizer.json": "tokenizer.json"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    spec = MINILM_L6_V2
    target = args.data_dir / "cache" / "models" / spec.name.split("/")[-1]
    target.mkdir(parents=True, exist_ok=True)
    base = f"https://huggingface.co/{spec.name}/resolve/{spec.revision}"
    for filename, remote in REMOTE_PATHS.items():
        path = target / filename
        if path.exists():
            continue
        url = f"{base}/{remote}"
        print(f"downloading {url}")
        partial = path.with_suffix(path.suffix + ".partial")
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 (fixed HTTPS URL)
            partial.write_bytes(response.read())
        partial.replace(path)
    try:
        verify_model_files(target, spec)
    except ModelIntegrityError as error:
        print(f"verification failed: {error}; delete the file and rerun", file=sys.stderr)
        return 1
    print(f"verified {spec.name}@{spec.revision[:10]} in {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
