# NEXUS — System Architecture

**Status:** Draft v2 (revised after independent review) · Related: [REQUIREMENTS.md](REQUIREMENTS.md), [ROUTING_ENGINE_DESIGN.md](ROUTING_ENGINE_DESIGN.md), [SECURITY.md](SECURITY.md), [TECH_STACK.md](TECH_STACK.md), [DECISIONS.md](DECISIONS.md)

## 1. Architectural style

A **modular monolith** (ADR-001): one Python codebase, one repository, with strict internal module boundaries, deployed as two process types from the same image:

- `nexus-gateway` — the latency-critical data plane (HTTP API).
- `nexus-worker` — background jobs (log batching, evaluation runs, judge scoring, index rebuilds).

Plus an offline `nexus-eval` CLI (same package) and, later, a `nexus-console` Next.js app. No message broker, no separate analytics store and no Kubernetes are required for the MVP. Each is introduced only when a documented trigger fires (Section 11).

## 2. Context diagram

```mermaid
flowchart LR
  subgraph Clients
    A[Apps using OpenAI SDK]
    OP[Operators / CI]
  end
  subgraph NEXUS
    GW[nexus-gateway]
    WK[nexus-worker]
    EV[nexus-eval CLI]
    PG[(PostgreSQL + pgvector)]
    RD[(Redis)]
  end
  subgraph Providers
    P1[OpenAI-compatible APIs]
    P2[Anthropic]
    P3[Gemini]
    V[vLLM / Ollama self-hosted]
  end
  subgraph Observability
    OC[OTel Collector]
    PR[Prometheus]
    GF[Grafana]
    LF[Langfuse optional]
  end
  A -->|/v1/chat/completions| GW
  OP -->|admin API| GW
  OP --> EV
  GW --> PG
  GW --> RD
  GW --> P1 & P2 & P3 & V
  WK --> PG
  WK --> P1 & V
  EV --> PG
  GW -->|OTLP| OC
  WK -->|OTLP| OC
  OC --> PR --> GF
  OC -.-> LF
```

## 3. Module boundaries (inside the monolith)

| Module | Responsibility | Depends on | Must not depend on |
|---|---|---|---|
| `api` | HTTP schemas (OpenAI-compatible), SSE, error mapping, admin endpoints | `pipeline`, `auth` | providers directly |
| `auth` | API key verification, admin OIDC, principal resolution | `store` | — |
| `pipeline` | Orchestrates the request lifecycle as explicit stages | all domain modules | `api` |
| `policy` | Tenant/route config, privacy classification, hard constraints | `store`, `guardrails` | `providers` |
| `routing` | Candidate scoring and selection (pure functions + model artefacts) | `routing.features` | I/O (receives data, returns decisions) |
| `providers` | Adapters: request translation, streaming normalisation, error taxonomy | `resilience` | `routing`, `policy` |
| `resilience` | Retries, circuit breakers, health stats, timeouts | `store` (Redis) | — |
| `metering` | Token/cost accounting, budget reservations, rate limits | `store` | — |
| `cache` | Exact (P1) and semantic (P2) response cache | `store` | — |
| `guardrails` | Detector plug-in interface + integrations | — | — |
| `telemetry` | OTel setup, GenAI attribute mapping (version-pinned), metrics | — | — |
| `store` | Postgres/Redis access, migrations, RLS session setup | — | — |
| `evaluation` | Datasets, runners, scorers, baselines, reports | `routing` | `api` |
| `worker` | Job queue consumer, scheduled jobs | `evaluation`, `store` | `api` |

Boundaries are enforced in CI with an import-linting tool (decision in TECH_STACK). `routing` is deliberately I/O-free so the **same code** runs online in the gateway and offline in `nexus-eval` — this is what makes offline results representative of production behaviour.

