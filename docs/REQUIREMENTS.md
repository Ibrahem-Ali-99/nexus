# NEXUS — Requirements

**Status:** Draft v2 (revised after independent review, see [DECISIONS.md §Review log](DECISIONS.md#review-log)) · Priorities: **P0** = vertical slice, **P1** = MVP complete, **P2** = post-MVP.
Every requirement has an ID referenced by the roadmap and tests. Numeric values are **targets** unless stated otherwise.

## 1. Scope summary

| # | Capability | MVP scope | Priority | Build / integrate |
|---|---|---|---|---|
| 1 | Unified LLM gateway with streaming | Chat Completions, text + tools | P0 | Build |
| 2 | Multi-provider & self-hosted integration | OpenAI-compatible (incl. vLLM/Ollama) + Anthropic | P0/P1 (Gemini P2) | Build adapters; integrate vLLM/Ollama |
| 3 | Quality-constrained routing | Constraint filter + static/rule (P0); kNN online **only if E2 gate passes** (P1) | P0/P1 | Build |
| 4 | Semantic caching | Exact cache only | P1 exact / P2 semantic | Build on Redis |
| 5 | Fallback, circuit breaking | Yes | P1 | Build |
| 6 | API keys, budgets, quotas, rate limits | Yes | P0 keys / P1 rest | Build |
| 7 | Multi-tenancy & privacy-aware routing | RLS from first migration; classification by header/key/tenant floor | P0 RLS / P1 rest | Build |
| 8 | Guardrails | Interface only | P2 (PII detector, injection, output checks) | Integrate detectors |
| 9 | Tracing & observability | Yes | P0 | Integrate OTel/Prometheus/Grafana |
| 10 | Automated evaluation & regression testing | Offline harness, admission evals, regression gate | P0/P1 | Build |
| 11 | Experimentation & benchmarking | Shadow mode | P1 shadow / P2 A/B, OPE | Build |
| 12 | Management dashboard | Grafana + admin API + CLI | P2 console | Build (Next.js) |
| 13 | Scalable deployment | Compose | P1 Compose / P2 Helm+Terraform | Integrate |

**Explicitly post-MVP (P2):** Gemini adapter, vision inputs, cross-protocol tool translation beyond OpenAI↔Anthropic, OIDC admin auth, content logging, PII-detector-driven classification, injection classifier, semantic cache, online judging (EV-5), logistic/MF routers, cascade, bandits, console.

## 2. Functional requirements

### 2.1 Gateway (GW)
- **GW-1 (P0)** `POST /v1/chat/completions` compatible with the OpenAI Chat Completions schema, including `stream: true` via SSE. Fields known to the OpenAI schema but not supported by every model (`logprobs`, `seed`, `n`, `parallel_tool_calls`, `response_format`, …) become **capability requirements** for routing (RT-3); `400` only when no eligible model supports a field, or for fields unknown to the schema. Nothing is silently dropped.
- **GW-2 (P0)** `model` is a concrete alias (`openai/gpt-x`) or a route (`nexus/route:<name>`). Concrete aliases pass through the same hard-constraint filter as routes.
- **GW-3 (P0)** Response headers `x-nexus-request-id`, `x-nexus-model`, `x-nexus-route-reason` (coarse code), `x-nexus-cost-usd`; exposure configurable per key (SECURITY T17).
- **GW-4 (P1)** `GET /v1/models` lists models and routes visible to the caller.
- **GW-5 (P1)** `POST /v1/embeddings` — routed through the hard-constraint filter (classification, region, allow-list); no quality routing.
- **GW-6 (P1)** Tool/function calling and JSON/structured output pass through; P2: vision.
- **GW-7 (P2)** Anthropic Messages-compatible ingress; Responses API support decision tracked as U-16.
- **GW-8 (P0)** Client disconnect cancels the upstream request.
- **GW-9 (P0)** Upstream streams always request usage (`stream_options.include_usage=true` for OpenAI-compatible); the usage chunk is stripped if the client did not request it. On cancel or mid-stream failure, usage = input tokens + counted output tokens, flagged `estimated=true`.
- **GW-10 (P1)** SSE heartbeat comments while waiting for first token (survive proxy idle timeouts); configurable request body and token-count limits (defaults documented).

### 2.2 Providers (PV)
- **PV-1 (P0)** OpenAI-compatible adapter (OpenAI, vLLM, Ollama, other compatible endpoints).
- **PV-2 (P0)** Deterministic mock provider (latency, token rates, error injection incl. 429 with `retry-after`, mid-stream drops).
- **PV-3 (P1)** Anthropic adapter. **PV-4 (P2)** Gemini adapter.
- **PV-5 (P0 minimal / P1 full)** Model registry: provider, endpoint, owner (`tenant_id` or global), prices with `effective_from`, context window, capabilities, privacy tier, region, retention attributes. P0 loads registry and prices from a versioned seed file into Postgres.
- **PV-6 (P0)** Usage from provider-reported tokens; local estimate flagged `estimated=true` otherwise; reasoning tokens recorded separately where reported.
- **PV-7 (P1)** All outbound HTTP uses one hardened egress client (SECURITY §3.2).

### 2.3 Routing (RT) — see [ROUTING_ENGINE_DESIGN.md](ROUTING_ENGINE_DESIGN.md)
- **RT-1 (P0)** Pluggable strategies: `static`, `cheapest`, `rule` (P0); `knn` (P1, gated on E2); `logistic`, `mf` (P2).
- **RT-2 (P1)** Route declares candidates, quality target α, reference model, latency SLO, output cap (default/max), default model, fallback chain, allowed regions.
- **RT-3a (P0)** Hard-constraint filter: allow-list, capability, context window, classification/privacy tier, region.
- **RT-3b (P1)** Adds circuit/quota state and budget headroom. No survivor → `503 upstream_unavailable` + `Retry-After` if all exclusions are transient, else `422 no_eligible_model`; detailed reasons only in the decision record.
- **RT-4 (P0 compact / P1 full)** Compact decision record for every request (chosen model, reason code, policy version, top candidates); full record (all candidates, health snapshot, shadow decisions) for a sample, shadow mode or opted-in tenants (ARCHITECTURE §5).
- **RT-5 (P1)** Shadow mode (disagreement and predicted change only).
- **RT-6 (P1)** Low-support escalation to `default_model`, which is itself subject to RT-3.
- **RT-7 (P2)** Cascade with post-hoc verification (non-streaming).
- **RT-8 (P2)** Online adaptation of the multiplier μ with paired reference sampling.
- **RT-9 (P1)** Router policies are server-built, data-only, signed, versioned artefacts activated only after the regression gate (EV-4).
- **RT-10 (P1)** Small configurable exploration rate with logged propensities (enables OPE); off by default.

### 2.4 Caching (CA)
- **CA-1 (P1)** Exact cache keyed by `(tenant, project, effective classification, route/model, HMAC(tenant cache key, normalized messages), params hash)` — keyed HMAC so a Redis compromise cannot confirm low-entropy prompts —; only for `temperature == 0` or explicit opt-in, no tools. Entries store producing model + tier; constraints RT-3a are re-checked on hit. Values encrypted with the tenant's cache DEK; TTL ≤ tenant retention; tenant namespace purged on deletion. Cached responses replay as SSE when the client streams.
- **CA-2 (P2)** Semantic cache, opt-in, with measured false-hit rate and error-rate control.
- **CA-3 (P1)** Bypass header; never shared across tenants.

### 2.5 Reliability (RL)
- **RL-1 (P1)** Retries with exponential backoff + jitter **only before the first byte** is sent to the client, bounded by a global retry budget. 429 honours `retry-after`.
- **RL-2 (P1)** Ordered fallback chain; every attempt passes RT-3 and gets its **own budget reservation** (AC-3).
- **RL-3 (P1)** Circuit breaker per deployment driven by 5xx/timeout rate; 429 drives a separate short-TTL `quota_exhausted` state, not the error breaker.
- **RL-4 (P1)** Timeouts: connect, TTFT, total.
- **RL-5 (P1)** Mid-stream failure → structured SSE error event; usage billed per GW-9.
- **RL-6 (P1)** Degradation: Redis outage → rate limits fall back to local limits divided by replica count; cache off; **hard budgets fail closed**; Postgres outage → cached config ≤ 60 s, usage spilled to local disk (never dropped), admin API unavailable.
- **RL-7 (P1)** Graceful shutdown drains in-flight streams up to a configured grace period; liveness and readiness endpoints.

### 2.6 Access, budgets, quotas (AC)
- **AC-1 (P0)** API keys: 256-bit, shown once, HMAC-hashed with versioned pepper, scoped to tenant/project/routes, expiry and revocation (propagated via pub/sub).
- **AC-2 (P1)** Rate limits: requests/min, tokens/min and **max concurrent requests** per key and tenant; per-deployment concurrency/TPM limits as routing constraints.
- **AC-3 (P1)** Budgets: Postgres is the ledger of record; Redis holds a rebuildable counter. Per-attempt reservation with lease + request ID (idempotent), reconciliation against durable usage, sweeper for expired leases, counter rebuild after Redis failover/restart. Soft (alert) and hard (reject) limits.
- **AC-4 (P1)** Budget-aware routing excludes candidates whose worst-case cost exceeds headroom.
- **AC-5 (P0 static token / P2 OIDC)** Admin API on a separate port; dev bootstrap token only with explicit `NEXUS_DEV_BOOTSTRAP=1`, single-use, refuses non-loopback bind.
- **AC-6 (P1)** Authorisation matrix per admin endpoint and role (SECURITY §4); global models, prices and privacy tiers are operator-only.

### 2.7 Tenancy, privacy, data (TN)
- **TN-1 (P0)** `tenant_id` + forced RLS on every tenant table **from the first migration**; isolation suite runs from M1.
- **TN-2 (P1)** Privacy tiers `public < zdr < restricted`. Effective classification = **max**(tenant floor, key floor, client-requested, detector result if enabled); client values can only raise it. All inputs recorded in the decision record.
- **TN-3 (P2)** Prompt/response storage off by default; opt-in per tenant with encryption and retention.
- **TN-4 (P2)** BYO deployments and provider keys; tenant-owned deployments default to tier `public` unless operator-attested.
- **TN-5 (P1)** Routing data and indices tenant-scoped; global index from public data only.
- **TN-6 (P1)** `allowed_regions` per tenant/route enforced as a hard constraint on every egress path.
- **TN-7 (P0)** **Egress invariant:** every outbound call carrying tenant content (inference, fallback, embeddings, judge, verifier, eval runs, detectors, telemetry exporters) passes the same classification/region/allow-list check.
- **TN-8 (P1)** Data inventory with retention and deletion for every store, including derived artefacts; tenant deletion SLA; per-subject erasure API (by request IDs or tenant-supplied subject tag) (P2).

### 2.8 Guardrails (GR) — see [SECURITY.md](SECURITY.md)
- **GR-0 (P1)** Detector plug-in interface; detectors run locally or are treated as egress (TN-7).
- **GR-1 (P2)** PII detector feeding classification (can only raise it; fail closed).
- **GR-2 (P2)** Prompt-injection/jailbreak classifier.
- **GR-3 (P2)** Output policies.

### 2.9 Observability (OB)
- **OB-1 (P0)** OTel trace per request with stage spans and GenAI attributes (pinned semconv).
- **OB-2 (P0)** Prometheus metrics incl. overhead histogram, TTFT, tokens, cost, cache, circuit/quota state, routing distribution.
- **OB-3 (P0)** Structured logs, trace-correlated, no secrets or content.
- **OB-4 (P1)** Grafana dashboards as code.
- **OB-5 (P2)** Optional Langfuse export; content never exported for `restricted` requests unless the exporter is operator-marked `restricted`.

### 2.10 Evaluation (EV) — see [EVALUATION_STRATEGY.md](EVALUATION_STRATEGY.md)
- **EV-1 (P0)** Offline harness on precomputed data with cluster-level 4-way splits, Learn-then-Test calibration, cluster bootstrap CIs, reproducible result artefacts.
- **EV-2 (P0)** Baselines: static, reference, cheapest, best-single, non-routing convex hull, oracle frontier, rule router, RouteLLM-MF (two-model slices).
- **EV-3 (P2)** Tenant eval datasets with judge scoring (judge is an egress destination).
- **EV-4 (P1)** Regression gate in CI on gate sets; blocks policy activation.
- **EV-5 (P2)** Sampled online judging and quality SLO alerts.
- **EV-6 (P2)** Cache false-hit evaluation.
- **EV-7 (P0)** Overhead/throughput benchmarks per payload profile and request class.
- **EV-8 (P1)** **Admission evaluation** CLI: run a route's frozen workload against candidate models with a cost estimate and explicit approval; required before a model participates in learned routing.

### 2.11 Console (UI)
- **UI-1 (P2)** Next.js console.

### 2.12 Operations (OP)
- **OP-1 (P1)** Expand/contract zero-downtime migrations; migration tests on seeded data.
- **OP-2 (P1)** Backup/PITR configuration and a documented restore drill (incl. re-applying crypto-shredding ledger).
- **OP-3 (P1)** Provider-key and pepper rotation runbooks.
- **OP-4 (P1)** Price-sheet update workflow (versioned, reviewed, effective-dated).

## 3. Non-functional requirements

| ID | Requirement | Target |
|---|---|---|
| NF-1 | Gateway overhead, **passthrough** class, small payload, mock upstream, gateway limited to 4 vCPU / 8 GB | p50 ≤ 5 ms, p99 ≤ 20 ms |
| NF-2 | Routing decision incl. local embedding (off event loop) | p50 ≤ 20 ms, p99 ≤ 60 ms; per-process memory budget published |
| NF-3 | Throughput per instance (same limits) | Passthrough: ≥ 300 RPS non-streaming, ≥ 500 concurrent streams; routed class: target set after E8 measurement |
| NF-4 | Horizontal scalability | Stateless gateway; shared state in Postgres/Redis |
| NF-5 | Availability | Designed for 99.9 % in the P2 Helm topology |
| NF-6 | Security | OWASP ASVS L2-aligned; zero critical CI findings |
| NF-7 | Isolation | Zero cross-tenant reads in the isolation suite (run through the real connection pooler) |
| NF-8 | Reproducibility | Every published number regenerable from script + pinned data + seed |
| NF-9 | Testability | ≥ 85 % line coverage on routing, policy, metering, resilience |
| NF-10 | Portability | Linux, macOS, Windows (Docker/WSL2) for development |

## 4. Acceptance criteria for MVP (P0 + P1)

1. The OpenAI Python SDK streams completions through NEXUS, unmodified, from the mock, an OpenAI-compatible backend (vLLM/Ollama) and Anthropic.
2. **If the E2 gate passed:** a route with α = 0.95 over admission-evaluated candidates uses the `knn` policy certified by Learn-then-Test; the decision record explains each choice. **If it failed:** routes run `static`/`rule` with the constraint filter, and the published report states the negative result.
3. With one provider fully down during a load test, ≥ 99 % of requests that had an eligible fallback succeed, and privacy/region violations are **0**.
4. Hard budgets: overspend ≤ reconciliation error of estimated vs billed tokens (no structural overspend), including across fallback chains, Redis restarts and gateway crashes.
5. Isolation suite passes for API, cache, logs, decision records and routing indices.
6. Overhead benchmark published with raw data per payload profile.
