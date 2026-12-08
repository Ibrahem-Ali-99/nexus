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

### Deviation 2 (2026-12-08, before any comparison was computed)

The second baseline run (`m1h-streaming-20261208T102359Z-505c9e56`, started 10:23:59 UTC from
commit 505c9e5) is **invalid and discarded unanalysed**. Root cause, established from its logs
and the process table:

1. Stopping the first (aborted) run killed its shell but not its process tree. Its baseline
   gateway (ports 18080/18081) and four mock workers kept running as orphans.
2. The harness used fixed ports (gateway 18080, admin 18081, mock 9100). The second run's
   gateway failed to bind (`WinError 10048`) and exited, but the readiness probe only checked
   that *something* answered HTTP on the port, so the run measured the orphaned gateway of the
   first run: its latency traffic went to that process (the first run's `gateway.log` grew from
   3.66 MB to 7.6 MB between 10:24 and 10:26 UTC; the second run's own log holds only the bind
   error).
3. At the throughput stage a load worker produced no output; the harness parsed the empty
   stdout as JSON and crashed (`JSONDecodeError`), leaving its own harness process, mock
   server and mock workers running. No candidate run started.

All leftover processes were identified by command line and parent and stopped (the harness tree
and the first run's four mock workers; unrelated processes were left alone). Neither discarded
directory is committed.

The harness was then fixed before any further run (no measurement method or threshold
changed):

- every run allocates free ports for the gateway, admin API and mock; harness-owned registry
  rows point the measured aliases at the run's mock port, and an advisory lock prevents two
  runs at once;
- before any traffic and between stages it verifies that each server process is alive, that
  the listening socket on its port belongs to that process tree, that `/readyz` answers, and
  that the gateway imports `nexus` from the expected source; any failure aborts the run at
  once;
- all children belong to a Windows job object that kills them when the harness exits, however
  it exits, and they are also stopped in `finally` blocks and on signals;
- load workers write their result to a file; a missing result, non-zero exit or timeout aborts
  with the worker's exit code and stderr tail instead of crashing;
- stages report progress to the console and to `progress.jsonl` with bounded timeouts;
- an aborted run is moved to the git-ignored `benchmarks/scratch/` area and never left under
  `results/`;
- CPU pinning is verified: a pin that fails aborts the run (previously its result was ignored),
  and each load worker pins itself at start-up, because on Windows the venv launcher starts the
  real interpreter as a child and pinning from the parent right after start-up could miss it.
  The intended pinning is unchanged; it is now guaranteed rather than best effort.

An independent review of the harness changes found no critical issues; its two high findings
(unchecked pinning; the advisory-lock connection and run rows leaking on early setup
failures) and the medium ones (unverified survivor cleanup, cleanup errors masking the
primary error, blocking calls inside timed stages, an ambiguous regression test) were fixed
before the smoke test.

**Unresolved anomaly (environment, not a method change).** The smoke runs showed occasional
requests that receive no response head until the client's 60 s timeout, in **both** arms
(direct and through the gateway), which matches the 47 unexplained client-side failures of the
M1 run. A time-boxed reproduction outside the harness isolated it to the mock server run as
uvicorn with 4 worker processes on Windows after idle gaps: 8 concurrent streaming requests
every 5 s for 10 rounds stalled 8/80 (and 9/80 with a 75 s server keep-alive, so it is not the
client/server keep-alive race) with 4 workers, and 0/80 with 1 worker; continuous load
(16 concurrent, 45 s, ≈ 49 k requests) stalled 0 with either. A second reproduction matches the
concurrent-streams stage, where the gateway reuses pooled upstream connections that sat idle
between stages: a plain httpx client that fills its pool with 64 requests, idles 10 s and then
opens 50 slow streams (100 tokens at 50 ms) stalled 49/150 streams with the 4-worker mock and
0/150 with 1 worker (the same 50 streams without the idle pool: 0/150 with either). The root
cause inside uvicorn's Windows multi-worker socket handling was not established within the
time box. **Consequence, recorded before the full pair was run:** the 500-stream completion
count (NF-3 streams) is confounded by this mock artefact in both arms and is reported with that
caveat; it is not evidence about the gateway either way. The primary metric and the latency
cells use successful requests only and are unaffected; their failure counts are reported. The protocol's
4-worker mock is kept so both arms stay comparable with each other and with M1; failed
requests are excluded from latency percentiles and reported per cell and arm with their type,
as pre-registered. They can make NF-3 checks fail in either arm for a reason outside the
gateway, and the report says so where it happens.

The gateway arm now uses a harness-owned alias whose deployment is identical to the seeded
`mock/echo` (same upstream model, tier, region, limits and prices) except that its endpoint is
the run's mock port; the streaming alias likewise. Both arms of the pair use the same harness,
so the before/after comparison is unaffected. A shortened end-to-end smoke test of both arms
(throughput, streaming, comparison and cleanup) passed before the full pair was started.

## Result (MEASURED, 2026-12-08)

Baseline `benchmarks/results/m1h-streaming-20261208T120537Z-9dea5275/` (gateway source at M1 commit 2bbdafa, harness at 9dea527), candidate `benchmarks/results/m1h-streaming-20261208T123434Z-9dea5275/`;
both on the same host with the same harness. Overhead p50 (ms), 95 % bootstrap CI of the delta:

| Cell | Baseline | Candidate | Δ [95 % CI] |
|---|---|---|---|
| c=1 small, non-streaming | 1.28 | 1.00 | −0.28 [−0.30, −0.25] |
| c=1 small stream | 2.50 | 1.75 | −0.75 [−0.77, −0.73] |
| c=1 medium stream | 6.82 | 1.77 | −5.06 [−5.13, −4.99] |
| **c=1 large stream (primary)** | **10.24** | **1.84** | **−8.40 [−8.50, −8.29]** |
| c=16 small stream | 37.54 | 19.96 | −17.58 [−18.88, −16.57] |
| c=16 medium stream | 102.05 | 35.96 | −66.10 [−67.66, −64.61] |
| c=16 large stream | 193.98 | 47.94 | −146.05 [−148.63, −143.05] |

Improvement claimed on the primary cell under the pre-registered rule; no regressions. NF-1 and
NF-3 (non-streaming) pass in both arms. NF-3 (500 concurrent streams): baseline 377/500
(122 incomplete streams, 28 header timeouts, 1 connect timeout, 1 upstream 503), candidate
500/500. As recorded above before the run, this count is confounded by the mock stall anomaly,
so the baseline failure and the candidate pass are reported but not attributed to the change.
The baseline's c=1 large-stream p50 (10.24 ms) is lower than M1's 14.8 ms for a 256-token
stream; the runs differ in harness and alias set-up, so only within-pair deltas are compared.

## Follow-up: mock stall investigation (2026-12-08, time-boxed, after the result)

A minimal reproduction, now kept as [`scripts/repro_mock_stall.py`](../../scripts/repro_mock_stall.py),
sends 10 rounds of 8 concurrent short streaming requests to the mock with a 5 s idle gap and
counts requests with no response within 8 s. Each line is one run of 80 requests, on the same
host; the investigation did not re-run any benchmark.

| Mock configuration | Stalled / 80 |
|---|---|
| 4 workers (control), three runs | 2, 7, 8 (the last from the earlier repro) |
| 4 workers, client keep-alive disabled (a new connection per request) | 11 |
| 4 workers, `--http h11` | 10 |
| 4 workers, `--loop asyncio`, three runs | 0, 0, 6 |
| 4 workers, no idle gap | 0 |
| 1 worker | 0 (and 0 in the earlier repro) |

Conclusions: the stall does **not** depend on connection reuse (it persists, if anything
higher, with a fresh connection per request), on the HTTP parser, or on the event loop
(`--loop asyncio` selects the same `SelectorEventLoop` as the default on Windows without
uvloop; its two zero runs are within the run-to-run spread). It requires multiple uvicorn
worker processes sharing the listening socket **and** an idle period before a burst; it did not
occur in continuous load or with one worker. This localises it to how idle worker processes
on Windows are woken for connections on the shared socket, outside NEXUS code. The exact
kernel/uvicorn mechanism was not established within the time box (**unresolved limitation**).

Recommendation for future protocols (not applied retroactively; the committed runs and their
thresholds are unchanged): run the mock with one worker per process and, if more capacity is
needed, several single-worker mocks behind distinct deployments, or run benchmarks on Linux
where the shared-socket accept path differs; until then, 500-stream completion counts measured
with the 4-worker Windows mock remain confounded.
