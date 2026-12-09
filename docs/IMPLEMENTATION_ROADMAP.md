# NEXUS — Implementation Roadmap

**Status:** Draft v2 (revised after independent review) · M0 complete; M2 completed within its authorised time-box (2026-12-07). No further milestone is authorised.

## 1. Strategy

1. **De-risk the differentiator first.** The routing hypothesis can fail (COMPETITIVE_ANALYSIS §2.4). An offline harness on public precomputed data costs ~$0 and answers the method question in M2; the go/no-go gate sits **before** any online learned-routing work.
2. **Build one thin vertical slice** (client → gateway → constraint filter → provider → trace → decision record → usage ledger) before widening any layer.
3. **Security foundations are not retrofitted:** `tenant_id`, forced RLS and the isolation suite exist from the first migration.
4. **Expand by risk**, not feature count: budgets/reliability invariants before UI.

## 2. Dependency graph

```mermaid
flowchart LR
  M0[M0 Foundation] --> M1[M1 Gateway slice + RLS]
  M0 --> M2[M2 Offline routing lab]
  M2 --> G{{Gate: E2 on public data}}
  M1 --> M3a[M3a Constraint routing + decisions]
  G --> M3b[M3b Admission evals + reference workload]
  M3b --> G2{{Gate: E2 on current models}}
  M3a --> M4[M4 Reliability + budgets]
  G2 -->|supported| M5[M5 Online learned routing]
  M3a --> M5
  M2 -.->|router interface| M3a
  M4 --> M5
  M4 --> M6[M6 Multi-tenant governance]
  M5 --> M7[M7 Regression gate + shadow]
  M6 --> M7
  M7 --> MVP((MVP))
  MVP --> P2[P2: guardrails, semantic cache, online eval, console, Helm/Terraform]
```

M1 and M2 run in parallel. If either gate fails, M5 is skipped; MVP ships with constraint-based routing (`static`/`rule`) and a published negative result.

**MVP = M0–M4, M6, M7 (+ M5 if gates pass).** Everything marked P2 in [REQUIREMENTS.md](REQUIREMENTS.md) is post-MVP.

## 3. Milestones

### M0 — Foundation
- M0.1 Layout (`src/nexus/<modules>`, `tests/`, `benchmarks/`, `deploy/`, `docs/`), `pyproject.toml`, uv lockfile with hashes.
- M0.2 Ruff, mypy, pytest, Hypothesis, import-linter contracts (ARCHITECTURE §3); pre-commit with secret scanning.
- M0.3 CI workflow (lint, types, tests, import contracts, dependency audit, image digest check); runs locally; no remote push until authorised.
- M0.4 Compose skeleton with **digest-pinned** images: Postgres+pgvector, Redis, OTel Collector (with redaction processor), Prometheus, Grafana.
- M0.5 Typed settings; `.env.example` placeholders only; U-14 provisionally Valkey.
- Task runner: `uv run python scripts/check.py` is the single cross-platform `check` entrypoint used locally and in CI.

**Acceptance:** `check` target passes on a clean clone on Windows (Docker/WSL2) and Linux; Compose stack healthy.
**DoD (all milestones):** see §4.

### M1 — Gateway vertical slice with tenancy foundations
- M1.1 Mock provider (PV-2) incl. 429/`retry-after`, mid-stream drops, deterministic token rates.
- M1.2 `chat/completions` stream + non-stream (GW-1, GW-8, GW-9 include_usage handling, GW-10 heartbeats).
- M1.3 Adapter interface + OpenAI-compatible adapter (PV-1) on the hardened egress client (PV-7).
- M1.4 First migration: tenants (one seeded), keys, model registry, prices (seed file), request log/usage ledger, compact decision records — **all with forced RLS**, non-owner app role, `auth_lookup` SECURITY DEFINER (SECURITY §5).
- M1.5 API keys with versioned pepper (AC-1); admin bootstrap token rules (AC-5).
- M1.6 Usage ledger writes: tenant-grouped batches, local spill file, never dropped.
- M1.7 OTel traces + Prometheus metrics; liveness/readiness; graceful drain (RL-7 basic).
- M1.8 Isolation suite v1 (through the pooler) and egress property-test scaffold.
- M1.9 Overhead benchmark v1 per payload profile (EV-7) → resolves U-12 input.

