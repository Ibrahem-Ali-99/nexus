"""Single cross-platform quality gate used locally and in CI.

Usage: ``uv run python scripts/check.py [--fast]``
``--fast`` skips the dependency audit (which needs network access).
"""

from __future__ import annotations

import subprocess
import sys
import time

STEPS: list[tuple[str, list[str]]] = [
    ("format", ["ruff", "format", "--check", "."]),
    ("lint", ["ruff", "check", "."]),
    ("types", ["mypy"]),
    ("import contracts", ["lint-imports"]),
    ("tests", ["pytest", "--cov", "--cov-report=term", "-q"]),
    # A11 / CONTRIBUTING: >= 85 % line coverage on each of the core packages.
    *(
        (
            f"coverage {package}",
            ["coverage", "report", f"--include=src/nexus/{package}/*", "--fail-under=85"],
        )
        for package in ("routing", "policy", "metering")
    ),
]
AUDIT: tuple[str, list[str]] = (
    "dependency audit",
    ["pip-audit", "--strict", "--progress-spinner", "off"],
)


def main() -> int:
    steps = list(STEPS)
    if "--fast" not in sys.argv[1:]:
        steps.append(AUDIT)
    failures: list[str] = []
    for name, command in steps:
        print(f"\n=== {name}: {' '.join(command)}", flush=True)
        started = time.perf_counter()
        result = subprocess.run(command, check=False)
        elapsed = time.perf_counter() - started
        status = "ok" if result.returncode == 0 else f"FAILED (exit {result.returncode})"
        print(f"=== {name}: {status} in {elapsed:.1f}s", flush=True)
        if result.returncode != 0:
            failures.append(name)
    if failures:
        print(f"\nFAILED: {', '.join(failures)}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
