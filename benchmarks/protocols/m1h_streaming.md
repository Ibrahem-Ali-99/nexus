# M1 hardening: streaming overhead before/after (pre-registered)

**Status:** frozen on 2026-12-08, before any optimisation of the streaming relay was attempted.
Later changes go under *Deviations*. The NF-1/NF-3 targets and the verdict rules of
[m1_overhead.md](m1_overhead.md) are **unchanged**; the historical run
`benchmarks/results/m1-overhead-20261208T092337Z-b528b6b0/` is not modified or re-labelled.

## Question

Does the optimised streaming relay reduce the gateway's streaming overhead, and does any other
measured cell regress?

## Arms and runs

- **Baseline gateway:** source of commit `2bbdafa` (the accepted M1 state), served from a
  `git worktree` checkout via `scripts/bench_overhead.py --gateway-src <worktree>/src`.
- **Candidate gateway:** the commit that contains the optimisation (its SHA is in the run's
  `environment.json`).
- Both runs use the **same harness** (the commit that adds this protocol or later, with no
  harness change between the two runs), the same mock (4 workers), the same lockfile, the same
  host, the same CPU pinning (gateway on 4 logical CPUs, everything else on the rest), the same
  Postgres/PgBouncer stack, and run back to back: baseline first, then candidate. Each run has
  its own `direct` arm, so overhead is always `gateway − direct` *within* a run; the direct arm's
  drift between runs is reported.
- Suite: `--suite streaming` = latency for all three profiles (small/medium/large) in streaming
  mode at concurrency 1 and 16, plus the NF-1 cell (small, non-streaming, c=1) as a regression
  guard, plus the c=64 non-streaming throughput test and the 500-concurrent-streams test, each
  exactly as in [m1_overhead.md](m1_overhead.md) (same sample sizes: 200 warm-up, 10 blocks of
  200 per arm, alternating).

## Metrics and analysis

- **Primary:** overhead p50 for the large streaming profile at c=1.
- **Secondary:** overhead p50 and p99 and TTFB-overhead p50 for every streaming cell; NF-1 cell;
  throughput RPS and errors; 500-stream completion, TTFB p50/p99, duration max, peak memory.
- Δ(cell) = overhead(candidate) − overhead(baseline). 95 % CI by percentile bootstrap
  (B = 2000, seed 20261208): each replicate resamples, independently and with replacement, the
  gateway and direct samples of each run, then recomputes both overheads.
  Implemented in `scripts/compare_overhead_runs.py`.
- **Improvement claim:** only if the primary Δ is negative, its 95 % CI excludes 0, and the
  relative reduction is ≥ 25 %. Otherwise the report says the optimisation did not achieve a
  significant improvement.
- **Regression:** any cell whose Δp50 CI lies entirely above 0 and whose point Δ is > 0.25 ms
  (c=1) or > 2 ms (c=16) is reported as a regression. NF-1 and NF-3 verdicts are recomputed with
  the unchanged thresholds.
- Request failures are reported per cell with their exception type and phase (new harness
  instrumentation, below); they are not excluded from the error counts.

## Harness instrumentation (added with this protocol)

Each failed request records: arm, profile, concurrency, block, elapsed ms, phase
(`connect`, `headers`, `body`), the exception class (e.g. `httpx.ConnectError`), the class of
its root cause, and the first 200 characters of the message (no content is ever in these
messages: the bodies are synthetic). Written to `failures.jsonl`; `raw.csv` gains an `error`
column.

## Optimisation time box

At most one working session of profiling and at most three optimisation iterations. Profiling
and smoke runs go to the git-ignored `benchmarks/scratch/` and are not reported as results;
that they were seen is disclosed here.

## Deviations

### Deviation 1 (2026-12-08, before any comparison was computed)

The first baseline run (`m1h-streaming-20261208T101234Z-52af672e`, started at 10:12 UTC from
commit 52af672) was **aborted during its c=16 phase and discarded unanalysed**. While it ran,
the author executed short unit-test and lint runs (about 40 s of CPU in total) in a separate
worktree on the same host. That load could have inflated the baseline arm and biased the
comparison in the candidate's favour. No candidate run had started, and no number from the
aborted run was read or compared. The pair (baseline then candidate) is re-run back to back
with no other workload started by the author during either arm; the analysis and thresholds
are unchanged. The partial directory is not committed because it is incomplete.
