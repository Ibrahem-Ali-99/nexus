"""Fetch, verify and safely extract the LLMRouterBench performance-cost subset.

Reproducibility: the archive is pinned to a Hugging Face commit and a SHA-256 published in the
repository's LFS metadata; extraction refuses anything that fails verification. Extraction uses
``tarfile``'s ``data`` filter (no absolute paths, links, devices or path traversal) and only
writes the datasets/splits/models of the authors' performance-cost configuration.

Usage: ``uv run python scripts/fetch_llmrouterbench.py [--data-dir data]``
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tarfile
import urllib.request
from pathlib import Path

from nexus.evaluation.data import LLMROUTERBENCH_DATASET_SPLITS as DATASET_SPLITS
from nexus.evaluation.data import LLMROUTERBENCH_MODELS as MODELS

REPO_COMMIT = "b95870f9e60c589e82f7972c91ffa8de9ca89f85"
ARCHIVE_URL = (
    "https://huggingface.co/datasets/NPULH/LLMRouterBench/resolve/"
    f"{REPO_COMMIT}/bench-release.tar.gz"
)
ARCHIVE_SHA256 = "b79f8cde1a6f029c2efa663a3a3b6f7748defb22341fe59f328cebef6648c8f1"
ARCHIVE_BYTES = 1_283_503_080

CHUNK = 1 << 20
COMMITTED_MANIFEST = (
    Path(__file__).resolve().parents[1] / "data" / "manifests" / "llmrouterbench.json"
)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def download(target: Path) -> None:
    if not ARCHIVE_URL.startswith("https://"):
        msg = "refusing non-HTTPS download"
        raise RuntimeError(msg)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".partial")
    print(f"downloading {ARCHIVE_URL} ({ARCHIVE_BYTES / 1e9:.2f} GB)", flush=True)
    # Redirects are followed; integrity rests on the SHA-256 check in main(), not on the host.
    with urllib.request.urlopen(ARCHIVE_URL, timeout=60) as response, partial.open("wb") as out:  # noqa: S310 (HTTPS asserted above)
        while block := response.read(CHUNK):
            out.write(block)
    partial.replace(target)


# Upstream directory names that differ from the model id used everywhere else in the release.
# Verified against the ``model_name`` field inside the files by the loader.
DIRECTORY_ALIASES: dict[str, str] = {"qwen3-235b-a22b-thinking": "qwen3-235b-a22b-thinking-2507"}
# Datasets stored without a split directory: bench-release/<dataset>/<model>/<file>.json
SPLITLESS_DATASETS = frozenset({"arenahard"})


def wanted(member_name: str) -> bool:
    parts = member_name.split("/")
    if parts[0] != "bench-release" or not parts[-1].endswith(".json"):
        return False
    if len(parts) == 5:  # bench-release/<dataset>/<split>/<model>/<file>.json
        dataset, split, model = parts[1], parts[2], parts[3]
        split_ok = DATASET_SPLITS.get(dataset) == split
    elif len(parts) == 4 and parts[1] in SPLITLESS_DATASETS:
        dataset, model = parts[1], parts[2]
        split_ok = dataset in DATASET_SPLITS
    else:
        return False
    return split_ok and DIRECTORY_ALIASES.get(model, model) in MODELS


def extract(archive: Path, destination: Path) -> list[str]:
    destination.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    with tarfile.open(archive, mode="r:gz") as tar:
        for member in tar:
            if member.isfile() and wanted(member.name):
                tar.extract(member, path=destination, filter="data")
                extracted.append(member.name)
    return sorted(extracted)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    raw = args.data_dir / "raw" / "llmrouterbench"
    archive = raw / "bench-release.tar.gz"
    if not archive.exists():
        download(archive)
    actual = sha256_of(archive)
    if actual != ARCHIVE_SHA256 or archive.stat().st_size != ARCHIVE_BYTES:
        print(
            f"archive verification failed (SHA-256 {actual}, {archive.stat().st_size} bytes); "
            f"delete {archive} and rerun",
            file=sys.stderr,
        )
        return 1
    print("archive SHA-256 verified", flush=True)
    files = extract(archive, raw / "extracted")
    manifest = {
        "source": "NPULH/LLMRouterBench (Hugging Face dataset)",
        "repo_commit": REPO_COMMIT,
        "archive_url": ARCHIVE_URL,
        "archive_sha256": ARCHIVE_SHA256,
        "selection": {"dataset_splits": DATASET_SPLITS, "models": list(MODELS)},
        "files": {name: sha256_of(raw / "extracted" / name) for name in files},
        "directory_aliases": DIRECTORY_ALIASES,
    }
    out = raw / "extracted" / "manifest.local.json"
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    committed = json.loads(COMMITTED_MANIFEST.read_text(encoding="utf-8"))["files_sha256"]
    if manifest["files"] != committed:
        print(
            f"extracted files differ from {COMMITTED_MANIFEST} "
            f"({len(files)} extracted, {len(committed)} expected)",
            file=sys.stderr,
        )
        return 1
    print(f"extracted and verified {len(files)} files against {COMMITTED_MANIFEST.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