## 4. Request lifecycle

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant G as Gateway (pipeline)
  participant R as Redis
  participant P as Postgres
  participant RT as Router
  participant PV as Provider
  C->>G: POST /v1/chat/completions (Bearer key)
  G->>G: Parse & validate (schema, size limits)
  G->>R: Auth cache lookup (key hash)
  alt miss
    G->>P: Load key, tenant, route config
  end
  G->>R: Rate limit (token bucket, atomic)
  G->>G: Classify data (header / key default / PII detector)
  G->>R: Exact-cache lookup (if eligible) + constraint re-check on hit
  G->>RT: Candidates + features + constraints (embedding in worker pool)
  RT-->>G: Ranked eligible models + decision record
  loop per attempt until success or chain exhausted (before first byte only)
    G->>R: Reserve worst-case cost for THIS candidate (lease, request id)
    G->>PV: Upstream call (stream, include_usage)
    PV-->>G: First token / error
    G->>R: On failure: settle billed fraction, release remainder
  end
  G-->>C: SSE stream (normalised chunks, heartbeats while waiting)
  G->>G: Durable usage write (buffer → Postgres ledger; local spill file if PG slow)
  G->>R: Settle reservation to actual cost, update health stats
```

**Stage contract.** Each stage is a function `(RequestContext) -> RequestContext | Rejection`. Stages are ordered in `pipeline` and individually traced. This makes it explicit where policy is enforced and testable stage-by-stage.

**Ordering rationale.**
- Rate and concurrency limiting precede expensive work (classification, embedding) to bound denial-of-wallet attacks.
- Classification precedes caching and routing because both depend on the privacy tier.
- Budget reservation happens **per attempt** inside the retry/fallback loop because each candidate has a different worst-case cost; a candidate that fails the reservation is skipped like any other ineligible model. Invariant (property-tested): reserved ≥ actual cost for every attempt.
- **CPU-bound work never runs on the event loop.** Embedding and (P2) detectors run in a bounded thread/process pool with timeouts and input-length caps; pool saturation returns a fast `503` rather than stalling all streams.
- Usage writes are buffered off the hot path but **never dropped**: batches are grouped by tenant (one transaction with tenant context each), and if Postgres is slow or down they spill to a local append-only file that is replayed on recovery. Budget enforcement uses Redis counters that are a rebuildable cache of the Postgres ledger (ADR-017).

## 5. Data model (Postgres)

```mermaid
erDiagram
  TENANT ||--o{ PROJECT : has
  TENANT ||--o{ API_KEY : issues
  PROJECT ||--o{ API_KEY : scopes
  TENANT ||--o{ ROUTE : defines
  ROUTE }o--|| ROUTER_POLICY : "active version"
  MODEL_DEPLOYMENT ||--o{ PRICE : "priced by (effective_from)"
  TENANT ||--o{ BUDGET : limits
  TENANT ||--o{ REQUEST_LOG : produces
  REQUEST_LOG ||--|| ROUTING_DECISION : explains
  TENANT ||--o{ EVAL_DATASET : owns
  EVAL_DATASET ||--o{ EVAL_ITEM : contains
  EVAL_RUN ||--o{ EVAL_RESULT : yields
  EVAL_ITEM ||--o{ EVAL_RESULT : "scored on"
  EVAL_ITEM ||--o| ITEM_EMBEDDING : "pgvector"
```

Key tables (abbreviated; full DDL comes with the M1, M3b (`eval_*`) and M6 migrations — the M2 offline lab is file-based and has no Postgres dependency):

| Table | Key columns | Notes |
|---|---|---|
| `tenant` | `id`, `name`, `classification_floor`, `allowed_regions[]`, `content_logging`, `retention_days` | |
| `api_key` | `id`, `tenant_id`, `project_id`, `prefix`, `hash`, `pepper_id`, `classification_floor`, `scopes`, `expires_at`, `revoked_at` | Hash = HMAC-SHA-256 with server pepper (keys are high-entropy, so a slow KDF is unnecessary) |
| `model_deployment` | `id`, `tenant_id` (NULL = global), `provider`, `model`, `endpoint`, `privacy_tier`, `tier_attested_by`, `region`, `context_window`, `capabilities[]`, `max_concurrency`, `tpm_limit`, `enabled` | Global rows operator-only; tenant rows default tier `public` |
| `price` | `deployment_id`, `input_per_mtok`, `output_per_mtok`, `cached_input_per_mtok`, `reasoning_per_mtok`, `effective_from` | Costs are recomputable historically |
| `route` | `id`, `tenant_id`, `name`, `candidates[]`, `quality_target`, `reference_model`, `latency_slo_ms`, `output_cap_default`, `output_cap_max`, `allowed_regions[]`, `default_model`, `fallback_chain[]`, `policy_version_id` | |
| `router_policy` | `id`, `strategy`, `params`, `artefact_uri` (internal storage only), `artefact_sha256`, `signature`, `training_data_hash`, `price_snapshot_id`, `gate_report_id`, `status` | Immutable once activated; data-only formats |
| `request_log` | `(id, ts)` PK, `tenant_id`, `route_id`, `model`, `status`, `in_tokens`, `out_tokens`, `reasoning_tokens`, `usage_estimated`, `cost_usd`, `ttft_ms`, `latency_ms`, `cache_hit`, `trace_id` | Range-partitioned by month; also the **usage ledger** |
| `routing_decision` | `(request_id, ts)` PK, `tenant_id`, `strategy`, `policy_version`, `chosen`, `reason_code`, `classification_inputs jsonb`, `top_candidates jsonb`; since M3a also `route`, `route_version`, `candidates jsonb` (every considered candidate: eligible + rank, or its exclusion reason) and `inputs jsonb` (content-free selection snapshot, replayable offline — ADR-021) | Every request; partitioned by month; **no DB-level FK** to `request_log` (linked by `(request_id, ts)`; batched async writes make FKs fragile) |
| `route`, `route_active` (M3a) | `(tenant_id, name, version)` PK, `definition jsonb` (`static`/`cheapest`/`rule` only, DB CHECK); `route_active (tenant_id, name) → version` | Tenant-owned, forced RLS; versions immutable (no UPDATE/DELETE grant); activation is a pointer |
| `routing_decision_full` | `(request_id, ts)`, `tenant_id`, `candidates jsonb`, `excluded jsonb`, `health_snapshot jsonb`, `propensity`, `shadow jsonb` | Sampled / shadow / opted-in only; partitioned by day; 30-day retention |
| `budget` / `budget_reservation` (M4) | budget: `(tenant_id, period_start)` PK (calendar month, UTC), `limit_usd`, `mode` (`hard`/`soft`), `soft_alert_ratio`, `reserved`, `spent`; reservation: `(tenant_id, request_id, attempt)` PK, `deployment_id`, `amount`, `state`, `settled_amount`, `settled_by`, `lease_expires_at` | Postgres is the ledger **and** the atomic enforcement point (ADR-022); forced RLS; reservations never deleted by the app role |
| `rate_limit` (M4) | `tenant_id`, `api_key_id` (NULL = tenant-wide), `requests_per_minute`, `tokens_per_minute`, `max_concurrency` | Returned by `auth_lookup`; counters live in Redis/Valkey; forced RLS |
| `routing_decision.attempts` (M4) | jsonb list of `{model, outcome, status}` per upstream attempt | Shows retries, fallbacks, breaker and budget skips |
| `request_content` | `request_id`, `tenant_id`, `messages_enc`, `response_enc`, `key_version`, `expires_at` | P2, opt-in only (TN-3); encrypted |
| `eval_item` | `id`, `dataset_id`, `tenant_id`, `cluster_id`, `classification`, `input_enc`, `reference_enc`, `rubric`, `task_family`, `split` | `split` ∈ train/dev/calib/test by cluster, assigned once |
| `eval_result` | `run_id`, `item_id`, `model`, `score`, `in_tokens`, `out_tokens`, `cost_usd`, `latency_ms`, `judge_model`, `judge_version` | Feeds router training |
| `item_embedding` | `item_id`, `tenant_id`, `embedding_model`, `vector` | HNSW index per embedding model |

All tenant-owned tables have forced RLS policies on `tenant_id = current_setting('nexus.tenant_id', true)`, set transaction-locally; global rows use `tenant_id IS NULL` (read-only to tenants). Auth bootstrap, worker roles, batch writes and pooler rules are specified in [SECURITY.md §5](SECURITY.md). RLS exists **from the first migration** (M1), with a single seeded tenant until multi-tenant admin arrives.

**Volume and retention (arithmetic, not measurement).** At 300 RPS sustained, each per-request table receives ≈ 26 M rows/day. A full decision record of ~2 KB would be ≈ 50 GB/day, which is why only the compact record is written for every request and the full record is sampled with short retention. Retention is enforced by dropping whole partitions.

**Hot-path data access.** Tenant/route/key/model config is read through an in-process cache invalidated by **Redis pub/sub** messages on admin writes (with a short TTL backstop). Security-tightening changes (key revocation, tier downgrade, allow-list removal) are published immediately; if an instance loses its pub/sub subscription it shortens its TTL to near zero until resubscribed (fail closed). The kNN index used online is loaded into memory per policy version (routing doc §6) rather than queried from pgvector per request, to meet NF-2.

## 6. API contracts

### 6.1 Data plane
| Endpoint | Contract |
|---|---|
| `POST /v1/chat/completions` | OpenAI Chat Completions schema. `model`: concrete alias or `nexus/route:<name>`. Extra NEXUS options in `extra_body.nexus` (e.g. `{"classification": "restricted", "quality_target": 0.9}`; classification can only be raised; quality target only within route bounds and a calibrated α grid). |
| `GET /v1/models` | OpenAI list format; routes appear as models. |
| `POST /v1/embeddings` | OpenAI schema; passes the hard-constraint filter (no quality routing). |
| Response headers | `x-nexus-request-id`, `x-nexus-model`, `x-nexus-route-reason` (coarse), `x-nexus-cache`, `x-nexus-cost-usd`; exposure configurable per key |
| Errors | OpenAI error envelope `{error: {type, code, message, param}}`; NEXUS codes: `no_eligible_model` (422, policy/capability/context), `upstream_unavailable` (503 + `Retry-After`, transient exclusions), `budget_exceeded` (402/429 per OpenAI convention — U-17), `rate_limited` (429), `policy_blocked` (403). Detailed reasons only in admin-visible decision records. |
| Health | `GET /livez`, `GET /readyz` (readiness fails while draining or when config/policy not loaded) |

### 6.2 Control plane (`/admin/v1`, separate port, admin token in MVP / OIDC in P2)
CRUD for tenants, projects, keys (create returns secret once), model deployments, prices, routes, budgets; `POST /routes/{id}/policies:build` (server-side build from referenced datasets — **no artefact upload**) → gate run → `POST /policies/{id}/activate`; `GET /requests/{id}/decision`; evaluation datasets, admission evals and runs. An OpenAPI document is generated from code and committed; breaking changes require a version bump.

## 7. Failure handling

| Failure | Detection | Behaviour |
|---|---|---|
| Provider 5xx/timeout before first byte | Adapter error taxonomy | Retry with backoff within a global retry budget, then next eligible candidate (new reservation); update error breaker |
| Provider 429 | Status + `retry-after` | Honour `retry-after`; mark deployment `quota_exhausted` for that period (separate from error breaker, so one tenant's burst does not open the circuit for everyone); try next candidate |
| Provider failure mid-stream | Stream read error | SSE error event + `[DONE]`; bill input + counted output (estimated); no retry |
| Circuit open | Breaker state in Redis (+ local fallback) | Excluded by RT-3; half-open admits a small probe fraction |
| All candidates excluded | Constraint filter | Transient-only exclusions → `503 upstream_unavailable` + `Retry-After`; otherwise `422`; privacy/region never relaxed |
| Redis down | Connection errors | Local rate limits = configured limit ÷ replica count; cache off; circuit state local; **hard budgets fail closed**; counters rebuilt from the Postgres ledger when Redis returns (epoch check detects restarts/failovers) |
| Postgres down | Pool errors | Serve with cached config (≤ 60 s, shorter for security-relevant entries); usage spilled to local disk and replayed; admin API unavailable |
| Gateway crash mid-request | Lease expiry | Sweeper settles expired reservations against durable usage (or provider-side estimates) — no permanent lock-out, no silent release |
| Worker pool (embedding) saturated | Queue depth / timeout | Fast `503` for routed requests, or route to `default_model` if the tenant configured that (still constraint-checked) |
| Guardrail detector down (P2) | Timeout | Classification detector fails closed; advisory detectors fail open with metric |
| Router artefact load / signature failure | Activation check | Keep previous active policy; if none, route behaves as `static` (default model, constraint-checked) and alerts |
| Client disconnect | ASGI disconnect | Cancel upstream; bill per GW-9 |
| Shutdown / deploy | SIGTERM | Readiness fails, in-flight streams drained up to grace period, then terminated with SSE error event |

## 8. Observability strategy

- **Traces:** One trace per request. Span names and attributes follow OTel GenAI conventions **pinned to a specific semconv version**; attribute mapping isolated in `telemetry.genai` so renames are a one-file change. Content is never attached to spans unless TN-3 opt-in.
- **Metrics (Prometheus):** RED metrics per route/model/provider; `nexus_gateway_overhead_seconds` (wall time minus upstream time); TTFT; tokens and cost counters; budget utilisation; cache hit/miss; breaker state; routing choice distribution; router predicted vs realised quality (from sampled evals).
- **SLOs:** Availability and overhead SLOs with multi-window burn-rate alerts; **quality SLO** per route from EV-5 sampling.
- **Logs:** JSON, trace-correlated, secrets/content redacted by a logging filter tested in CI.
- **Analytics:** Postgres partitioned tables + SQL views for cost/usage reports in the MVP (ClickHouse trigger in §11).

## 9. Deployment topology

### 9.1 Development / demo (Docker Compose)
```mermaid
flowchart TB
  subgraph Host["Single host (4 vCPU / 16 GB)"]
    GW[gateway x1-2]
    WK[worker x1]
    PG[(postgres+pgvector)]
    RD[(redis)]
    OC[otel-collector]
    PR[prometheus]
    GF[grafana]
    MK[mock-provider]
    OL[ollama optional, CPU]
  end
```

### 9.2 Production reference (Kubernetes, P2)
- Gateway `Deployment` (HPA on CPU + in-flight requests), ≥ 3 replicas across zones; `PodDisruptionBudget`.
- Worker `Deployment` (scaled on queue depth).
- Managed Postgres (HA) with pgvector; managed Redis (replicated).
- vLLM on a GPU node pool for `restricted` models, exposed only inside the cluster (NetworkPolicy).
- OTel Collector as DaemonSet/gateway with a content-redaction processor; Prometheus/Grafana via existing platform stack.
- Public ingress (TLS) for the data plane only; admin port on an internal ingress.
- Egress: platform provider domains allowed directly; tenant BYO endpoints only via a dedicated egress proxy with its own policy (SECURITY §3.2).
- `terminationGracePeriodSeconds` sized for long reasoning streams; SSE heartbeats keep idle-timeout proxies open.
- Packaged as a Helm chart; cloud resources described by Terraform modules (**plan only, no apply** in this project phase).

## 10. Testing strategy

| Level | Scope | Tooling (see TECH_STACK) |
|---|---|---|
| Unit | Routing math, constraint filter, budget arithmetic, breaker state machine, schema translation | pytest, property-based tests (Hypothesis) for invariants (e.g. "fallback never lowers privacy tier", "reserved ≥ actual cost") |
| Contract | Each adapter against recorded provider fixtures and the OpenAI schema; SSE framing | Recorded fixtures (no live keys in CI) |
| Integration | Gateway + Postgres + Redis + mock provider in containers | Testcontainers / Compose |
| Isolation | Cross-tenant access attempts across API, cache, logs, decisions, indices — **from M1**, run through the real connection pooler | Dedicated suite, required in CI |
| Fault injection | Provider errors, latency spikes, Redis/Postgres outages | Mock provider error modes; container kill |
| Performance | Overhead, throughput, streaming concurrency | k6 or Locust against mock provider; results committed with hardware spec |
| Evaluation | Router regression gate on frozen eval sets | `nexus-eval` in CI |
| Live smoke (manual / nightly, opt-in) | Real providers with low-cost models | Disabled by default; requires secrets in CI secret store |

## 11. Evolution triggers (when to add distributed components)

| Component | Add when (measured) | Until then |
|---|---|---|
| ClickHouse | Sustained > ~50 RPS average (≈ 4 M rows/day, > 100 M rows within a month) **and** analytical queries p95 > 2 s on partitioned rollups, or Langfuse is adopted (it brings ClickHouse) | Postgres partitions + hourly rollup tables; compact decision records |
| Kafka / Redpanda | Multiple independent consumers of the request stream or sustained > 5k events/s with durability needs | In-process buffer + local spill file (ADR-006) |
| Separate router service | Router needs GPU or a different runtime, or its latency budget forces isolation | In-process library |
| Gateway rewrite in Go/Rust | NF-1 missed after profiling and optimisation | Python/uvicorn |
| Kubernetes | Multi-node production deployment | Docker Compose |

## 12. Hardware and operating cost estimates

All costs are **estimates** with assumptions stated; verify current cloud pricing before committing.

| Environment | Resources | Rough cost |
|---|---|---|
| Local development | 4+ cores, 16 GB RAM, Docker. Optional: Ollama with a ~1–3 B model on CPU for realistic local runs | $0 |
| Self-hosted GPU (restricted tier) | One 24 GB GPU (e.g. L4 / A10G / RTX 4090 class) serves a 7–8 B model in 16-bit or larger models quantised | Cloud on-demand ~ $0.7–1.5/h for L4/A10G class (verify); use only for timed experiments |
| Small cloud demo | 1 VM 2–4 vCPU / 8 GB running Compose; managed or containerised Postgres | ~ $30–80 / month (verify) |
| Production reference (per region) | 3× gateway (2 vCPU/4 GB), 1–2 workers, HA Postgres (2 vCPU/8 GB), Redis (1–2 GB), observability stack | Low hundreds USD / month excluding GPUs and LLM spend |
| Evaluation spend | Offline research on public precomputed datasets | ~$0 inference |
| Tenant eval generation | `N_items × N_models × (avg_in × p_in + avg_out × p_out)` + judge cost | e.g. 1,000 items × 5 models — compute with current price sheet before running |

LLM provider spend dominates any real deployment; NEXUS infrastructure cost is small relative to it, which is exactly why routing quality matters more than gateway micro-optimisation beyond NF-1.

## Deployment view (F1, 2026-12-09)

The containerised platform (`deploy/compose/platform.yml`, [DEPLOYMENT.md](DEPLOYMENT.md)) keeps the admin plane on loopback by sharing one network namespace between the gateway, the console and Prometheus:

```mermaid
flowchart TB
    subgraph host [Host: only 127.0.0.1 published by default]
        proxy[proxy: Caddy :443 to host :8443]
        subgraph pod [pod network namespace]
            gw[gateway :8080 data plane]
            adm[admin API + /metrics 127.0.0.1:8081]
            con[console :3100]
            prom[prometheus :9090]
            mock[mock :9100, demo profile]
        end
        mig[migrate, one-shot]
        pg[(postgres)]
        pgb[(pgbouncer)]
        vk[(valkey)]
        graf[grafana]
        otel[otel-collector]
    end
    proxy -->|/v1/*| gw
    proxy -->|other paths| con
    con --> adm
    prom --> adm
    gw --> pgb --> pg
    adm --> pg
    gw --> vk
    mig --> pg
    graf --> prom
    gw --> otel
```

A pause-style `pod` container owns the namespace, so any member restarts independently. The console is a server-side BFF (ADR-028): browsers hold only an encrypted session cookie, and every admin call carries the signed-in user's own credential to the admin API, which remains the authority on permissions.

