# M4 pre-registration — cost of rate limiting and budget accounting (EV-7, NF-1)

**Status:** frozen before any M4 overhead run. Later changes go under *Deviations* with date and
reason. Targets in [REQUIREMENTS.md](../../docs/REQUIREMENTS.md) are **unchanged**. The M1
protocol ([m1_overhead.md](m1_overhead.md)) and its results are not modified; this protocol is
run with `scripts/bench_overhead.py --suite m4`.

## 1. Question

How much latency does the M4 request path add — the Valkey rate/concurrency admission and
release, and the Postgres budget reservation and settlement — on top of the M1 gateway path?

## 2. Arms (one gateway process, one mock, same host)

| Arm | Path |
|---|---|
| **direct** | load generator → mock provider |
| **gateway** | → gateway, seeded tenant with **no budget and no limits** (limiter skipped; the budget ledger still runs its reservation query and finds no budget) |
| **governed** | → gateway, a run-owned tenant with a **hard budget** (USD 1,000,000, never reached), tenant **and** key limits (rpm 10,000,000; tpm 2,000,000,000; concurrency 100,000, never reached) |

The gateway runs with `NEXUS_REDIS_URL` set (Compose Valkey). The harness refuses to run if the
seeded tenant has a budget or limit rows, or if Valkey is not configured. Arms alternate in
blocks of 200 as in M1.

**Governance cost** = governed − gateway, per percentile, with a 95 % bootstrap CI
(B = 2 000, seed 20261207). **Overhead** = arm − direct, as in M1.

## 3. Cells

Concurrency 1 and 16; profiles small non-streaming, small streaming and medium non-streaming
(M1 profile definitions). 200 warm-up requests per arm and cell, then 10 blocks × 200
measured requests per arm. Streaming reports time to last byte and TTFB.

Throughput (c = 64) and the 500-stream test are **not** re-run: see §5.

## 4. Stability measures (multi-worker Windows stall)

The M1 hardening investigation ([m1h_streaming.md](m1h_streaming.md), follow-up) reproduced
stalls only with several mock worker processes and idle gaps between requests, and none with
one worker. This protocol therefore runs the mock with **1 uvicorn worker** (M1 used 4). At
c ≤ 16 the single mock worker is far below its measured saturation (~270 RPS), so it is not the
bottleneck for latency. The harness's smoke run, stage health checks and stage timeouts stay as
validated in M1 hardening.

## 5. Verdicts and reporting

- **NF-1 (governed arm):** met iff, for small non-streaming at c = 1, governed − direct has
  p50 ≤ 5 ms and p99 ≤ 20 ms (point estimates; CIs reported). The same check for the gateway arm
  is reported.
- Governance cost is descriptive; no threshold.
- Throughput and concurrent-stream capacity after M4 are **not measured** by this protocol
  (with one mock worker the mock, not the gateway, would bound throughput). The NF-3 results of
  the M1 run stand only for the M1 code; a later protocol must re-measure them.
- Results are MEASURED with a link to `benchmarks/results/m4-overhead-<timestamp>-<sha>/`
  (raw CSV, summary, environment, progress log). Errors are reported, not discarded.

## Deviations

None yet.
