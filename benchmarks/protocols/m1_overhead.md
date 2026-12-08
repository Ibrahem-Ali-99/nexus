# M1 pre-registration — gateway overhead and throughput (EV-7, NF-1, NF-3)

**Status:** frozen before any gateway benchmark ran. Later changes go under *Deviations* with
date and reason. The NF-1/NF-3 targets in [REQUIREMENTS.md](../../docs/REQUIREMENTS.md) are
**unchanged**; this document fixes how they are measured on the development host.

## 1. What is compared

| Arm | Path |
|---|---|
| **direct** (baseline) | load generator → mock provider |
| **gateway** | load generator → NEXUS gateway → the same mock provider |

The same load generator, mock process, payloads and host are used for both arms. The gateway
runs its full request path: API-key authentication (auth cache warm after the first request),
registry lookup, constraint filter, `static` strategy, egress permit, upstream call through the
hardened egress client, usage ledger enqueue (flushed to Postgres through PgBouncer in the
background), metrics and tracing. There is no cache and no learned routing ("passthrough" class).

**Why this baseline:** NF-1 defines overhead relative to calling the upstream directly. No other
gateway is used as a comparator. LiteLLM is excluded as a dependency (ADR-003, supply-chain
risk), and a third-party gateway comparison is not an M1 acceptance item.

## 2. Payload profiles

| Profile | Prompt size (user message) | `max_tokens` | Mock output |
|---|---|---|---|
| small | ~200 characters | 16 | 16 tokens |
| medium | ~8 000 characters | 128 | 128 tokens |
| large | ~64 000 characters | 256 | 256 tokens |

Each profile runs non-streaming and streaming (`stream: true`). The mock has `ttft=0, tpot=0`
for latency runs, so the upstream itself contributes almost no latency.

## 3. Measurements

- **Latency overhead (NF-1, primary):** closed loop, concurrency 1, 200 warm-up requests
  discarded, then 2 000 measured requests per arm, alternating arms in blocks of 200 to cancel
  drift.
  - Non-streaming: total latency.
  - Streaming: time to the last byte, and separately TTFB.
  - Overhead = gateway percentile − direct percentile, for p50 and p99.
  - A 95 % bootstrap CI (B = 2 000, seed 20261207) of each percentile difference is reported.
- **Secondary latency:** the same procedure at concurrency 16.
- **In-process overhead:** the gateway's `nexus_gateway_overhead_seconds` histogram (time spent
  in the gateway outside the upstream call) is reported alongside, as a cross-check. It is not
  the primary number.
- **Throughput (NF-3, non-streaming):** small profile, closed loop at concurrency 64 for 30 s
  after a 5 s warm-up. Reported: completed requests per second, error count, and p50/p99.
- **Concurrent streams (NF-3):** 500 streams are opened at once, each to the mock with
  `tokens=100, tpot=50 ms` (about 5 s per stream). Reported:
  - streams that completed with `[DONE]` and correct content;
  - errors;
  - TTFB p50/p99;
  - the peak resident memory of the gateway.
- **Errors:** any non-2xx response or a malformed stream counts as an error and is reported. A
  run with errors is reported as such, not discarded.

## 4. Resource envelope and host disclosure

- NF-1/NF-3 specify a gateway limited to 4 vCPU / 8 GB.
- On the Windows development host, the gateway process is pinned to 4 logical CPUs with a
  processor-affinity mask. Memory is **measured, not limited**.
- The load generator, mock and Postgres/PgBouncer run on the remaining cores of the same host,
  which is a known source of interference.
- The gateway runs one uvicorn worker with the default asyncio loop (uvloop is unavailable on
  Windows). This makes the result conservative for Linux deployments.
- The report records: CPU model, core count, RAM, OS, Python, the versions of the main
  packages, the git SHA, and the command line.

## 5. Verdicts

- NF-1 is **met** iff, for the small non-streaming profile at concurrency 1, the point estimates
  satisfy p50 overhead ≤ 5 ms **and** p99 overhead ≤ 20 ms. The CIs are reported, but they are
  not part of the verdict.
- NF-3 non-streaming is **met** iff ≥ 300 RPS with zero errors.
- NF-3 streams are **met** iff all 500 streams complete with zero errors.
- All other profiles are descriptive.
- Every result is labelled MEASURED, with a link to its artefact
  `benchmarks/results/m1-overhead-<timestamp>-<sha>/`, which holds:
  - the raw per-request latencies (CSV);
  - a summary JSON;
  - an environment JSON.
- Results that miss a target are published as misses.
- Targets are not changed in response to results.

## Deviations

**Deviation 1 (2026-12-07): harness capacity and process pinning; recorded before the first
reportable run.** Two smoke runs on a dirty tree (written to `benchmarks/scratch/`, never
reported) showed the harness itself was the bottleneck. A single mock process and a single
load-generator process both saturated at about 270 RPS in *both* arms, so the throughput
measurement measured the harness, not the gateway. Also, `uv`'s venv launcher meant that CPU
pinning and RSS sampling hit the launcher process rather than the Python child. Changes:

- The mock runs with 4 uvicorn workers; throughput load comes from 4 load-generator processes
  of concurrency 16 each (total 64, as pre-registered).
- Pinning and peak-RSS sampling apply to the whole process tree of the gateway (and of the
  mock/load generator for the "remaining cores" mask).
- `NEXUS_UPSTREAM_MAX_CONNECTIONS` (default 1000) replaces a hard-coded 200-connection egress
  pool cap that would have made the 500-stream check fail regardless of gateway behaviour.

Smoke-run numbers were seen by the experimenter (gateway ~360 RPS non-streaming at c=64).
Profiles, sample sizes, verdict thresholds and analysis are unchanged.
