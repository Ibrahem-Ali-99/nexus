"""Fetch and verify the AutoBench Router Benchmark 2026-10 files used by M2b.

Every file is pinned to a Hugging Face commit and checked against the SHA-256 recorded in the
committed manifest (data/manifests/autobench_arb_2026_10.json); a mismatch deletes nothing and
fails loudly. Model answers (answers.csv) are deliberately not downloaded.

Usage: ``uv run python scripts/fetch_autobench.py [--data-dir data]``
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

from nexus.evaluation.autobench import AUTOBENCH_FILES

MANIFEST = Path(__file__).resolve().parents[1] / "data" / "manifests" / "autobench_arb_2026_10.json"
CHUNK = 1 << 20


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def download(url: str, target: Path) -> None:
    if not url.startswith("https://"):
        msg = "refusing non-HTTPS download"
        raise RuntimeError(msg)
    partial = target.with_name(target.name + ".partial")
    # Redirects are followed; integrity rests on the SHA-256 check in main(), not on the host.
    with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as out:  # noqa: S310 (HTTPS asserted above)
        while block := response.read(CHUNK):
            out.write(block)
    partial.replace(target)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    expected: dict[str, str] = manifest["files_sha256"]
    if set(expected) != set(AUTOBENCH_FILES):
        print(f"{MANIFEST.name} does not list exactly {AUTOBENCH_FILES}", file=sys.stderr)
        return 1
    root = args.data_dir / "raw" / "autobench-arb-2026-10"
    root.mkdir(parents=True, exist_ok=True)
    failed = []
    for name in AUTOBENCH_FILES:
        target = root / name
        if not target.exists():
            print(f"downloading {name}", flush=True)
            download(f"{manifest['base_url']}/{name}", target)
        if sha256_of(target) != expected[name]:
            failed.append(name)
    if failed:
        print(f"SHA-256 mismatch for {failed}; delete them and rerun", file=sys.stderr)
        return 1
    print(f"verified {len(AUTOBENCH_FILES)} files against {MANIFEST.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
