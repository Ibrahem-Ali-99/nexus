# NEXUS — Architecture Decision Log

Format: lightweight ADRs. Status ∈ Proposed · Accepted · Superseded. All are **Proposed** until the planning review is approved by the project owner.

## Decisions

### ADR-001 Modular monolith with two process types
- **Context:** 13 capabilities, one developer team, latency-sensitive data plane.
- **Decision:** One Python package; `gateway` and `worker` entrypoints; strict module boundaries enforced by import-linter.
- **Alternatives:** Microservices per capability (ops cost, network hops on hot path, premature); single process doing everything (eval jobs would compete with request latency).
- **Consequences:** Simple deployment and debugging; boundaries keep later extraction possible (ARCHITECTURE §11 triggers).

### ADR-002 Python 3.12+ / FastAPI for the gateway
- **Decision:** Python for gateway, router and evaluation so the routing library is shared online/offline.
- **Alternatives:** Go/Rust data plane + Python router service (better overhead, but adds an RPC hop and two codebases).
- **Consequences:** Must keep hot path lean and measure overhead in M1; rewrite trigger = NF-1 missed after optimisation.

### ADR-003 Own thin provider adapters; LiteLLM not a runtime dependency
- **Decision:** Implement OpenAI-compatible, Anthropic and Gemini adapters directly with httpx.
- **Rationale:** Full control of streaming, errors and policy enforcement; small auditable dependency tree; LiteLLM suffered two PyPI supply-chain compromises in 2026.
- **Alternatives:** LiteLLM SDK as adapter layer (broad coverage); LiteLLM proxy as data plane with NEXUS as a plug-in (fastest to build, but routing/policy invariants would depend on another project's internals).
- **Consequences:** Fewer providers out of the box; LiteLLM used as a benchmark comparator; optional SDK adapter left open (U-08).

### ADR-004 PostgreSQL + pgvector as the single durable store
- **Decision:** Config, usage, decisions, eval data and embeddings in Postgres; logs partitioned monthly; RLS for tenancy.
- **Alternatives:** Dedicated vector DB; ClickHouse for logs from day one.
- **Consequences:** One system to operate and back up; ClickHouse added on measured trigger.

### ADR-005 Redis for hot-path shared state
- **Decision:** Rate limits, budget counters (atomic Lua), health/circuit state, auth/config cache, exact cache.
- **Consequences:** Redis outage handling defined (ARCHITECTURE §7); Redis vs Valkey left open (U-14).

### ADR-006 No Kafka in MVP
- **Decision:** In-process buffered, tenant-grouped batch writes; local append-only spill file when Postgres is slow or down, replayed on recovery. Usage records are **never dropped** (they are the budget ledger and billing record). Job-queue technology remains U-01.
- **Consequences:** A hard crash can lose the unflushed in-memory *usage detail* (latency, token breakdown) for in-flight requests; their durable reservation rows (ADR-017) remain and are settled conservatively at the reserved amount by the lease sweeper, so budgets never under-count. Redis Streams are not used for usage. Revisit on the ARCHITECTURE §11 trigger.
- **Revised:** v2 — the v1 "drop with counter" behaviour was rejected in review (budget and billing integrity).

### ADR-007 OpenTelemetry with pinned GenAI semantic conventions
- **Decision:** Emit OTel traces/metrics; pin semconv version; isolate `gen_ai.*` mapping in one module.
- **Rationale:** Conventions are still Development status and moved repositories in 2026.

### ADR-008 Langfuse optional, via OTLP
- **Decision:** Do not build a general trace UI; support exporting traces to Langfuse.

### ADR-009 kNN embedding router as first learned strategy
- **Decision:** Prior-smoothed kNN (ROUTING_ENGINE_DESIGN §3B) first; logistic and MF are post-MVP (ADR-020).
- **Rationale:** No training loop, interpretable, multi-model, instant updates.
- **Consequences:** Memory grows with labelled data; difficulty may not be captured by embeddings — tested in E2/E3.

### ADR-010 Aggregate quality target with conservative calibration
- **Decision:** Lagrangian rule with μ certified by Learn-then-Test fixed-sequence testing on the linear paired statistic (ROUTING_ENGINE_DESIGN §2.3); if no μ passes, the route uses the reference model. Per-request mode also implemented. Default pending E4 (U-10).
- **Revised:** v2.1 — v1 text ("lower bootstrap bound") superseded.

### ADR-011 Semantic cache off by default
- **Decision:** Exact cache in MVP; semantic cache opt-in, tenant-scoped, with measured false-hit rate (vCache-style error control).

### ADR-012 Content logging off by default
- **Decision:** No prompt/response storage or span attributes unless tenant opts in; encrypted with per-tenant keys when enabled.

### ADR-013 Policy constraints fail closed, never relax, and cover every egress path
- **Decision:** Privacy tier, region, allow-lists, capabilities, context window, circuit/quota state and hard budget are hard constraints for every attempt (route, concrete alias, fallback, escalation, exploration, default model, cache hit). The privacy/region/allow-list subset governs **every outbound call carrying tenant content**: embeddings, judges, verifiers, shadow scoring, admission/tenant eval runs, remote detectors and telemetry exporters. Effective classification = max of all sources; clients can only raise it.
- **Revised:** v2 — extended from routing-only after review found judge, eval, embedding, detector and exporter paths uncovered.

### ADR-014 Dependency and supply-chain policy
- **Decision:** Hash-pinned lockfiles, 7-day cool-down, SHA-pinned CI actions, verified scanners, SBOM, justification per dependency.

### ADR-015 OpenAI Chat Completions as primary API contract
- **Decision:** Maximises drop-in compatibility; Anthropic-compatible ingress later (GW-7). Routes exposed as model names.

### ADR-016 Docker Compose for MVP; Helm/Terraform later and plan-only
- **Decision:** No paid infrastructure; Terraform `validate/plan` only until explicitly approved.

### ADR-017 Postgres is the budget ledger; Redis counters are a rebuildable cache
- **Decision:** Per-attempt reservations with request ID + lease; settlement against durable usage; sweeper for expired leases; Redis counters rebuilt from the ledger after restart/failover (epoch check). Hard budgets fail closed when Redis is unavailable. Output-cap policy per route defines worst-case cost when `max_tokens` is absent (incl. reasoning tokens), and the cap is **injected upstream** as `max_tokens`/`max_completion_tokens` so reserved ≥ actual holds. Each reservation row is written to Postgres **before** the upstream call (synchronous insert), so a gateway crash plus Redis failover cannot lose in-flight reservations.
- **Rationale:** Redis-only counters reset on failover (async replication) and v1's single pre-loop reservation let fallbacks to pricier models run unreserved.
- **Revised (M4):** the Redis counter cache is replaced by an atomic check in the Postgres reservation transaction (ADR-022); per-attempt reservations, leases, the sweeper, the output cap and fail-closed hard budgets stand as written.

### ADR-018 Router policy artefacts are server-built, data-only and signed
- **Decision:** No artefact upload API. Policies are built server-side from datasets into NumPy `.npz`/safetensors + JSON; pickle/joblib are forbidden; artefacts are signed by NEXUS and hash-verified on load; URIs restricted to internal storage. Same rule for third-party model files (ONNX/safetensors, SHA-256 pinned, no runtime download).
- **Rationale:** Uploaded pickled artefacts would give a tenant admin code execution inside a process holding every tenant's keys.

### ADR-019 Compact decision record for every request; full record sampled
- **Decision:** `routing_decision` (compact) for all requests; `routing_decision_full` for sampled/shadow/opted-in requests with 30-day retention; partitioned, linked by `(request_id, ts)` without DB-level FK.
- **Rationale:** At 300 RPS a ~2 KB full record is ≈ 50 GB/day; Postgres partitioned-table FKs must include the partition key.

### ADR-020 Two go/no-go gates before online learned routing; reduced MVP
- **Decision:** E2 on public data (G1), then admission evals + E2 on current models (G2), both before building online learned routing (roadmap M5). MVP excludes Gemini, vision, OIDC, content logging, detector-driven classification, online judging, logistic/MF (moved to P2).
- **Rationale:** v1 placed the decision after building online routing, and online kNN had no labels for current candidate models.

### ADR-021 Versioned data-only routes; every decision record is replayable (M3a; amends ADR-019)
- **Decision:** Routes are tenant-owned, immutable, versioned JSON definitions (`static`, `cheapest`, `rule` only; learned strategies are refused by validation and by a DB CHECK), activated per name; a route name may not shadow a model alias visible to the tenant. Routes and concrete aliases share one pure selection function (`nexus.policy.selection.select_model`) used by the gateway and by offline replay (`nexus.evaluation.replay`). Every `routing_decision` row now also stores the route and version, each considered candidate's status (eligible with rank, or the first violated constraint) and the content-free selection inputs, so any decision can be audited and replayed. The ADR-019 sampled "full" record (health snapshot, shadow decisions) remains for M4/M5.
- **Rationale:** Auditable rejection reasons and online/offline parity need the inputs; storing them per decision avoids a separate snapshot store. Serialised size of the added fields, computed with the test fixtures (not a benchmark): ≈ 0.8 KB for 1 candidate, 1.1 KB for 2, 1.9 KB for 5, 9.8 KB for 32 (the maximum). This is below ADR-019's ≈ 2 KB/request assumption only for routes of up to about five candidates; storage is bounded by partition retention (U-18), and storing the route definition by reference (it is immutable) is the first reduction if needed.
- **Consequences:** Decision rows grow with route size; candidate count is capped at 32. Changing selection code can change the replayed decision of old records — `replay.mismatches` reports it, which is the intended regression signal.

### ADR-022 Budgets are enforced atomically in Postgres; Redis carries rate/concurrency limits only (M4; revises ADR-017)
- **Decision:** A reservation is one Postgres transaction that raises `budget.reserved` only if `spent + reserved + amount ≤ limit_usd` (hard mode) and inserts the `budget_reservation` row with its lease, before the upstream call. Settlement moves exactly one reservation from `reserved` to `settled` at the actual cost (a duplicate matches no row); the lease sweeper settles expired leases from the durable usage record, or at the reserved amount when none exists. Budgets are per tenant and calendar month (UTC), rolled over from the previous month's limit. Redis (Valkey) holds only rate and concurrency limits (fixed one-minute windows and leased concurrency slots, one Lua script per admission); when it is down they fall back to local limits divided by `NEXUS_REPLICA_COUNT`. Circuit-breaker and quota state is per replica, in process. Worst-case cost uses the UTF-8 size of the messages as an input-token bound and the output cap, which is injected upstream as `max_tokens` when the client sets none.
- **Rationale:** ADR-017's Redis counter cache must be rebuilt from Postgres after a restart or failover (epoch check) and can disagree with the ledger in between; since ADR-017 already requires a synchronous Postgres insert per attempt, doing the limit check in that same transaction costs one conditional UPDATE and makes the hard limit exact across replicas, with no rebuild path and no Redis/ledger divergence. A Redis outage therefore never affects budgets; a Postgres outage fails hard budgets closed.
- **Consequences:** Reservations for one tenant serialise on its budget row (a short lock per attempt and per settlement); throughput per tenant is bounded by that row (not yet measured — MEASURE before relying on it above a few hundred requests per second per tenant). Tenants seen without a budget in the last 60 s are served during a Postgres outage without reservation (RL-6 cached configuration); tenants with a budget are refused (503). Per-replica breakers mean each replica learns of a provider outage from its own failures. Redis-shared breaker/health state, pub/sub invalidation and per-key/per-project budgets remain open; The worst-case reservation bounds input by the whole body's UTF-8 bytes plus 16,384 tokens per media part and multiplies output by `n`; cancelled or estimated-usage attempts settle at max(computed cost, reserved amount); the sweeper prices from `request_log` only for a request's final attempt. Budget eligibility is checked in the pipeline, not in `routing`, so online/offline parity is unaffected. Also deferred: per-deployment concurrency/TPM limits, the Anthropic adapter (PV-3), reservation retention/partitioning, and re-measuring gateway overhead with the reservation on the hot path; revisit when per-tenant budget-row contention is measured as a bottleneck or replicas exceed a handful.

- **Addendum (M4 hardening, 2026-12-08):**
  - *Measured cost.* The pre-registered [m4 overhead run](../benchmarks/results/m4-overhead-20261208T142256Z-38d0df95/) (MEASURED) showed NF-1 missed after M4 (small non-streaming, c = 1: overhead p50 11.2 ms vs 1.38 ms in M1). The cause was round trips: `set_config` as a parameterised statement (two round trips with the statement cache off), reservation as two statements, and three lookups for tenants without a budget. Now BEGIN and the tenant context travel in one simple query (the tenant id is rebuilt from its integer before interpolation), the conditional UPDATE and the reservation INSERT are one CTE statement, and a tenant seen without a budget is not looked up again for 10 s (`invalidate()` and `set_budget` apply at once). [After](../benchmarks/results/m4-overhead-20261208T143356Z-7df083c9/) (MEASURED): tenants without a budget or limits p50 1.31 ms / p99 4.55 ms (NF-1 met); governed tenants (budget + limits) pay +5.5 ms p50 at c = 1 (NF-1 **missed** for that class on this host), and +29 ms p50 at c = 16, from contention on the per-tenant budget row. Not optimised further (bounded pass); the next step, if needed, is per-replica pre-allocated budget leases, which trade exactness for throughput and need their own ADR.
  - *Per-deployment capacity (AC-2).* `model_deployment.max_concurrency` and `tokens_per_minute`, shared by all tenants and replicas through Valkey; a deployment at capacity is skipped like one with exhausted quota (the next eligible candidate is tried). Deployment limits always degrade to local limits while Valkey is down.
  - *Strict rate-limit mode.* `tenant.rate_limit_mode = 'strict'` refuses (503) instead of degrading while a configured Valkey is unreachable; default `degrade` keeps RL-6.
  - *Reservation retention.* `nexus.purge_settled_reservations(days)` (owner, via `nexus.store.maintain`, default 90 days, minimum 35) deletes settled rows of periods that ended before the cutoff; open rows are never deleted; period totals stay in `budget`.
  - *Gateway guarantee vs provider assumption.* The gateway guarantees: every attempt reserves a worst case computed from the whole body and the `max_tokens` it injects, a hard budget never admits an attempt whose worst case does not fit, and every billed cost is settled in full (no structural overspend). It **assumes** the provider honours `max_tokens` and bills per the price sheet. A provider that does not can exceed the reservation by its excess on each concurrent request; that excess is settled as spend, counted (`nexus_budget_events_total{event="overrun"}`) and logged without content. The gateway cannot stop a cost already incurred upstream.
  - *Distributed breaker: evaluated, not implemented.* Each replica learns of an outage from its own failures: with R replicas a dead deployment receives about R × (minimum calls) attempts before every breaker opens (MEASURED single-replica: 20 attempts for 200 requests in the M4 outage test), and requests still succeed through fallback. RL-3 asks for a per-deployment breaker, not a shared one; sharing breaker state through Valkey would add a network read to every attempt and a new failure mode (stale or flapping shared state). Revisit if replica counts make the per-replica learning cost measurable against provider quotas.

### ADR-023 Governance: scoped admin credentials, a narrow admin database role, a hash-chained audit trail and pub/sub invalidation (M6)
- **Status:** Accepted (M6, 2026-12-08).
- **Context:** Until M6 the admin API had one static operator token and wrote through the request-serving role `nexus_app`, so a compromised gateway process could rewrite keys, routes, budgets and limits; caches on other replicas learned of revocations only by TTL; there was no audit trail, tenant lifecycle or per-project/per-key budget.
- **Decision:**
  - *Roles and credentials.* Admin roles `operator` (platform), `tenant_admin` and `viewer` (one tenant each); the matrix is code (`nexus.governance.rbac`) and is documented in SECURITY §4. Admin credentials are `nxa-<env>-<prefix>-<secret>` tokens (same 256-bit/HMAC-pepper scheme as client keys), always expiring (≤ 90 days), revocable, scoped to one tenant unless operator. A tenant admin can mint only `tenant_admin`/`viewer` credentials for its own tenant, never with a later expiry than its own. `NEXUS_ADMIN_TOKEN` stays as the break-glass operator credential. `evaluator` (SECURITY §4) is deferred with the evaluation features it would govern.
  - *Database roles.* The admin API connects as `nexus_admin` (`NEXUS_ADMIN_DATABASE_URL`, direct to Postgres; low volume), a non-owner, `NOBYPASSRLS` role holding only control-plane writes. `nexus_app` loses every control-plane write it had (keys, tenant policy, routes, budget limits, rate limits) and keeps only what serving needs (reservations, settlement, usage and decision rows, budget rollover). Forced RLS still applies to both roles; operator-wide reads by `nexus_admin` are limited to tenant metadata, global registry rows and the audit log.
  - *Audit.* `nexus.audit_log` is written only through the `SECURITY DEFINER` function `audit_append`, which serialises appends with a transaction advisory lock and stores `hash = SHA-256(prev_hash ‖ canonical record)`. A trigger rejects UPDATE and DELETE except inside `purge_audit(days ≥ 365)`, which removes a prefix of the chain and records the new anchor. Records are content-free: actor, role, tenant, action, target ids, outcome and allow-listed non-secret fields; never prompts, keys or tokens. Denied admin requests are audited too. External WORM anchoring (SECURITY §8) is deferred: the chain detects edits by anyone without database-owner rights, not by the owner.
  - *Tenant lifecycle.* `tenant.status` active → suspended ↔ active → deleted → purged; `project.status` active → archived. Suspended or deleted tenants and archived projects authenticate no key and no admin credential of that tenant. `purge_deleted_tenants(grace_days)` (owner, via `nexus.store.maintain`) removes a deleted tenant's data after the grace period and leaves a tombstone row and the audit trail.
  - *Invalidation.* Every control-plane change publishes `{kind, id}` on the Valkey channel `nexus:invalidate` after commit; each replica subscribes and drops the matching cached principals, registry, routes and budget-presence entries. While a replica's subscription is not connected (or Valkey is not configured and `NEXUS_REPLICA_COUNT > 1`), it **bypasses** those caches (every request reads Postgres), and it clears them all on (re)connect. A subscriber PINGs every 5 s and treats 15 s without traffic as disconnected (half-open connections). Every cache keeps a generation counter bumped by each invalidation, and a read that started before one is not cached. Residual window, not closed: messages in flight, and a publisher that cannot reach Valkey while subscribers can (the change commits; other replicas converge by their cache TTLs, ≤ 60 s; logged as "cache invalidation not published").
  - *Policy relaxation.* Tenant admins may only tighten: raise the privacy floor, narrow regions, restrict or shrink the model allow-list. Whether a change tightens or relaxes is decided against the tenant row locked in the change's own transaction, so a concurrent change cannot turn a tightening into a relaxation; relaxing needs the operator.
  - *Credential lineage.* Revoking an admin credential revokes every credential it minted, transitively (`created_by`).
  - *Key rotation.* The successor copies scope, floor, allow-list, expiry and limits; the old key's expiry moves to now + `NEXUS_KEY_ROTATION_GRACE_SECONDS` (default 1 h). A key budget is split, not copied: the old key keeps what it used or reserved, the successor gets the remainder, so the pair never exceeds the limit.
  - *Budgets per project and key.* `budget` rows carry `scope` (tenant/project/key) and `scope_id`. A reservation locks every applicable row of the period in a fixed order, takes the amount from all of them or none (one statement), and records which scopes it charged so settlement and the sweeper return exactly those. Opening a period rolls every scope over at once, so a mid-period budget cannot leave another scope un-rolled.
  - *Retention.* Per-tenant `usage_retention_days` (≥ 7, applied by the maintenance job by deleting older `request_log`/`routing_decision` rows of that tenant) shortens, never extends, the platform partition retention.
- **Consequences:** Two database URLs to manage; the admin API fails closed (503) without `NEXUS_ADMIN_DATABASE_URL`. Cache bypass under a Valkey outage moves auth and policy reads to Postgres (cost not measured; expected about one tenant transaction per cached lookup, see the M4 addendum for that unit cost). The audit lock serialises admin writes (admin volume only); `audit_append` sets a 2 s lock timeout, so a stuck holder fails other admin writes fast (503) instead of hanging; a Postgres stall stops all admin writes (fail closed). Only `nexus_admin` may append audit records. `nexus_app` keeps `UPDATE (reserved, spent)` on `budget` (settlement needs it), so a compromised data plane can still rewrite spend totals of tenants it can address; reservation rows remain an audit trail. A project or key budget created mid-period starts at zero spend ("from now on" limit).
- **Addendum (M6 follow-up, 2026-12-08): Postgres control epoch.** The residual window above (a publisher that cannot reach Valkey while subscribers can) is now bounded by one poll interval instead of the cache TTL. Every audited change that publishes invalidation events also increments `nexus.control_epoch` in its own transaction (migration 0007; only `nexus_admin` may update it, a trigger keeps it forward-only, forced RLS). Each replica polls the epoch every `NEXUS_CONTROL_EPOCH_POLL_SECONDS` (default 2 s) and clears every cache when it moved. MEASURED by an integration test with a dead-Valkey publisher and a subscribed remote replica: a revoked key was refused within 1 s at a 0.1 s poll interval (bound tested, not a benchmark). Remaining: if the replica cannot read Postgres, the poll logs once and caches stay governed by pub/sub and TTLs; the epoch is global, so every change clears every cache on every replica (coarse; fine at admin volume); messages in flight are unchanged.
- **Deferred to later milestones (from the M6 roadmap entry):** exact cache (CA-1) and its isolation tests, crypto-shredding (no encrypted tenant store exists yet), backup/restore drill (OP-2), price-sheet workflow (OP-4), OIDC/MFA for admins (AC-5 P2), external audit anchoring.

### ADR-024 Offline evaluation experiments, a statistical regression gate and non-serving shadow policies (M7)
- **Status:** Accepted (M7, 2026-12-08). Adapted to gate G1 FAIL: no learned routing is evaluated or enabled.
- **Context:** M7 asks for a regression gate (EV-4) and shadow mode (RT-5). With learned routing stopped, what remains to evaluate are models, deterministic route policies (static, cheapest, rule) and gateway behaviour. Paid calls, LLM judges and online judging (EV-5) are not authorised.
- **Decision:**
  - *Offline core* (`nexus.evaluation`, I/O-free apart from the endpoint executor): versioned datasets identified by `name@version` and a SHA-256 fingerprint that a configuration may pin (JSONL datasets pin their items file hash in a manifest; precomputed LLMRouterBench samples are drawn deterministically and verified against the committed data manifest; prompts never leave memory); deterministic evaluators in a registry (exact match, contains, regex, numeric, JSON fields, recorded score), no model-graded evaluators; experiment configurations with **model arms** and **route arms** (route arms call the production `decide_route`).
  - *Executors:* precomputed (no calls) and an OpenAI-compatible endpoint executor that refuses non-loopback URLs, redirects and proxies, needs `max_requests` and `max_cost_usd` budgets and prices for every arm, and stops the run, producing **no report**, when the budget is reached or a reply comes from an unpriced model. Loopback can still be a gateway in front of real providers, so the budget is what keeps such a run bounded.
  - *Statistics and verdicts:* one shared set of family-stratified bootstrap draws pairs every comparison with the baseline arm; error rates use Clopper-Pearson. Gates (quality drop, cost increase, error rate, p95 latency) produce **pass / regression / inconclusive** from intervals, never from point estimates. Intervals are Bonferroni-adjusted over the candidate arms. Every run directory holds the configuration, provenance (git SHA, dataset fingerprint, seed, environment), content-free per-item outcomes and JSON/Markdown reports; dirty trees are refused. `compare` re-runs the paired test between two runs on the same dataset; exit code 3 means regression (CI gate).
  - *Shadow policies:* tenant-owned `shadow_policy` (migration 0008; forced RLS; learned strategies refused by a CHECK; sample rate, decision cap, expiry ≤ 30 days; one enabled shadow per route; created, changed and deleted only through the audited admin API). For a deterministic sample of a route's requests, the gateway evaluates the shadow with the same `select_model` and constraint filter, so constraints cannot relax. It never calls a provider and never changes the response; a failure is counted and dropped. The result goes into `routing_decision.shadow` and inherits its RLS, retention and purge. The report gives agreement with an exact interval and a **predicted** cost delta from list prices, never a realised saving or a quality claim.
  - *History:* operator-only `eval_run` table and endpoints to register (clean-tree runs only), list, fetch and compare runs (descriptive deltas; the paired test stays in the CLI, which has the per-item outcomes).
- **Consequences:**
  - The gate is not yet wired into route activation: activation does not check a registered run (roadmap).
  - Offline route arms apply the strategy but not deployment constraints, because precomputed datasets carry no deployment attributes; reports say so.
  - The shadow decision cap is checked against cached state and can be exceeded by up to one route-cache TTL of sampled traffic per replica.
  - Shadow covers routes only, not concrete aliases.
  - Shadow ignores circuit state and budgets, which apply per attempt: its "agreement" is about routing policy, not about what would have been served.
- **Evidence:** [E1](../benchmarks/results/eval-e1-model-comparison-20261208t193821z-12e8f10e/report.md), [E2](../benchmarks/results/eval-e2-route-policies-20261208t193830z-12e8f10e/report.md) and [E3](../benchmarks/results/eval-e3-mock-latency-reliability-20261208t193840z-12e8f10e/report.md); the shadow integration test in `tests/integration/test_stack.py`.

- **Addendum (2026-12-09, backend completion):** the shadow cap is now strict across replicas. Migration 0009 adds `decisions_leased` with `CHECK (decisions_leased <= max_decisions)`; a replica records a shadow decision only from a lease (16 at a time) taken under a row lock, fetched in the background so requests never wait. The cap can under-run (unused leases), never over-run. The endpoint executor reserves each request's worst-case cost before sending it (UTF-8 bytes as tokens, per-message overhead, the `max_tokens` it now sends, dearest configured price), so concurrency no longer overshoots `max_cost_usd`; usage above the reservation stops the run.

### ADR-025 Route activation requires passing evaluation evidence bound to the exact version
- **Status:** Accepted (backend completion, 2026-12-09). Resolves the M7 acceptance item "the gate does not block activation".
- **Context:** M7 produced regression verdicts but nothing stopped an operator activating a route version that was never evaluated, or that regressed.
- **Decision:** With `NEXUS_ROUTE_ACTIVATION_GATE=enforce` (the default), activating a version — including `create` with `activate` — needs `evaluation_run_id`, a registered run whose report (gate schema 1) has: a quality gate; a non-baseline arm whose route fingerprint (SHA-256 of the canonical definition, name- and version-independent) equals the version's; a baseline arm equal to the currently active version's fingerprint (any baseline for a first activation); registration within `NEXUS_ROUTE_GATE_MAX_AGE_DAYS` (30); and an overall verdict of exactly `pass`. Regression, inconclusive, stale, unbound and incompatible evidence is refused with 409 and a stable reason. Approvals are audited with the run id and the dataset, config and route fingerprints. `off` is an explicit operator setting, visible in the configuration fingerprint and recorded as `evaluation_gate: off` on every activation.
- **Alternatives:** Gate on the experiment name (not bound to the version: a changed definition would pass on old evidence); re-run the evaluation at activation time (needs data and executors in the control plane); warn instead of refusing (the M7 gap).
- **Consequences:** Offline route arms still do not apply deployment constraints (ADR-024), so the evidence is about quality/cost on the dataset, not a production result. The check and the activation are separate transactions: a concurrent activation between them can make the baseline check stale (documented; admin writes are rare and audited). Deactivation is never gated.

### ADR-026 Exact response cache: keyed, encrypted, tenant-scoped, constraint-rechecked
- **Status:** Accepted (backend completion, 2026-12-09); implements CA-1 for non-streaming requests.
- **Context:** CA-1 requires a tenant-isolated exact cache whose keys cannot confirm guessed prompts, whose values are encrypted, and whose hits never bypass policy (ADR-013).
- **Decision:** Off unless `NEXUS_CACHE_KEY` (≥ 32 random bytes, base64) is set; lives in Valkey. Eligible: `temperature` exactly 0, no tools, `n` ≤ 1, not streamed, no `x-nexus-cache: bypass`. Key: `nx:c:<tenant>:<generation>:HMAC-SHA256(k_tenant, project, effective classification, requested model/route, body)`; value: AES-256-GCM under `dek_tenant` with the key as associated data; both keys are HKDF-SHA256 from the secret with the tenant id in `info`. Entries record the producing deployment and tier; a hit is served only if that deployment is in the request's current eligible candidate list, so every constraint is re-checked. Hits cost 0 and appear as a `cache_hit` attempt in the decision record. TTL ≤ `NEXUS_CACHE_MAX_TTL_SECONDS` (≤ 1 day, below the 7-day minimum usage retention). Invalidation bumps a per-tenant generation; tenant deletion and an audited purge endpoint delete the namespace. Backend or decryption failures are misses. Adds `cryptography` (PyCA; Apache-2.0/BSD; hash-pinned).
- **Alternatives:** Plain SHA-256 keys (confirmable prompts); one global DEK (no per-tenant separation); caching streamed responses with SSE replay (deferred: larger change to the relay); Postgres storage (higher latency, no native TTL).
- **Consequences:** Streamed requests are not cached yet. Crypto-shredding (per-tenant DEK destruction) remains deferred: entries of a deleted tenant are deleted, and any missed by the scan expire within one day. Rotating `NEXUS_CACHE_KEY` invalidates every entry.

### ADR-027 Anthropic and Gemini adapters translate at the edge over the gateway's own HTTP clients
- **Status:** Accepted (backend completion, 2026-12-09).
- **Decision:** `provider = 'anthropic'` (Messages API, `anthropic-version: 2026-10-21`) and `provider = 'gemini'` (`generateContent` / `streamGenerateContent?alt=sse`) translate OpenAI chat requests, replies, streams (with a final usage chunk), tool calls and stop reasons. They use the gateway's strict public-reach httpx client, response caps and sanitised error mapping instead of vendor SDKs, so the egress permit, private-network rules and no-upstream-text guarantees stay in one place, and no new runtime dependency is needed. Keys go in headers only (`x-api-key`, `x-goog-api-key`). Sampling parameters are dropped for Anthropic (the pinned API version rejects them); forced tool choice becomes `auto`.
- **Consequences:** Translation covers text, images, tools and usage; other provider-specific features are dropped, not forwarded. Tests use recorded shapes; no live provider call was made (not authorised).

### ADR-028 Management console as a server-side BFF over the admin API
- **Status:** Accepted (2026-12-09).
- **Context:** Part C asks for a console that never exposes admin credentials, provider secrets or sensitive data to browser storage or client code, with permissions enforced by the backend.
- **Decision:** Next.js 16 App Router (`console/`), server components and server actions only for admin calls. A pasted admin credential is validated with `whoami` and kept in an AES-256-GCM sealed, HttpOnly, SameSite=Strict cookie (key via HKDF from `CONSOLE_SESSION_SECRET`, at most 8 hours and never past the credential's expiry). The console server calls only an allow-list of admin paths and methods on a loopback admin URL; the admin API remains the authority on every permission (the UI only hides actions). Server actions rely on Next's Origin check; the playground route handler checks Origin against Host, requires a non-viewer session, and uses a server-held API key of one configured tenant. A per-request nonce CSP allows no inline or third-party scripts; styles allow inline attributes. Three narrow, read-only admin endpoints were added for it: tenant models (no endpoints or credential names), configured limits and the route list. Charts are small SVG components (one series, hover titles, numbers also in tables), so no chart library was added. React Aria was evaluated but not used: native elements cover the current controls.
- **Alternatives:** A browser SPA holding the credential (exposes it to scripts and storage); OIDC sign-in (deferred by the authorisation); a separate BFF service (a second deployable for no gain at this size).
- **Consequences:** Signing out deletes the console session but does not revoke the credential (revocation is in Access). Tenant-wide audit verification is operator-only because the chain spans tenants. The console is not production-certified; OIDC, MFA and SSO remain deferred.

### ADR-029 Public demonstration mode: anonymous read-only console, private administration
- **Status:** Accepted (2026-12-09).
- **Context:** F4 asks for an internet-facing demonstration for prospective clients without weakening any control. OIDC and MFA are not implemented (ADR-028), so no credential-based administration may face the internet.
- **Decision:** A console flag `CONSOLE_PUBLIC_DEMO=1` turns the public console into an anonymous, read-only viewer of the synthetic tenant. "Explore the demo" issues a 1-hour sealed session on a server-held viewer credential, accepted only if `whoami` reports a viewer of a synthetic tenant. In this mode the console's single admin client refuses every non-GET call before any request leaves; credential sign-in is refused; only demo viewer sessions are accepted, and their cookies are sealed under a different HKDF label, so cookies from any other console mode cannot be opened. The playground accepts only an allow-list of mock models, a short prompt and a small output cap, behind per-visitor (IPv6 by /64) and global rate limits and a concurrency gate, counted before any admin API or gateway work; the seed pins the tenant's gateway allow-list to the local mock deployments, so the gateway refuses anything else independently (ADR-013). A second console process with its own session secret serves administration on host loopback only, reached through SSH (key-only); the proxy routes only the public console and refuses internal paths itself. The demo data is rebuilt daily.
- **Alternatives:** Publishing the existing console with a shared viewer token (exposes a bearer token); an identity-aware proxy in front of the admin console (new dependency and an external identity provider); a static screenshot site (no live demonstration).
- **Consequences:** Visitors behind one NAT share a rate-limit bucket. The demo's read pages make admin API calls per view without a page-level rate limit; the containers' CPU and memory limits bound the impact. Administration needs an SSH tunnel; the SSH key of the `nexus` user is therefore as sensitive as an operator credential.

## Unresolved decisions

| ID | Question | Options | Needed by | How to resolve |
|---|---|---|---|---|
| U-01 | Job queue implementation (usage writes are decided by ADR-006; this is for worker jobs only) | Postgres `SKIP LOCKED` table (proposed) vs Redis Streams vs library | M3b | Prototype on worker load profile |
| U-02 | Embedding model for routing | Small English vs multilingual sentence models; dims 384–768 | M5 (**M2 provisional choice:** all-MiniLM-L6-v2 ONNX, Apache-2.0, SHA-256 pinned) | E3 quality + E8 latency |
| U-03 | Judge model(s) and human-calibration budget | Open model served locally vs API judge; size of human-labelled subset | M3b (M2 uses existing labels) | Agreement study, ~100–200 items per task family |
| U-04 | Console scope | Next.js console vs Grafana + CLI only | Post-MVP | Revisit after M7 usability |
| U-05 | Langfuse bundled in Compose or documented only | — | M1 | Resource footprint check |
| U-06 | Project licence | Apache-2.0 vs MIT vs AGPL | Before any public release | **Resolved 2026-12-09 (owner, F2): Apache-2.0.** Compatible with every dependency (permissive, plus MPL-2.0 and LGPL used unmodified); explicit patent grant suits a gateway companies run; MIT lacked the grant, AGPL-3.0 would deter adoption. `LICENSE`, `NOTICE`, package metadata and THIRD_PARTY_NOTICES.md updated |
| U-07 | Public routing dataset licences | Which datasets permit use/redistribution of derived artefacts | M2.1 — **resolved 2026-12-07 (two suites):** LLMRouterBench usable (MIT for its own contributions; third-party sets keep their licences; NEXUS commits ids and aggregates only, never prompts/responses — `data/manifests/llmrouterbench.json`). RouterBench rejected (no data licence; pickle-only files). SPROUT rejected (no licence). **Resolved 2026-12-07 (M2b):** AutoBench ARB 2026-10 is CC-BY-4.0 (questions, scores, costs; attribution recorded; answers not used) — `data/manifests/autobench_arb_2026_10.json`. Rejected for G1: xRouteBench and RouterArena (no data licence), RouterEval (no costs, unclear licence), RouteLLM data (two models, no complete matrix). | Read licences; fallback to self-generated data |
| U-08 | Long-tail provider support | Optional LiteLLM-SDK adapter vs more native adapters | After M5 | Demand + supply-chain risk review |
| U-09 | Admin identity provider | Keycloak (self-host), Auth0, cloud IdP | Post-MVP (OIDC is P2) | Deployment target |
| U-10 | Default quality-constraint semantics | Aggregate vs per-request | After E4 | Experiment |
| U-11 | ClickHouse adoption threshold | Exact numbers in ARCHITECTURE §11 | P2 deployment | Load tests |
| U-12 | Data-plane rewrite | Keep Python vs Go/Rust | After M1 benchmark | NF-1 — **input recorded 2026-12-08:** NF-1 and NF-3 met in Python (MEASURED, `benchmarks/results/m1-overhead-20261208T092337Z-b528b6b0/`); no rewrite warranted now. Streaming per-chunk overhead is the open cost; optimise in Python first and re-measure before revisiting. |
| U-13 | Full market review | NotDiamond, Martian, Bifrost, Kong/Envoy AI Gateway, Cloudflare, Helicone | Before external positioning | Research pass |
| U-14 | Redis vs Valkey | Licence and managed-service availability | Before M1 | **Resolved (M4): Valkey** (BSD-3) in the Compose stack, accessed with the MIT `redis` client; Redis remains a drop-in (no code change) |
| U-15 | Terraform vs OpenTofu | Licence | P2 deployment | Owner preference |
| U-16 | OpenAI Responses API support | Ingress compatibility vs Chat Completions only | Before M7 | Client demand survey |
| U-17 | HTTP status for budget exhaustion | 429 (OpenAI-SDK-retryable, quota semantics) vs 402 | M4 | **Resolved (M4): 429** with error type `insufficient_quota`, code `budget_exceeded` and no `retry-after` (as OpenAI reports exhausted quota). The OpenAI SDK retries 429 by default (2 retries); each retry is refused again at no upstream cost |
| U-18 | Retention defaults (usage 13 mo, audit ≥ 1 yr, eval data) and lawful basis | — | M6 | Owner / legal review |
| U-19 | Evaluation inference budget for admission evals and the reference workload | Amount and approval process | M3b | Owner decision after cost estimate |

## Review log

Independent reviews were run on 2026-12-07 against the v1 documents by three read-only specialist agents (architecture, ML/evaluation, security). Findings were checked against the document text before acceptance. Summary of dispositions:

| Area | Finding (abridged) | Disposition | Where addressed |
|---|---|---|---|
| ML | E4 bootstrap on one test set does not test calibration coverage | Accepted | ROUTING §8 E4 (repeated-split design), EVAL §3 |
| ML | μ chosen from a sweep = multiple testing; calib split overused | Accepted | ROUTING §2.3 Learn-then-Test, §5 four-way split |
| ML | C@α ambiguous (could select on test); "CI excludes 0" does not support "≥ 40 %" | Accepted | EVAL §3, VISION §7 |
| ML | Mixing binary and judge scores in one mean | Accepted | ROUTING §5 P(acceptable) labels, per-family floors |
| ML | Baselines loose (best-single, random mix, oracle) | Accepted | ROUTING §7 (convex hull primary) |
| ML | Leakage via overlapping public datasets, global prior, gate overfitting | Accepted | ROUTING §5 |
| ML | Same judge for labels and evaluation | Accepted | ROUTING §5 judge protocol |
| ML | Online μ adaptation cannot observe reference quality | Accepted | ROUTING §2.3 paired reference sampling |
| ML | OPE impossible with deterministic policy; shadow can't measure realised quality | Accepted | ROUTING §3F, RT-10, EVAL §8 |
| ML | Item-level bootstrap too narrow; no multiplicity control | Accepted | EVAL §1 |
| ML | Retry cost formula; median output length; kNN support measure | Accepted | ROUTING §2.5, §4, §3B |
| Arch | Online kNN has no labels for current candidates | Accepted | ROUTING §2.2, EV-8, roadmap M3b |
| Arch | Budget only in Redis; usage drop; missing max_tokens | Accepted | ADR-017, ADR-006, AC-3 |
| Arch | Budget reserved once before fallback loop | Accepted | ARCH §4, RL-2 |
| Arch | Partitioning/FK/volume of decision records | Accepted | ADR-019, ARCH §5 |
| Arch | CPU work on event loop | Accepted | ARCH §4, ROUTING §6, NF-3 split |
| Arch | RLS retrofitted in M5; batch writer/worker/pooler gaps | Accepted | Roadmap M1.4, SECURITY §5 |
| Arch | Streaming usage accounting | Accepted | GW-9 |
| Arch | 429 opens shared breaker | Accepted | RL-3, ARCH §7 |
| Arch | Decision gate after building online routing | Accepted | ADR-020, roadmap |
| Arch | MVP too large | Accepted | REQUIREMENTS §1, ADR-020 |
| Arch | Priority contradictions; 422 vs 503; defaults bypass constraints; cache key scope; config propagation; index memory; strict-400; guarantee under constraints; missing ops requirements; minor inconsistencies | Accepted | REQUIREMENTS v2, ARCH §5–§7, ROUTING §2.2–§2.3, §6, OP-1…4 |
| Sec | Egress paths outside privacy invariant (judge, eval, embeddings, detectors, exporters) | Accepted | ADR-013, SECURITY §3.1, TN-7 |
| Sec | Client could lower classification | Accepted | SECURITY §3.3, TN-2 |
| Sec | Uploaded artefacts → code execution | Accepted | ADR-018, T15 |
| Sec | RLS bootstrap/pooling/worker | Accepted | SECURITY §5 |
| Sec | Plaintext cache vs content-off default | Accepted | CA-1, SECURITY §7 |
| Sec | Telemetry/Langfuse export of restricted content | Accepted | SECURITY §3.1, OB-5 |
| Sec | Crypto-shredding overstated; backups; subject erasure | Accepted | SECURITY §7, TN-8, OP-2 |
| Sec | Budget fail-open/crash/failover issues | Accepted | ADR-017 |
| Sec | Residency not enforced | Accepted | TN-6, ROUTING §2.2 |
| Sec | SSRF gaps; tenant tier self-attestation; admin bootstrap; audit integrity; BYOK AAD/rotation; model downloads/images; pepper rotation; config disclosure; eval uploads | Accepted | SECURITY §3.2, §4, §6–§9 |
| Arch | Responses API importance | Deferred | U-16 |

No finding was rejected; several were narrowed (e.g. per-subject erasure and OIDC moved to P2 rather than MVP).

**v2.1 verification review (2026-12-07, before M0).** A focused architecture-agent pass verified the log above. Residual gaps fixed in v2.1: G1 criterion made evaluable (suite = independent public dataset; reference workload moved to G2); hull operating point certified by the same Learn-then-Test procedure; ADR-010 updated, "no μ passes" rule, mixing restricted to passed points; calib usage for baselines stated; M2 declared file-based (eval tables move to M3b); M2 dependencies and task runner added to TECH_STACK; SSRF allowance path for operator deployments; roadmap edges M2→M3a and M4→M5; exploration starts in M5; reservation durability and output-cap injection added to ADR-017; ADR-006/ARCH/TECH_STACK spill-file consistency; ADR-009 stale text; `api_key.pepper_id`, tenant `allowed_regions`/classification floor; keyed-HMAC cache key; E4 re-split pool. Open but non-blocking for M0/M2: per-family multipliers need a serve-time family signal (ML4, revisit in M5); 64k-token tokenizer counting should run off the event loop (A5, M1).

### M2 implementation reviews (2026-12-07)

Two independent read-only reviews (statistical methodology; code correctness) ran on the M2 lab **before** any real-data experiment. No critical findings. One high finding: the E4 held-out-half criterion would fail even for a correct procedure. Several medium findings were raised:
- imputation medians drew on test/sealed rows;
- the μ grid was coarser than the hull's;
- kNN tie handling depended on the platform;
- loader drops were silent;
- the provenance checks had gaps;
- the end-to-end tests had gaps.

All were fixed and recorded as dated pre-run Deviations in `benchmarks/protocols/m2_llmrouterbench.md`.

Not adopted:
- a resampling-over-pools interval for E4 (the interval is labelled conditional instead);
- a coverage simulation of the E2 percentile bootstrap (disclosed as a limitation).

**M2b review log (2026-12-07).** Pre-registration `benchmarks/protocols/m2b_g1_completion.md` (commit 67ae964) before any suite-2 outcome. One disclosed process deviation: a dirty-tree smoke run showed the suite-2 outcome before the independent reviews (Deviation 1). A statistical and an implementation review (read-only, of f74c687) found nothing blocking; fixes (HLE shift decided on dev only, leave-cluster-out comparisons, cluster-bootstrap CI, full-results reproduction check, reporting) are Deviation 5. Outcome: **G1 FAIL** (suite 2 not supported). Consequence per the roadmap gate: stop the learned-routing track (M5) and continue M1/M3a/M4/M6/M7, unless the owner authorises a revised, newly pre-registered method.