**Acceptance:** OpenAI SDK unmodified against mock and local Ollama/vLLM; cancel propagates; streamed usage recorded; isolation suite green; overhead result MEASURED and committed.
**Risks:** SSE differences across servers; Python overhead (measured here).
- **M1 outcome (2026-12-08):** M1.1–M1.9 done; acceptance checks A1–A11 of the pre-registered [m1_acceptance.md](../benchmarks/protocols/m1_acceptance.md) pass. Overhead (MEASURED, [run artefact](../benchmarks/results/m1-overhead-20261208T092337Z-b528b6b0/), protocol [m1_overhead.md](../benchmarks/protocols/m1_overhead.md) with Deviation 1): NF-1 **met** — small non-streaming at c=1 adds p50 1.38 ms (95 % CI 1.37–1.39) and p99 1.85 ms (1.78–1.98) vs targets ≤ 5 / ≤ 20 ms; NF-3 **met** on this host — 711 RPS non-streaming at c=64 with 0 errors (target ≥ 300; direct-to-mock 5,887 RPS) and 500/500 concurrent streams completed (peak gateway working set 221 MiB). **Weakness found:** streaming overhead grows with chunk count (large stream at c=1: p50 +14.8 ms; at c=16: p50 +262 ms) — the per-chunk relay path is the first optimisation target. A2 passed against Ollama 0.24.0 / qwen2.5:0.5b ([log](../benchmarks/results/m1-acceptance-a2-20261208-726f27cc/)). Four independent reviews (database, security, code, tests); both validated High findings fixed (ledger poison record; signal shutdown skipping the ledger flush) plus most Medium ones; the rest are listed in SECURITY §12. Follow-ups: partition/retention job, cross-replica revocation, rate/concurrency limits (M4), stream trace spans.

