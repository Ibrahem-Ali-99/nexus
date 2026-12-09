"""Single cross-platform quality gate used locally and in CI.

Usage: ``uv run python scripts/check.py [--fast] [--unit-only]``
``--fast`` skips the dependency audit (which needs network access).
``--unit-only`` is for hosts without the Compose datastores (the Windows CI job): the database
suites skip, so the per-package coverage thresholds, which count them, are not enforced. The
full gate, with ``NEXUS_REQUIRE_INTEGRATION=1``, enforces them.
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
    args = sys.argv[1:]
    steps = list(STEPS)
    if "--unit-only" in args:
        steps = [s for s in steps if not s[0].startswith("coverage ")]
        print("unit-only: per-package coverage thresholds not enforced (database suites skip)")
    if "--fast" not in args:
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
