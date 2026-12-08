"""``python -m nexus.evaluation.experiments``: run, compare and list evaluation experiments (M7).

``run`` executes an experiment configuration and writes a run directory under
``benchmarks/results/eval-<name>-<stamp>-<sha>/``: the configuration, provenance (git SHA,
dataset fingerprint, seed, environment), content-free per-item outcomes, ``report.json`` and
``report.md``. Like the M2 runner it refuses a dirty tree unless ``--allow-dirty``, which writes
to ``benchmarks/scratch`` instead, so committed results always map to a commit.

``compare`` checks a candidate run against a baseline run of the same experiment on the same
dataset (paired per item, same thresholds), which is the regression check CI or an operator
runs before adopting a change. Exit code 3 means a regression was detected.

``history`` lists run directories with their verdicts.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from nexus.evaluation.data import (
    LLMROUTERBENCH_DATASET_SPLITS,
    LLMROUTERBENCH_MODELS,
    load_llmrouterbench,
)
from nexus.evaluation.experiment import (
    Arm,
    EndpointExecutor,
    Executor,
    ExperimentConfig,
    ExperimentError,
    Outcome,
    PrecomputedExecutor,
    outcome_rows,
    parse_config,
    run_experiment,
)
from nexus.evaluation.m2 import REPO_ROOT, _json_safe, environment, verify_against_manifest
from nexus.evaluation.report import markdown, summarise
from nexus.evaluation.suite import EvalDataset, from_routing_dataset, load_jsonl

EXIT_REGRESSION = 3
_SLUG = re.compile(r"[^a-z0-9-]+")


def load_dataset(args: argparse.Namespace) -> tuple[EvalDataset, dict[str, Any]]:
    if args.manifest is not None:
        return load_jsonl(args.manifest), {"kind": "jsonl", "manifest": str(args.manifest)}
    if args.source != "llmrouterbench":
        msg = "give --manifest or --source llmrouterbench"
        raise ExperimentError(msg)
    raw, load = load_llmrouterbench(
        args.data_dir / "raw/llmrouterbench/extracted/bench-release",
        LLMROUTERBENCH_DATASET_SPLITS,
        LLMROUTERBENCH_MODELS,
    )
    digest = verify_against_manifest(
        load.files_sha256, REPO_ROOT / "data/manifests/llmrouterbench.json"
    )
    version = (
        f"bench-release-s{args.sample}-seed{args.sample_seed}" if args.sample else "bench-release"
    )
    dataset = from_routing_dataset(
        raw,
        name="llmrouterbench",
        version=version,
        licence="MIT",
        source="data/manifests/llmrouterbench.json",
        sample=args.sample,
        seed=args.sample_seed,
    )
    return dataset, {
        "kind": "precomputed",
        "source": "llmrouterbench",
        "data_manifest": "data/manifests/llmrouterbench.json",
        "data_files_verified_against_manifest": True,
        "data_files_digest": digest,
        "sample": args.sample,
        "sample_seed": args.sample_seed,
    }


def _write(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(_json_safe(payload), indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _write_outcomes(path: Path, outcomes: Sequence[Outcome]) -> None:
    rows = outcome_rows(outcomes)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def read_outcomes(path: Path) -> list[Outcome]:
    with path.open(encoding="utf-8", newline="") as handle:
        return [
            Outcome(
                arm=r["arm"],
                item=r["item"],
                family=r["family"],
                model=r["model"] or None,
                score=float(r["score"]) if r["score"] else None,
                passed=r["passed"] == "1",
                cost_usd=float(r["cost_usd"]),
                latency_ms=float(r["latency_ms"]) if r["latency_ms"] else None,
                error=r["error"] or None,
                reason=r["reason"],
            )
            for r in csv.DictReader(handle)
        ]


def write_run(
    directory: Path,
    *,
    config: ExperimentConfig,
    outcomes: Sequence[Outcome],
    provenance: dict[str, Any],
) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=False)
    report = summarise(config, outcomes)
    _write(directory / "config.json", config.raw)
    _write(directory / "provenance.json", provenance)
    _write_outcomes(directory / "outcomes.csv", outcomes)
    _write(directory / "report.json", report)
    (directory / "report.md").write_text(
        markdown(report, provenance), encoding="utf-8", newline="\n"
    )
    return report


def cmd_run(args: argparse.Namespace) -> int:
    started = time.time()
    env = environment()
    results_dir = args.results_dir
    if env["git_dirty"]:
        if not args.allow_dirty:
            print(
                "refusing to run on a dirty working tree (results must map to a commit)",
                file=sys.stderr,
            )
            return 2
        results_dir = REPO_ROOT / "benchmarks/scratch"
    config = parse_config(json.loads(args.config.read_text(encoding="utf-8")))
    dataset, dataset_info = load_dataset(args)
    executor: Executor
    if config.executor == "endpoint":
        executor = EndpointExecutor(os.environ.get("NEXUS_EVAL_API_KEY", ""))
    else:
        executor = PrecomputedExecutor()
    fingerprint, outcomes = asyncio.run(run_experiment(config, dataset, executor))
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(started))
    slug = _SLUG.sub("-", config.name.lower()).strip("-")[:48]
    suffix = "-dirty" if env["git_dirty"] else ""
    run_id = f"eval-{slug}-{stamp}-{env['git_sha'][:8]}{suffix}".lower()  # registrable id
    provenance = {
        "run_id": run_id,
        "started_utc": stamp,
        "duration_seconds": round(time.time() - started, 2),
        "git_sha": env["git_sha"],
        "git_dirty": env["git_dirty"],
        "environment": env,
        "dataset": dataset.ref,
        "dataset_fingerprint": fingerprint,
        "dataset_info": dataset_info,
        "executor": config.executor,
    }
    report = write_run(
        results_dir / run_id, config=config, outcomes=outcomes, provenance=provenance
    )
    print(f"{run_id}: regression={'yes' if report['regression'] else 'no'}")
    for name, c in report["comparisons"].items():
        print(
            f"  {name} vs {c['against']}: delta={c['quality_delta']:+.4f} "
            f"CI={tuple(round(x, 4) for x in c['quality_delta_ci'])} verdict={c['verdict']}"
        )
    return EXIT_REGRESSION if report["regression"] and args.fail_on_regression else 0


def compare_runs(baseline_dir: Path, candidate_dir: Path, arm: str) -> dict[str, Any]:
    """Paired comparison of one arm across two runs of the same experiment and dataset."""
    base_prov = json.loads((baseline_dir / "provenance.json").read_text(encoding="utf-8"))
    cand_prov = json.loads((candidate_dir / "provenance.json").read_text(encoding="utf-8"))
    if base_prov["dataset_fingerprint"] != cand_prov["dataset_fingerprint"]:
        raise ExperimentError("the runs used different datasets; a paired comparison is invalid")
    config = parse_config(json.loads((baseline_dir / "config.json").read_text(encoding="utf-8")))
    pick = {
        "baseline": [o for o in read_outcomes(baseline_dir / "outcomes.csv") if o.arm == arm],
        "candidate": [o for o in read_outcomes(candidate_dir / "outcomes.csv") if o.arm == arm],
    }
    if not pick["baseline"] or {o.item for o in pick["baseline"]} != {
        o.item for o in pick["candidate"]
    }:
        msg = f"arm {arm!r} is missing or covers different items in the two runs"
        raise ExperimentError(msg)
    paired = ExperimentConfig(
        name=f"{config.name}: {arm} {base_prov['run_id']} -> {cand_prov['run_id']}",
        dataset=config.dataset,
        dataset_fingerprint=None,
        evaluator=config.evaluator,
        evaluator_params=config.evaluator_params,
        arms=(Arm("baseline", model="-"), Arm("candidate", model="-")),
        baseline="baseline",
        executor=config.executor,
        seed=config.seed,
        resamples=config.resamples,
        level=config.level,
        thresholds=config.thresholds,
    )
    relabelled = [
        Outcome(
            label,
            o.item,
            o.family,
            o.model,
            o.score,
            o.passed,
            o.cost_usd,
            o.latency_ms,
            o.error,
            o.reason,
        )
        for label, rows in pick.items()
        for o in rows
    ]
    report = summarise(paired, relabelled)
    report["runs"] = {"baseline": base_prov["run_id"], "candidate": cand_prov["run_id"]}
    return report


def cmd_compare(args: argparse.Namespace) -> int:
    report = compare_runs(args.baseline, args.candidate, args.arm)
    c = report["comparisons"]["candidate"]
    print(json.dumps(_json_safe({"runs": report["runs"], "comparison": c}), indent=2))
    return EXIT_REGRESSION if report["regression"] else 0


def history(results_dir: Path) -> list[dict[str, Any]]:
    runs = []
    for directory in sorted(results_dir.glob("eval-*")):
        report_path = directory / "report.json"
        if not report_path.is_file():
            continue
        report = json.loads(report_path.read_text(encoding="utf-8"))
        runs.append(
            {
                "run_id": directory.name,
                "experiment": report["experiment"],
                "dataset": report["dataset"],
                "arms": list(report["arms"]),
                "regression": report["regression"],
            }
        )
    return runs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nexus.evaluation.experiments", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run an experiment configuration")
    run.add_argument("config", type=Path)
    run.add_argument("--manifest", type=Path, help="a JSONL dataset manifest")
    run.add_argument("--source", choices=["llmrouterbench"], help="a precomputed dataset")
    run.add_argument("--sample", type=int, default=None)
    run.add_argument("--sample-seed", type=int, default=0)
    run.add_argument("--data-dir", type=Path, default=REPO_ROOT / "data")
    run.add_argument("--results-dir", type=Path, default=REPO_ROOT / "benchmarks/results")
    run.add_argument("--allow-dirty", action="store_true")
    run.add_argument("--fail-on-regression", action="store_true")
    compare = sub.add_parser("compare", help="paired regression check between two runs")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("candidate", type=Path)
    compare.add_argument("--arm", required=True)
    hist = sub.add_parser("history", help="list evaluation runs")
    hist.add_argument("--results-dir", type=Path, default=REPO_ROOT / "benchmarks/results")
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return cmd_run(args)
        if args.command == "compare":
            return cmd_compare(args)
        print(json.dumps(history(args.results_dir), indent=2))
        return 0
    except ExperimentError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