### M2 — Offline routing lab (parallel with M1)
- M2.1 Licence check (U-07); loaders for public precomputed datasets into the canonical schema (≥ 1 within the time-box; G1 needs ≥ 2). The lab is **file-based** (hash-verified downloads under `data/`, results under `benchmarks/results/`); no Postgres.
- M2.2 Cross-dataset clustering/dedup; cluster-level train/dev/calib/test; dataset hashing; near-duplicate leakage test.
- M2.3 Router interface (I/O-free) + baselines incl. non-routing convex hull, oracle frontier, rule router.
- M2.4 kNN router with ESS-based support and prior smoothing.
- M2.5 Learn-then-Test calibration; cluster bootstrap with in-resample recalibration; report generator.
- M2.6 Experiments E1 (RouteLLM reproduction; MF retrained from released data, no checkpoint loading), E2 (public), E3, E4 (repeated-split coverage).
- **M2 outcome (2026-12-07):** M2.1–M2.5 done on LLMRouterBench except the rule router; E2 *supported* on that one suite and E4 criterion met (MEASURED, [benchmarks/README.md](../benchmarks/README.md#results)). Deferred: E1 (incl. the RouteLLM-MF baseline), E3, the second G1 suite, the rule router, LODO and per-family floors.
- **M2b outcome (2026-12-07):** second suite AutoBench ARB 2026-10 (CC-BY-4.0); rule router, per-family floors, cost-estimator study, E3 on an extended grid and HLE diagnosis done (pre-registered, [protocols/m2b_g1_completion.md](../benchmarks/protocols/m2b_g1_completion.md)). **G1: FAIL** — suite 2 *not supported* (Δ ≈ 0, CI includes 0, point < 0); strengthened (floors) G1 also FAIL. MEASURED, [benchmarks/README.md](../benchmarks/README.md#m2b--second-g1-suite-and-routing-validation-completion-2026-12-07). Still deferred: E1 and LODO. Per the gate, the learned-routing track (M5) stops unless the owner authorises a revised method with a new pre-registration.
- **Time-box:** M2 in this authorisation covers M2.1–M2.5 plus E2 (and E4 if feasible) on one suite. E1, E3 and the second G1 suite are explicitly deferred if they do not fit; deferrals are reported, not hidden.

**Acceptance:** each experiment reproducible from one command; reports with CIs and verdicts.
**Gate G1:** E2 primary endpoint on ≥ 2 independent public suites (ROUTING §8). *Not supported* → stop learned-routing track; document; continue M3a/M4/M6/M7.

### M3a — Constraint routing and decision records (after M1)
- Constraint filter RT-3a with classification precedence (TN-2) and regions (TN-6); egress invariant applied to embeddings and all adapter call sites (TN-7).
- `static`/`cheapest`/`rule` strategies online; compact decision records; coarse headers; 422/503 semantics.
- Online/offline parity test (same inputs → same decision in gateway and `nexus-eval`).

**Acceptance:** property tests "no egress below classification/outside region" pass at every call site.
- **M3a outcome (2026-12-08):** done; see "M3a implementation" below for scope and the acceptance evidence.

### M3b — Admission evals and reference workload (after G1)
- EV-8 admission-eval CLI: frozen workload × candidate models, **cost estimate + explicit owner approval before any paid run**; responses cached and versioned.
- Judge protocol v1 (separate train-label and test judges; human calibration subset per family — U-03).
- Run E2 on the current-model reference workload with a frozen price snapshot.

**Gate G2:** E2 primary endpoint on current models. *Supported* → M5. *Not supported* → document, skip M5.

### M4 — Reliability and budgets (after M3a)
- Retries pre-first-byte with retry budget; 429 → `quota_exhausted`; error breaker; timeouts; fallback chains through RT-3 (RL-1…RL-5).
- Budgets: Postgres ledger + Redis counters; per-attempt reservations with leases; sweeper; counter rebuild on Redis epoch change; output-cap policy; hard budgets fail closed (AC-3, RL-6).
- Rate/concurrency limits per key/tenant/deployment (AC-2).
- Anthropic adapter (PV-3).
- Fault-injection and budget-race suites (Redis restart, gateway kill, fallback price jumps).

**Acceptance:** acceptance criteria 3 and 4 of REQUIREMENTS §4 met with MEASURED results.

- **M4 outcome (2026-12-08):** retries, fallback chains, breakers, quota tracking, timeouts, tenant/key rate and concurrency limits (Valkey, ADR-022 resolves U-14) and hard/soft budgets with atomic per-attempt reservations, idempotent settlement and a lease sweeper are implemented. Gate: 465 tests pass with integration and isolation suites mandatory (Postgres + PgBouncer + Valkey). MEASURED on one Windows 11 / 16-CPU host, mock providers, [run artefact](../benchmarks/results/m4-fault-injection-20261208T141034Z/) at a clean tree: provider outage — 200/200 requests succeeded (16 concurrent, half streaming) with one of two deployments dead; the breaker limited attempts to the dead deployment to 20 (400 without it). Hard-budget race — 60 concurrent requests against a USD 0.0005 limit: 4 admitted, 56 refused with `budget_exceeded`, spend USD 0.000104 ≤ limit, 0 left reserved, ledger spend equal to the request-log sum. Integration suites also cover two-replica budget races, duplicate settlement, settle-vs-sweep, crash recovery, Valkey outage and state loss, lease expiry, and cross-tenant isolation.
- **Deferred (documented in ADR-022 / SECURITY §12):** Anthropic adapter (PV-3) and shared breaker state (evaluated in the ADR-022 addendum, not implemented). Per-deployment limits, reservation retention, pub/sub invalidation and per-key/project budgets were delivered by the M4 hardening pass and M6 below.
- **M4 hardening outcome (2026-12-08):** a stream closed before its first event now settles and releases its reservation; per-deployment concurrency and TPM limits (shared across replicas); `strict` rate-limit mode (503 while Valkey is down); settled-reservation retention; provider overrun accounting. The pre-registered [m4 overhead protocol](../benchmarks/protocols/m4_overhead.md) was run [before](../benchmarks/results/m4-overhead-20261208T142256Z-38d0df95/) and [after](../benchmarks/results/m4-overhead-20261208T143356Z-7df083c9/) cutting the reservation to one round trip (MEASURED, one Windows host, mock provider, one mock worker): small non-streaming c = 1 overhead p50 11.21 ms → 1.31 ms for ungoverned tenants (NF-1 met); 6.83 ms p50 / 16.71 ms p99 for tenants with a budget and limits (NF-1 missed for that class; +29 ms p50 at c = 16 from row contention). Not optimised further.

### M5 — Online learned routing (only if G2 passed)
- Local ONNX embedding in a bounded worker pool; latency + memory benchmark (E8) → resolves U-02.
- Shared mmapped global index + tenant indices; server-built, signed, data-only policy artefacts (ADR-018); pub/sub activation; lazy rollback.
- kNN strategy online with μ*(α) grid; low-support escalation; health-aware effective cost; exploration rate (off by default).

**Acceptance:** REQUIREMENTS §4 criterion 2; NF-2 met or a documented redesign.

### M6 — Multi-tenant governance (after M4)
- Admin API for tenants/projects/keys/routes/models/prices/budgets with authorisation matrix (AC-6); operator-only tiers and global config.
- Audit log (insert-only, hash chain) (SECURITY §8).
- Exact cache with tenant+project+classification scope, encryption and constraint re-check (CA-1).
- Data inventory, retention jobs, tenant deletion with crypto-shredding ledger; backup/restore drill (TN-8, OP-2).
- Expand/contract migration discipline (OP-1); rotation runbooks (OP-3); price workflow (OP-4).

**Acceptance:** isolation suite extended to cache/admin; deletion test; restore drill documented.

- **M6 outcome (2026-12-08), scope as authorised by the owner:** tenant and project lifecycle; operator / tenant_admin / viewer authorisation matrix with audited refusals; scoped, expiring, revocable admin credentials with cascading revocation; `nexus_admin` database role (the data-plane role lost every control-plane write); key create/revoke/rotate with grace and budget split; cross-replica invalidation over Valkey with cache bypass, heartbeat and generation counters; tighten-only privacy, region and model policy for tenant admins; per-tenant usage retention and deleted-tenant purge; hash-chained, content-free admin audit with verification; usage reports by project, key, model and day; redacted configuration view with a drift fingerprint; project and key budgets reserved atomically with the tenant budget (ADR-023). Gate: 519 tests pass with the integration and isolation suites mandatory (Postgres + PgBouncer + Valkey), including property-based RBAC tests and adversarial tests for cross-tenant access, escalation, revocation across replicas, stale caches, concurrent policy changes, scoped budget races, audit integrity, retention and deletion, and database and Valkey outages. Independent architecture, implementation and security reviews were run; their high findings were fixed and re-verified.
- **M6 follow-up outcome (2026-12-08):** the two M4 regression tests left open (a stream stalled mid-response ends at the total deadline and settles; every limiter script call stays within one Valkey cluster slot); the key-rotation budget rollover verified (the successor's next period opens at the full limit, not the carried remainder); stale authorisation after a failed invalidation publish bounded by the Postgres control epoch (ADR-023 addendum); and a reproducible local backup/restore drill (`scripts/backup_restore_drill.py`). Drill, MEASURED on one Windows 11 host against the Compose Postgres 17.12 at a clean tree ([artefact](../benchmarks/results/backup-restore-drill-20261208T191100Z-9155adac/drill.json)): `pg_dump -Fc` 2.34 s (19.7 MB), `pg_restore` into a scratch database 4.13 s, verification 0.11 s; 16 tables and 445,092 rows equal, RLS forced on every table, 32 policies and the migration ledger equal, the audit chain (1,142 records) verifies with the same head hash. The drill is single-host: no PITR/WAL archiving, no off-host or encrypted backup copy, no restore-time objective (SECURITY §12).
- **Not delivered from the original M6 list (deferred):** exact cache (CA-1), crypto-shredding ledger, PITR and off-host backups (OP-2 beyond the local drill), expand/contract migration discipline (OP-1), rotation runbooks (OP-3), price workflow (OP-4), OIDC/MFA, external audit anchoring.

### M7 — Regression gate and shadow mode (after M5 or M6)
- EV-4 CI gate (paired CIs, LtT certification, family floors); gate-set rotation.
- Shadow mode (RT-5) reporting disagreement and predicted change.
- Grafana dashboards as code (OB-4).

**Acceptance:** a deliberately degraded policy is blocked by the gate. → **MVP complete.**

- **M7 outcome (2026-12-08), adapted to G1 FAIL (ADR-024):**
  - *Delivered:* versioned datasets with fingerprints; deterministic pluggable evaluators; experiment configurations with model and route arms; precomputed and loopback endpoint executors with budgets; paired-bootstrap reports with Bonferroni-adjusted quality, cost, error-rate and p95-latency gates (pass / regression / inconclusive); CLI `run`/`compare`/`history` with exit code 3 on regression; operator-only run history API; tenant shadow policies evaluated in the request path without serving, recorded in decision records, with metrics and an audited admin API and report.
  - *Gate:* 576 tests pass with the integration and isolation suites mandatory. Independent security, architecture and implementation reviews found no critical issue. The high findings were fixed and tested: generated run ids that could not be registered, and unbounded spend through a loopback gateway.
  - **Acceptance (MEASURED, one Windows host, clean tree at `12e8f10e`):** deliberately degraded policies are blocked, and every run with a degraded arm exits 3.
    - [E2](../benchmarks/results/eval-e2-route-policies-20261208t193830z-12e8f10e/report.md): against `static-gpt-5` on a 3,000-item LLMRouterBench sample, `cheapest-3` scores −0.163 quality (95 % CI −0.182 to −0.144, Bonferroni-adjusted) and `rule-long-to-gpt-5` scores −0.151 (−0.171 to −0.132). Both are flagged as regressions; costs were 0.026× and 0.354× the baseline.
    - [E1](../benchmarks/results/eval-e1-model-comparison-20261208t193821z-12e8f10e/report.md) (model comparison):
      - `gemini-2.5-pro` scores +0.016 quality (−0.005 to +0.036), not significant, and its cost ratio is 2.09× (1.95–2.23), so it is flagged by the cost gate.
      - `qwen3-235b-a22b-2507` scores −0.041 (−0.064 to −0.019) at 0.030× cost. The interval straddles the 0.02 tolerance, so the verdict is **inconclusive**.
    - [E3](../benchmarks/results/eval-e3-mock-latency-reliability-20261208t193840z-12e8f10e/report.md) (mock provider on loopback, not the gateway; 80 synthetic items):
      - a 40 ms TTFT arm has p95 47.5 ms against 3.0 ms, so the latency gate fires;
      - a truncating arm loses all quality;
      - a 503 arm has a 100 % error rate.
      - With 0 errors in 80 items the error-rate gate stays inconclusive at a 5 % limit: there are too few items to prove a rate below 5 %.
    - These are offline measurements on public or synthetic data, not production routing improvements.
  - *Not delivered:*
    - the gate blocking route activation automatically;
    - Learn-then-Test certification and per-family floors;
    - gate-set rotation;
    - prompt-variant arms;
    - Grafana dashboards as code (OB-4);
    - a shadow overhead benchmark;
    - offline application of deployment constraints to precomputed route arms.

### Post-MVP (P2), in suggested order
1. Guardrails: PII detector (local, pinned model files) feeding classification; injection classifier; output checks — each with published effectiveness metrics.
2. Online judging (EV-5) with paired reference sampling; μ adaptation (E9); OPE.
3. Logistic/MF routers; cascade (E5).
4. Content logging (TN-3), BYO deployments/keys (TN-4), subject erasure API, OIDC admin.
5. Gemini adapter, vision, Anthropic ingress, Responses API (U-16).
6. Next.js console (U-04).
7. Helm chart, Terraform (validate/plan only), load tests on temporary infrastructure **with explicit approval and budget**, public benchmark report.

### M3a implementation (2026-12-08)

**Scope delivered** (requirement IDs in brackets):
- One pure selection function, `nexus.policy.selection.select_model`, for routes and concrete aliases. It applies the hard-constraint filter: tenant allow-list, key allow-list, privacy tier, tenant regions, route regions, capabilities, context window and price [RT-3a, TN-2, TN-6]. A deterministic strategy then orders only the eligible candidates [RT-1]. A choice outside the eligible set fails closed with 503 (an internal fault) [ADR-013].
- Strategies:
  - `static`: first eligible candidate in declared order;
  - `cheapest`: lowest estimated request cost, ties broken by preferred region then declared order;
  - `rule`: first matching rule with an eligible target, else `default_model`, else fail closed.

  Rules can condition on input tokens, capability and classification. Preferences are soft (`prefer_regions`, `assumed_output_tokens`) [RT-2].
- Versioned, immutable, data-only routes per tenant with activation (`route`, `route_active`, migration 0003, forced RLS). A route name may not shadow a visible alias. Learned strategies are refused by validation and by a DB CHECK [RT-1, RT-9 precursor].
- Every decision record holds:
  - the route and version;
  - each candidate's status (eligible with rank, or the first violated constraint);
  - a content-free input snapshot [RT-4, ADR-021].

  Records are retrievable through the admin API (`GET /admin/v1/tenants/{t}/decisions/{request_id}` and a recent list). Offline replay (`nexus.evaluation.replay`) re-derives a stored decision [online/offline parity].
- Coarse response headers: `x-nexus-model`, `x-nexus-route-reason`, `x-nexus-policy-version`. Detailed reasons appear only in decision records.
- The egress permit re-checks tier and the tenant regions narrowed by the route regions; an empty intersection fails closed [TN-7].
- Admin endpoints manage routes (create version, activate, deactivate, list versions) and the tenant allow-list. This is a minimal management plane needed to exercise M3a; the authorisation matrix and per-tenant admin roles remain M6.

**Acceptance evidence:**
- Property tests: Hypothesis, 1,500 examples, across random registries, requirements, route policies and requested aliases. They show that the chosen model always satisfies every hard constraint, restated independently of the filter. They also show that every considered candidate is either eligible or carries a reason, and that selection fails closed when nothing is eligible. M3a has one call site carrying tenant content (inference); the gateway's adversarial test shows that a rogue strategy cannot bypass the filter.
- Parity: a property test (800 examples) shows that replaying the JSON-round-tripped snapshot gives the identical decision and exclusions. Integration tests replay records read back through the admin API.
- Isolation: tests run as `nexus_app` through PgBouncer and cover:
  - routes, activation, the tenant allow-list and decisions are invisible and unwritable across tenants;
  - versions cannot be updated or deleted;
  - the DB refuses `knn`.
- End to end: a test through the OpenAI SDK covers:
  - a route created via the admin API, then activated;
  - a routed request with headers;
  - the persisted decision retrieved and replayed;
  - the tenant allow-list narrowing to fail-closed.

**Not in M3a (by design):** fallbacks, retries, budgets and circuit state (M4); shadow mode and sampled full records with health snapshots (M5/M7); learned routing (disabled; gate G1 failed).

### Backend completion and console (2026-12-09)

Gated route activation (ADR-025), bounded executor spend, the strict shadow cap, the exact cache (ADR-026), the Anthropic and Gemini adapters (ADR-027), Grafana dashboards, and the management console as a server-side BFF (ADR-028) with a synthetic demo tenant. Evidence: the console's Playwright suite (axe, roles, tenant confinement, gate refusal, streaming) and the backend quality gate.

### F1 — Release readiness (2026-12-09)

Containers for the gateway and the console (non-root, digest-pinned bases), a Compose platform with an HTTPS reverse proxy and health-ordered start-up, CI jobs for the console, the images and full-stack end-to-end tests, a fresh-checkout install on an empty database, a backup/restore drill on the containerised stack, runbooks ([DEPLOYMENT.md](DEPLOYMENT.md), [OPERATIONS.md](OPERATIONS.md)), screenshots by module in `docs/evidence/screenshots/`, and the README, case study and demo script. **Not included:** OIDC/MFA (documented as absent), public deployment, repository publication.

### Console design phase (2026-12-09, authorised before publication)

The Switchyard design system ([DESIGN_SYSTEM.md](DESIGN_SYSTEM.md)), instant persisted themes, an
operational overview with interactive charts and period comparisons, redesigned decision,
funnel, gate, route, shadow, reliability and sign-in pages, latency percentiles in usage reports,
and a labelled synthetic 27-day demo history (`scripts/seed_history.py`). Evidence: the
before/after images in `docs/evidence/before-after/`, the e2e suite (axe in both themes) on the
production containers.

## 4. Definition of done (every milestone)
- Acceptance criteria demonstrated by automated tests or reproducible scripts.
- Lint, types, import contracts, tests, isolation suite and security scans pass.
- Docs and ADRs updated; numbers labelled TARGET/MEASURED; `U-xx` items resolved where the milestone needed them.
- No secrets; no content in logs/traces.
- Short milestone report: built, measured, limitations, risks.

## 5. Top engineering risks

| Risk | Impact | Likelihood | Mitigation |
|---|---|---|---|
| Learned routing fails to beat the non-routing hull | High | Medium | Two gates before online build; honest repositioning |
| No labels for current models | High | High (certain without action) | Admission evals (M3b) with approved budget |
| Evaluation spend | Medium | Medium | Public data first; estimate + approval before paid runs; responses cached |
| Python overhead / CPU work on event loop | Medium | Medium | Worker pools; measure in M1/M5; rewrite trigger |
| Budget correctness under failures | High | Medium | Postgres ledger, per-attempt leases, race/fault suites |
| Labels noisy/biased | High | Medium | Judge separation, human calibration per family |
| Scope creep | High | High | MVP cut in REQUIREMENTS §1; P2 list explicit |
| Dataset licences | Medium | Medium | M2.1 check; fallback to self-generated open-model data |
| Streaming semantics across providers | Medium | High | Contract fixtures; normalised chunk model |
