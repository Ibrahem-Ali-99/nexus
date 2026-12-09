# NEXUS

Self-hostable LLM gateway whose core is a constraint-aware, evaluation-driven model router.
Start with [docs/PROJECT_VISION.md](docs/PROJECT_VISION.md); project rules are in [CLAUDE.md](CLAUDE.md).

**Status:** M0 (foundation) complete; M2 (offline routing lab) and M2b (second G1 suite and
validation completion) complete. **Gate G1: FAIL** (MEASURED, see below). M1 (gateway vertical
slice with tenancy foundations) complete: an OpenAI-compatible `chat/completions` gateway with
static constraint routing, forced-RLS Postgres tenancy, usage ledger and graceful drain.
M1 hardening (IPv6 SSRF reach policy, upstream size limits, streaming spans, batched streaming
relay, partition retention) and **M3a** (deterministic constraint routing: versioned tenant
routes with `static`/`cheapest`/`rule` strategies, tenant allow-lists, route regions,
fail-closed selection, replayable decision records retrievable via the admin API) complete.
**M4** (reliability and budgets) complete: pre-first-byte retries with jittered backoff and a
retry budget, constraint-preserving fallback chains, per-deployment circuit breakers and
quota tracking, connect/TTFT/total timeouts, per-tenant and per-key rate and concurrency limits
(Valkey, local fallback), and hard/soft monthly budgets with atomic per-attempt reservations,
idempotent settlement and a lease sweeper (Postgres, ADR-022). MEASURED fault injection
([artefact](benchmarks/results/m4-fault-injection-20261208T141034Z/)): 200/200 requests served during a provider outage; a 60-request hard-budget
race stayed within its limit with no reservation left over. M4 hardening added per-deployment
capacity limits, a strict fail-closed rate-limit mode and reservation retention; the re-run
overhead benchmark ([artefact](benchmarks/results/m4-overhead-20261208T143356Z-7df083c9/),
MEASURED) meets NF-1 for ungoverned tenants (p50 1.31 ms) and misses it for tenants with a
budget and limits (p50 6.83 ms).
**M6** (multi-tenant governance) complete: tenant and project lifecycle, operator /
tenant_admin / viewer roles with scoped expiring admin credentials, a separate `nexus_admin`
database role, key rotation and revocation propagated across replicas over Valkey, tighten-only
tenant policy for tenant admins, project and key budgets, per-tenant retention and deletion
purge, a hash-chained content-free admin audit trail, and usage and governance reporting
(ADR-023).
Learned routing is not enabled in production.
Every number in this repository is labelled **TARGET** or **MEASURED**;
measured numbers link to an artefact under [benchmarks/results/](benchmarks/results/).

**First MEASURED routing result** (one public suite, LLMRouterBench; method validation on older
models, not a savings claim for current models): at α = 0.95 the certified kNN router cost
$0.0180/item less than the certified non-routing convex hull, 95 % CI [$0.0103, $0.0310]. Pooled
quality hides large per-benchmark losses (e.g. HLE quality retention 0.44). On the independent
second suite (AutoBench ARB 2026-10, CC-BY-4.0) the router showed no saving over the hull: Δ =
−$0.00002/item, 95 % CI [−$0.00154, $0.00011], so the pre-registered G1 rule gives **FAIL**.
Under per-family quality floors the router certifies nothing but the reference model on suite 1.
Details, caveats and run links: [benchmarks/README.md](benchmarks/README.md#results); run
artefacts: [`m2-impute_median-20261207T165811Z-ce57f907`](benchmarks/results/m2-impute_median-20261207T165811Z-ce57f907/),
[`m2b-20261207T184749Z-a6f77ec3`](benchmarks/results/m2b-20261207T184749Z-a6f77ec3/).

**M1 gateway overhead** (MEASURED on one Windows development host, mock upstream, gateway pinned
to 4 logical CPUs; [protocol](benchmarks/protocols/m1_overhead.md),
[run artefact](benchmarks/results/m1-overhead-20261208T092337Z-b528b6b0/)): small non-streaming
requests at concurrency 1 add p50 1.38 ms / p99 1.85 ms (targets ≤ 5 / ≤ 20 ms); 711 RPS at
concurrency 64 with 0 errors (target ≥ 300); 500/500 concurrent streams completed. Streaming
overhead grows with the number of chunks (p50 +14.8 ms for a 256-token stream at concurrency 1)
and is the first optimisation target.

**M1 hardening, streaming before/after** (MEASURED, same host and pinning, pre-registered
[protocol](benchmarks/protocols/m1h_streaming.md); [baseline](benchmarks/results/m1h-streaming-20261208T120537Z-9dea5275/),
[candidate](benchmarks/results/m1h-streaming-20261208T123434Z-9dea5275/), comparison in the candidate's `comparison.json`): streaming overhead p50 at
concurrency 1 fell from 10.24 to 1.84 ms for a large stream (Δ −8.40 ms, 95 % CI
[−8.50, −8.29]; primary cell), and at concurrency 16 from 193.98 to 47.94 ms; no cell
regressed. The 500-concurrent-stream check completed 377/500 in the baseline and 500/500 in the
candidate, but that count is confounded by a documented mock-server stall (protocol) and is not
claimed as an improvement.

## Evaluation and shadow mode (M7)

```sh
uv run python -m nexus.evaluation.experiments run benchmarks/experiments/e2-route-policies.json     --source llmrouterbench --sample 3000 --sample-seed 0 --fail-on-regression
uv run python -m nexus.evaluation.experiments compare <baseline-run-dir> <candidate-run-dir> --arm <arm>
```

Shadow policies are managed under `/admin/v1/tenants/{id}/shadow-policies` (ADR-024). Results are MEASURED offline or PREDICTED, never production improvements.

## Management console and demo environment

`console/` is a Next.js management console: an overview, a streaming playground, models, routing policies with gated activation, decisions with the constraint funnel, shadow policies, usage and cost, budgets and limits, reliability, tenants and projects, access, the audit trail with chain verification, experiments and platform health. Admin credentials stay on the console server (encrypted HttpOnly session); the admin API enforces every permission. See [console/README.md](console/README.md) and [docs/FRONTEND_SPEC.md](docs/FRONTEND_SPEC.md).

`scripts/seed_demo.py` builds the **demo-synthetic** tenant on the mock provider. Its traffic and its evaluation runs are synthetic: they describe the mock, not any real model, and are not MEASURED benchmark results.

## Requirements

- [uv](https://docs.astral.sh/uv/) ≥ 0.9 (installs the pinned Python 3.12 automatically)
- Docker with Compose v2 (only for the local infrastructure stack)
- Windows: Git Bash or WSL2 for the shell snippets below; PowerShell works for `uv` commands

## Development

```sh
uv sync --locked                 # create .venv from the hash-pinned lockfile
uv run python scripts/check.py   # format, lint, types, import contracts, tests, dependency audit
```

Local infrastructure (Postgres + pgvector, Redis, OTel Collector, Prometheus, Grafana;
not used by M2):

```sh
cp .env.example .env             # then replace every CHANGE_ME
docker compose --env-file .env -f deploy/compose/docker-compose.yml up -d --wait
```

## Offline routing lab (M2)

See [benchmarks/README.md](benchmarks/README.md) for dataset provenance, how to fetch data with
verified checksums, and how to reproduce each experiment.

## Layout

| Path | Contents |
|---|---|
| `src/nexus/routing/` | I/O-free routing library shared by the gateway (later) and the lab |
| `src/nexus/evaluation/` | Datasets, splits, baselines, metrics, calibration experiments, reports |
| `src/nexus/embedding/` | Local ONNX sentence embeddings (pinned model files, no runtime download) |
| `tests/` | Unit, property-based and data tests |
| `scripts/` | Developer tooling (`check.py`, data fetching) |
| `deploy/compose/` | Local infrastructure stack (digest-pinned images) |
| `data/manifests/` | Committed provenance and checksums of external data; raw data is git-ignored |
| `benchmarks/results/` | Committed experiment artefacts (MEASURED results) |
