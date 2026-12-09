# NEXUS — Security Architecture

**Status:** Draft v2 (revised after independent security review) · Scope: gateway data plane, admin control plane, worker, evaluation pipeline, telemetry, supply chain.

## 1. Security objectives

1. **Confidentiality across tenants** — no tenant can read another tenant's prompts, responses, keys, usage, decisions, cache entries or routing data, directly or via side channels we can reasonably close.
2. **Egress integrity** — content classified at a privacy tier or bound to a region is never sent to a destination below that tier or outside those regions. This applies to **every** outbound path, not only routing (§3.1).
3. **Credential protection** — client API keys and provider keys cannot be recovered from storage, logs, traces or error messages.
4. **Cost integrity** — a valid key cannot exceed hard budgets beyond token-estimation error (denial-of-wallet).
5. **Supply-chain integrity** — dependencies, images, model files and build artefacts are pinned, verified and scanned.

## 2. Trust boundaries

```mermaid
flowchart LR
  subgraph Untrusted
    CL[API clients]
    PRV[LLM providers & responses]
    DS[Uploaded eval datasets]
    TA[Tenant admins]
  end
  subgraph Edge
    ING[Public ingress / TLS]
    AING[Admin ingress - private by default]
  end
  subgraph Trusted["NEXUS trust zone"]
    GW[Gateway]
    WK[Worker]
    ADM[Admin API - separate port]
    EG[Egress client / proxy]
  end
  subgraph Data
    PG[(Postgres)]
    RD[(Redis)]
    KMS[KMS / secret store]
    OBS[Telemetry sinks]
  end
  CL --> ING --> GW
  TA --> AING --> ADM
  DS --> ADM
  GW & WK --> EG --> PRV
  GW & WK & ADM --> PG & RD
  GW & WK --> KMS
  GW & WK --> OBS
```

**Model outputs are untrusted input.** NEXUS never executes or interprets them; the console renders them escaped. **Tenant admins are a distinct, partially trusted actor** — a malicious or compromised tenant admin must not be able to affect other tenants or the platform.

## 3. Core invariants

### 3.1 Egress invariant (ADR-013)
Every outbound call carrying tenant content goes through one policy check — the same hard constraints as routing (allow-list, privacy tier ≥ effective classification, region ∈ allowed regions):

| Path | Classification source |
|---|---|
| Inference (route, concrete alias, fallback, escalation, exploration, default model) | Request |
| `/v1/embeddings` | Request |
| Cache hit (re-check producing model's tier/region) | Request |
| Judge / verifier / shadow scoring | Request or sampled record |
| Admission and tenant eval runs | `eval_item.classification` (required field) |
| Guardrail detectors (if remote) | Request |
| Telemetry/trace exporters (Langfuse etc.) | Request; content never exported for `restricted` unless exporter is operator-marked `restricted` |

Property tests assert "no egress below classification or outside region" at **every adapter call site**, not only in the router.

### 3.2 Hardened egress client (SSRF defence)
Single HTTP client used for all outbound calls:
- `follow_redirects=False`; `trust_env=False` (ignore proxy env vars).
- Resolve → validate → connect to the **pinned IP** on every new connection (including pool reconnects), preserving SNI/Host; prevents DNS rebinding.
- Reject loopback, private, link-local, CGNAT, unspecified (`0.0.0.0`, `::`), IPv4-mapped IPv6 and non-canonical IP encodings, cloud metadata (`169.254.169.254`, `fd00:ec2::254`) and cluster CIDRs. Private/loopback allowances are **operator-only**: operator-registered global deployments (e.g. in-cluster vLLM, local Ollama in development) may allow-list specific private endpoints; per-tenant allowances apply only to tenant BYO deployments.
- Upstream error bodies are not echoed to clients (prevents readable SSRF and key leakage).
- BYO endpoints egress through a separate egress proxy with its own network policy (production topology).

### 3.3 Classification precedence
Effective classification = `max(tenant floor, key floor, client-requested, detector result if enabled)`. Client values can only raise it. All inputs and the result are stored in the decision record.

## 4. Authentication and authorisation

- **Client keys:** `nx-<env>-<prefix>-<secret>`; 256-bit CSPRNG secret; stored as HMAC-SHA-256(pepper_v, secret) with `pepper_id` stored per key (rotation without mass invalidation); constant-time compare. A slow KDF is unnecessary for 256-bit random secrets. Revocation propagated via Redis pub/sub (near-immediate), with the 60 s cache TTL only as a backstop.
- **Admin:** separate port, not exposed through public ingress by default. Dev bootstrap token only with explicit `NEXUS_DEV_BOOTSTRAP=1`, single-use, expiring, and the process refuses to start with it on a non-loopback bind. Production (P2): OIDC with `iss`/`aud`/`exp` validation, MFA required via `amr`/`acr`, short-lived tokens; CSRF protection for the console.
- **Authorisation matrix** (maintained in this doc when the admin API is implemented): roles `operator` (platform), `tenant_admin`, `viewer`, `evaluator`. Global model deployments, prices and privacy tiers are **operator-only**. Tenant-owned deployments default to tier `public` until operator attestation. Policy artefact upload is not offered; tenants request server-side builds from their datasets.

## 5. Database isolation (RLS)

- App connects as a non-owner role; `FORCE ROW LEVEL SECURITY` on all tenant tables; policies on partitioned **parents** with no direct partition grants.
- Tenant context via `set_config('nexus.tenant_id', $1, true)` (transaction-local) inside explicit transactions; connection checkout resets state; policies use `current_setting('nexus.tenant_id', true)` and evaluate to no rows when unset.
- Separate `USING` and `WITH CHECK` clauses; global rows (`tenant_id IS NULL`) are readable but writable only by the operator role.
- **Auth bootstrap:** key lookup before the tenant is known uses a narrow `SECURITY DEFINER` function `auth_lookup(hash)` returning only principal fields.
- **Batch writers and the worker** group writes by tenant and set tenant context per transaction; only a separate maintenance role (retention, partition management) has `BYPASSRLS`, and it is not used by request-serving code.
- **Limit acknowledged:** RLS protects against a *missing filter*, not against SQL injection or a compromised app process, which can set any tenant id. Parameterised queries only; no dynamic SQL from input.

## 6. Threat model (STRIDE summary)

| # | Threat | Mitigation |
|---|---|---|
| T1 | Stolen client key | Hashed storage, scopes, expiry, rate/concurrency/budget limits, pub/sub revocation |
| T2 | Admin takeover | Separate port, explicit dev bootstrap, OIDC+MFA in production |
| T3 | Router policy poisoning via tenant data | Tenant data only affects that tenant's policy; regression gate; audit on activation |
| T4 | Repudiation / audit tampering | §8 audit design |
| T5 | Cross-tenant disclosure | RLS (§5), tenant+project-scoped encrypted cache, tenant-scoped indices, isolation suite through the real pooler |
| T6 | Content in telemetry | Content off by default; collector-side redaction processor as defence in depth; tests assert no content in spans/logs |
| T7 | Provider-key leakage | Error sanitisation; keys decrypted into memory with TTL; never logged |
| T8 | Privacy-tier / residency violation on any egress path | §3.1 invariant, region constraint, property and fault-injection tests |
| T9 | Denial-of-wallet | Rate + concurrency limits before expensive stages, size limits, per-attempt worst-case reservation, hard budgets fail closed |
| T10 | SSRF / DNS rebinding | §3.2 |
| T11 | Prompt injection | Not preventable at a gateway; optional classifier; documented as risk-reduction only |
| T12 | Cache poisoning / cross-scope cache read | Cache scoped by tenant+project+classification; constraint re-check on hit; entries only from successful, unflagged responses |
| T13 | RLS bypass | §5 |
| T14 | Supply chain | §9 |
| T15 | **Malicious artefact → code execution** | No uploaded binaries; server-built data-only artefacts (npz/safetensors + JSON schema; no pickle/joblib/torch pickles); NEXUS-signed and hash-verified on load; artefact URIs restricted to internal storage (ADR-018) |
| T16 | **Malicious tenant admin** | Operator-only tier attestation and global config; authorisation matrix; per-tenant private-range egress allowances |
| T17 | Configuration disclosure via responses | Coarse reason codes to callers; detailed reasons only in admin-visible decision records; header exposure configurable per key |
| T18 | **Redis compromise** | Cache values encrypted with tenant cache DEK; budgets rebuildable from Postgres ledger; auth cache holds no secrets |
| T19 | **Backup/restore bypassing deletion** | Crypto-shredding ledger re-applied after restore; backup expiry ≤ erasure SLA |
| T20 | **Untrusted eval uploads** | Size/row/schema limits; linear-time regex engine (RE2) for rubrics; spreadsheet-formula escaping on export; code-based scorers only in a sandbox with no network and no secrets |
| T21 | Insider / DB operator tampering | Audit hash chain anchored externally (§8) |

## 7. Data protection, retention and deletion

**Encryption:** AEAD with associated data = `(tenant_id, table, column, row_id)` to prevent ciphertext swapping. **Separate DEKs per purpose** (content, cache, eval data, BYOK provider keys) per tenant, wrapped by a KMS key with per-tenant encryption context; `key_version` column and rotation runbook (OP-3). Dev uses a local key file outside the repository.

**Data inventory (retention defaults are proposals for owner review):**

| Store | Content? | Protection | Retention / deletion |
|---|---|---|---|
| `request_log`, compact decision records | No content | RLS | 13 months (configurable); partition drop |
| Full decision records | No content | RLS | 30 days |
| `request_content` (P2 opt-in) | Yes | Content DEK | Tenant-configured (default 30 days) |
| Exact cache (Redis) | Yes | Cache DEK | TTL ≤ tenant retention; namespace purge |
| Eval items, references | Yes | Eval DEK | Until deleted; purge on tenant deletion |
| Item embeddings, tenant indices, policy artefacts | Derived (embeddings can be partially inverted) | Eval DEK / tenant storage | Deleted and policy rebuilt on dataset deletion |
| Usage spill files, Redis streams | No content | Local disk / Redis | Until flushed |
| Logs, traces | No content (unless P2 opt-in) | — | Platform log retention |
| Langfuse / external exporters | Possibly | Separate system | Documented as a separate copy; tenant must configure retention there |
| Audit log | Metadata | Insert-only | ≥ 1 year (owner decision) |
| Backups / PITR WAL | All of the above | Encrypted backups | Expiry ≤ erasure SLA; shredding ledger re-applied on restore |

**Deletion:** tenant deletion = soft delete → hard-delete job after grace period + DEK destruction (crypto-shredding of encrypted stores) recorded in a shredding ledger. **Per-subject erasure (P2):** delete by request IDs or tenant-supplied subject tag across all stores above. Erasure is covered by an automated test.

## 8. Audit logging

Insert-only role (UPDATE/DELETE revoked; trigger rejects them); each row carries a hash chain over the previous row, periodically anchored to external append-only (WORM) storage. Events: all control-plane writes (before/after), key create/revoke/use-failure, auth failures, `policy_blocked`, privacy/region exclusions, BYOK decryption, policy activation, data export and deletion. NEXUS's own audit trail cannot be disabled via API.

## 9. Supply-chain and build security

- Hash-pinned lockfiles (Python and npm); per-dependency justification and licence check; **7-day cool-down** for non-security updates; packages taken under the security-fix exception require provenance/attestation verification.
- CI actions pinned by commit SHA; least-privilege tokens; no long-lived cloud credentials.
- Security scanners pinned and verified (the March 2026 LiteLLM compromise started from a compromised CI scanner).
- **All container images pinned by digest** (Postgres, Redis, Ollama, vLLM, observability).
- **Model files** (embedding model, Presidio/spaCy models, classifiers, judges) baked or vendored with SHA-256 pins; no runtime downloads (`HF_HUB_OFFLINE=1`); only safetensors/ONNX, never pickle checkpoints.
- SBOM per image; image signing when a registry is introduced; secret scanning pre-commit and in CI.

## 10. Guardrails

Guardrails are probabilistic controls, not security boundaries. Detectors run locally (or are treated as egress, §3.1). The PII detector can only **raise** classification and fails closed for classification; advisory checks fail open with metrics. Effectiveness (precision/recall, TPR at fixed FPR) is measured and published (EVALUATION_STRATEGY §6).

## 11. Security testing

Isolation suite (through the real pooler) and egress/privacy property tests on every PR; SAST, dependency audit, secret scan, image scan in CI; DAST (ZAP baseline) nightly (P2); fault-injection for fail-closed paths; budget race tests across fallbacks, Redis restart and gateway crash; erasure test; manual threat-model review whenever a trust boundary changes.

## 12. Known limitations

- Prompt injection cannot be prevented by a gateway.
- Within-tenant side channels (cache timing, routing headers) remain; cross-tenant timing leakage via shared provider quotas is acknowledged, not mitigated in MVP.
- `zdr` tier relies on contractual provider claims that NEXUS cannot verify technically.
- A compromised gateway process can unwrap DEKs it is authorised for; per-tenant KMS encryption context limits blast radius only where the KMS supports it.

### Public demonstration (F4, 2026-12-09)

Accepted for the public demo (ADR-029, docs/PUBLIC_DEMO.md); each came out of the F4 reviews.

- **Page-level rate limit.** The playground is rate-limited before any upstream work, but read
  pages are not: a visitor with a demo session can drive admin API reads. Container CPU and
  memory limits bound the effect; a proxy-level limiter needs a custom Caddy build.
- **Shared limit buckets.** Visitors behind one NAT (or one IPv6 /64) share a bucket, and a
  distributed client can exhaust the global caps. Both fail closed (refusals, never spending).
- **Pod-internal listeners.** The gateway data plane and the private admin console listen on the
  pod's network interface, which other containers on the Compose network can reach (not the
  internet). A compromised proxy or monitoring container could reach the admin console's
  sign-in, which still requires an operator credential.
- **SSH key and docker group.** The `nexus` user can tunnel to every loopback port and is in the
  docker group (root-equivalent). Its SSH key must be held like an operator credential.

### M1 gateway slice (2026-12-08)

Accepted for M1 and tracked for later milestones; each came out of the M1 independent reviews.

- **Revocation latency.** A revoked key is evicted from the revoking replica's auth cache at
  once, but other replicas keep it until the auth-cache TTL (default 10 s, max 60 s) expires;
  cross-replica invalidation (pub/sub) is deferred. A narrow race can also re-cache a key that
  was being authenticated while it was revoked (same TTL bound).
- **Superuser schema owner in Compose.** The local stack migrates as the Postgres superuser, so
  `auth_lookup` (SECURITY DEFINER) runs as a superuser. `migrate` warns; production must use a
  dedicated non-superuser owner with `BYPASSRLS`.
- **Partition maintenance.** *Resolved in M1 hardening:* `nexus.maintain_partitions` and
  `python -m nexus.store.maintain` create partitions ahead and drop expired ones; it still has to
  be **scheduled** by the operator (cron/systemd/Kubernetes CronJob). There is no default
  partition; rows for a missing month stay spilled on disk until the partition exists.
- **Rate, concurrency and budget limits.** *Resolved in M4* for tenants and keys; per-deployment
  limits are not implemented, so tenants together can still saturate one upstream.
- **SSRF residuals.** *Narrowed in M1 hardening:* IPv4 embedded in IPv6 (mapped, compatible,
  NAT64 `64:ff9b::/96`, 6to4, Teredo) is unwrapped and checked, and public egress accepts only
  global unicast IPv6 (`2000::/3`). Remaining: `allow_private_network` is per deployment, not
  per CIDR (operator-only; tenant rows are refused by a CHECK constraint); the local-use NAT64
  prefix `64:ff9b:1::/48` is always refused rather than unwrapped.
- **Upstream responses.** *Size-capped in M1 hardening* (non-streaming body, one SSE line and a
  whole stream; defaults 8 MiB / 1 MiB / 64 MiB, configurable). Responses are still passed
  through with provider fields (e.g. the upstream `model` name), and passthrough
  `service_tier`/`prompt_cache_key` can change provider billing or caching without NEXUS
  metering it.
- **Admin surface.** The dev bootstrap token is single-use but does not expire; `/metrics` and the
  admin OpenAPI document need no credential (admin port binds to loopback by default).
- **Unauthenticated readiness** runs a database ping per request; failed key lookups are not
  negatively cached.
- **Streaming requests have no trace span** yet (non-streaming requests do). *Resolved in M1
  hardening:* every stream has a content-free span (model, deployment, status, token counts,
  TTFT) ended when the stream finishes, and the ledger `trace_id` comes from it.

### M3a constraint routing (2026-12-08)

- **What M3a enforces.** Routes and concrete aliases go through one pure selection function
  (`nexus.policy.selection.select_model`): tenant allow-list, key allow-list, privacy tier,
  tenant regions, route regions, capabilities, context window and price are checked for every
  candidate; the strategy only orders eligible candidates; a choice outside the eligible set is
  refused (`IneligibleChoiceError` → 503, an internal fault) and tested adversarially. An active
  route whose stored definition no longer parses also fails closed (503), and a concrete alias
  always wins over a same-named route. The egress permit re-checks
  tier and the tenant regions narrowed by the route's regions, failing closed on an empty
  intersection. Learned strategies cannot be stored (validation and a DB CHECK).
- **Single call site today.** M3a has one egress path carrying tenant content (inference).
  There are no fallbacks, embeddings, judges or detectors online yet; each must reuse
  `select_model`/`EgressPermit` when it arrives (M4/M5), and the property suite must be extended
  to it.
- **Route and allow-list changes propagate by TTL.** The writing replica invalidates its route
  and principal caches at once; other replicas see a new route version or a narrowed tenant
  allow-list after the registry-cache TTL (default 30 s, max 60 s) or the auth-cache TTL
  (default 10 s) respectively, until pub/sub invalidation arrives. Narrowing is therefore not
  instantaneous across replicas.
- **Decision records include selection inputs.** They hold names, tiers, regions, limits,
  capabilities, prices and token estimates — no content and no endpoints — and are readable
  only through the tenant's RLS context (admin API). Route names and rule names are
  tenant-chosen strings shown in the `x-nexus-policy-version` header to the tenant's own
  callers; do not put sensitive information in them.
- **No per-route authorisation.** Any key of a tenant may use any active route of that tenant;
  key and tenant allow-lists still apply to the route's candidates. (Admin roles and the
  separate admin database role arrived in M6; see below.)
- **Empty tenant allow-list means unrestricted**, so the admin API only accepts it as an
  explicit `{"unrestricted": true}`; `{"allowed_models": []}` is rejected (422). Changes are
  logged (tenant and count, never names of other tenants).
- **Parity scope.** Online/offline parity covers selection (choice, reason, policy version,
  exclusions, ranking); it does not replay egress, provider behaviour or metering.
- **Route definitions are stored canonically and inline** in each decision record; storage by
  reference to the immutable route version is deferred (ADR-021).

### M4 reliability and budgets (2026-12-08)

- **Constraints across retries and fallbacks.** The fallback chain is the routing decision's
  ranked list of candidates that already passed the hard-constraint filter (tenant and key
  allow-lists, privacy tier, tenant and route regions, capabilities, context window); nothing
  outside it is ever attempted, and each attempt re-checks its egress permit. A concrete alias
  has no fallback. A request the upstream rejects as invalid (4xx other than 401/403/404/429) is
  neither retried nor sent elsewhere. Tested with deterministic fakes (privacy-tier and
  route-region fallbacks never reached, attempt caps) and end to end with a dead provider.
- **No retry after the first byte (RL-5).** Retries and fallbacks happen only until a
  provider's response head (streams) or full response (non-streaming); once a stream is
  relayed, a failure ends it with a structured SSE error event and estimated usage.
- **Hard budgets fail closed.** Reservations are atomic in Postgres across replicas (ADR-022);
  when the ledger is unreachable, a tenant with a budget is refused with 503, and only tenants
  seen without any budget in the last 60 s are served. Reservation rows are never deleted by the
  application role (audit trail), and settlement is idempotent.
- **Sweeper scope.** The sweeper finds tenants with expired leases through a `SECURITY DEFINER`
  function that returns tenant ids only, then settles each tenant's rows inside that tenant's
  RLS context.
- **Rate limits are capacity controls, not money controls.** Valkey keys are namespaced by
  tenant id (keys by tenant and key id); all scopes of a request are checked and taken
  atomically in one script whose inputs are passed as data. While Valkey is down, limits run
  per replica at the configured value divided by `NEXUS_REPLICA_COUNT`; a Valkey restart
  without persistence resets the current minute's counters and concurrency slots (bounded
  over-admission, never a budget overspend). The Compose Valkey binds to loopback without
  authentication; production must enable ACLs/TLS (limitation).
- **Retry storms.** A global retry budget caps retries at about 20 % of the request rate plus a
  small floor; backoff uses full jitter; a provider 429 marks that deployment `quota_exhausted`
  for its `retry-after` (capped at 60 s) without opening the error breaker.
- **Error responses** for limits and budgets are fixed strings (`rate_limit_exceeded` with
  `retry-after`; `budget_exceeded`, type `insufficient_quota`); scopes, limits and amounts are
  visible only to the admin API. Metrics carry deployment aliases, outcomes and scope names,
  never tenant ids.
- **Limitations.** Breaker and quota state is per replica; the Anthropic adapter (PV-3) and
  Redis pub/sub cache invalidation are not part of this change; budgets are per tenant only (no
  per-key or per-project budgets); a provider that ignores `max_tokens` can make the actual
  cost exceed the reservation (the excess is recorded as spend, so the next reservation sees
  it — overspend is bounded by one request's excess per concurrent request). While Valkey is
  down, each replica allows limit ÷ replicas rounded down but at least 1, so a limit smaller than the
  replica count over-admits (up to one per replica).
  The 60 s "unbudgeted" cache may serve a tenant whose budget was created within the last minute
  during a Postgres outage. The application role may UPDATE any column of its own tenant's
  `budget` row (RLS-scoped; the admin API is the intended writer). `rate_limit.api_key_id` has no
  composite foreign key to `(tenant_id, id)` of `api_key`; the admin API checks the key belongs
  to the tenant.

### M6 governance (2026-12-08)

**Authorisation matrix** (`nexus.governance.rbac`, the single decision point; anything not granted is denied; refusals answer 403 and are audited, missing or invalid credentials 401):

| Permission | operator | tenant_admin (own tenant) | viewer (own tenant) |
|---|---|---|---|
| Create/list tenants, configuration view, global audit and chain verification, deployment capacity | yes | — | — |
| Tenant lifecycle (suspend, resume, delete) | yes | — | — |
| Tenant envelope: tenant budget, tenant limits, usage retention, rate-limit outage mode | yes | — | — |
| Relax privacy floor, widen regions, widen or lift the model allow-list | yes | — | — |
| Tighten floor, narrow regions, restrict or shrink the model allow-list | yes | yes | — |
| Projects, keys (create, revoke, rotate, key limits), project and key budgets, routes | yes | yes | — |
| Admin credentials (mint, list, revoke) | yes | own tenant; `tenant_admin`/`viewer` only; never outliving its own | — |
| Read tenant, projects, keys (no hashes), budgets, routes, decisions, usage, tenant audit | yes | yes | yes |

- **Credentials.** `nxa-<env>-<prefix>-<secret>`, 256-bit, HMAC-peppered, ≤ 90 days, revocable; revocation cascades to credentials minted by the revoked one. `NEXUS_ADMIN_TOKEN` remains the break-glass operator. Failed well-formed credential presentations are audited (at most 30 per minute per process; the rest logged).
- **Database roles.** The admin API uses `nexus_admin` (non-owner, `NOBYPASSRLS`, column-level grants, forced RLS by tenant context); `nexus_app` has no control-plane writes and cannot append audit records. Tested: the app role cannot insert keys, revoke keys, write routes, budgets, limits or tenant policy; the admin role cannot read key hashes, delete keys, switch off RLS or write another tenant's rows.
- **Guards in the database.** A revoked key cannot be un-revoked and a key's expiry can only move earlier (trigger, binding the owner too); tenant status moves only active ↔ suspended → deleted → purged; an archived project stays archived. Suspended, deleted and purged tenants and archived projects authenticate nothing.
- **Audit.** Hash chain over every admin change, refusal and failure (content-free details, size-bounded); immutable by trigger; purge only of a prefix older than 365 days, re-anchoring the chain. Verification (`GET /admin/v1/audit/verify`) detects edits, insertions, deletions and reordering by anyone without schema-owner rights; truncating the newest records by the owner is not detected until external anchoring (deferred).
- **Invalidation.** See ADR-023: cache bypass while not subscribed, reset on reconnect, heartbeat, generation counters, and (M6 follow-up) the Postgres control epoch: a failed publish while subscribers are connected now leaves other replicas on cached state for at most one epoch poll (default 2 s) instead of the TTL (≤ 60 s), as long as they can read Postgres.
- **Configuration view.** Secret settings appear only as `"configured"` or null; the fingerprint covers non-secret settings only. A non-secret URL setting containing credentials (e.g. userinfo in `NEXUS_OTLP_ENDPOINT`) would be shown; do not put credentials there.
- **Limitations.** Admin sign-in is token-based (OIDC/MFA deferred); the audit chain is not anchored externally; `evaluator` role deferred; per-process throttling of failed-auth auditing; budget totals remain writable by `nexus_app` (needed for settlement); exact cache and crypto-shredding are not part of this change.

### Operational limitations (M6 follow-up, 2026-12-08)

- **Backups.** Only a local logical drill exists (`scripts/backup_restore_drill.py`: `pg_dump -Fc`, restore into a scratch database on the same cluster, structural and audit-chain verification). No PITR/WAL archiving, no off-host, encrypted or immutable copy, no tested RPO/RTO, no restore of Valkey (rebuildable by design) or of spill files. A restored database replays nothing that was only in a replica's spill directory.
- **Crypto-shredding** is not implemented: deleting a tenant removes rows (purge) but old backups keep them until they age out. Backup retention must therefore be counted in any deletion promise.
- **Invalidation backstop** depends on replicas reading Postgres; with Postgres unreadable, requests that need it fail anyway, but cached principals can keep serving until the TTL.
- **Single host.** All MEASURED operational numbers (drill, overhead, fault injection) come from one Windows development host with mock providers; none is a production capacity or availability figure.
- **Deferred by the owner:** OIDC/MFA for admins, crypto-shredding, external audit anchoring (no blocking requirement identified in this pass).

### M7 evaluation and shadow mode (2026-12-08)

- **Shadow policies.** Tenant-owned, forced RLS; written only by `nexus_admin` through the audited admin API (`route.write`); `nexus_app` may read them and only advance `decisions_recorded`. The DB CHECK refuses learned strategies; expiry ≤ 30 days. Shadow decisions run through the same constraint filter (ADR-013 property test), never egress, and are stored in the tenant's decision record (same RLS, retention, purge). The report has a 10 s statement timeout and an index.
- **Evaluation runs.** `eval_run` is readable and writable only by `nexus_admin` in the operator context; `nexus_app` has no access (tested). Reports are content-free summaries; dirty-tree runs are refused.
- **Endpoint executor.** Loopback IP literals or `localhost` only, no redirects or environment proxies, mandatory request and cost budgets and prices for every arm; an unpriced reply stops the run. Since 2026-12-09 each request reserves its worst-case cost before it is sent, so concurrency cannot overshoot `max_cost_usd` (an endpoint reporting usage above the reservation stops the run); `localhost` resolution trusts the host's resolver.
- **Regex evaluator.** Python `re` has no timeout: inputs are capped at 16 KiB and patterns at 512 characters; patterns come only from operator-authored configs and datasets.

### Backend completion (2026-12-09)

- **Route activation gate (ADR-025).** Enforced by default in the admin API (server side); evidence must be a registered, clean-tree run bound to the exact version and the active baseline, passing, and ≤ 30 days old. Approvals and the gate state are audited. Runs are platform-wide, content-free and only referenced by id from tenant-scoped activation.
- **Shadow cap.** Strict across replicas (migration 0009 leases, row lock plus CHECK); `nexus_app` gains `UPDATE (decisions_leased)` only.
- **Exact cache (ADR-026).** Keyed HMAC per tenant, AES-256-GCM per tenant with the key as associated data, generation-based invalidation, purge on tenant deletion, TTL ≤ 1 day, constraints re-checked on every hit, failures are misses; content never logged. Residual: streamed requests are not cached; no crypto-shredding; Valkey memory is shared by tenants (no per-tenant quota).
- **Provider adapters (ADR-027).** Hosted providers use the strict public-reach client only; keys in headers; upstream error bodies and mid-stream error text are never relayed.
- **Endpoint executor (review fixes).** Negative or non-integer usage counts are treated as malformed (worst case kept as spent), and a reply served by a model the arm may not use stops the run (`served_model_mismatch`), so a misbehaving endpoint can neither lift the cost cap nor credit results to the wrong model. A `length`-truncated reply is cached only when the request set its own output cap.

### Management console and release readiness (F1, 2026-12-09)

- **Credential handling (ADR-028).** The browser never holds an admin credential: it is sealed with AES-256-GCM (HKDF from `CONSOLE_SESSION_SECRET`, at least 32 bytes) in an `HttpOnly`, `SameSite=Strict`, `Secure` (production) cookie for at most 8 hours and never past the credential's own expiry. E2E tests assert it is absent from page HTML, `document.cookie`, local and session storage.
- **Authorisation.** The admin API decides every permission with the user's own credential; the console only hides controls. Tenant admins are confined to their tenant and viewers cannot write (tested through the app). Admin calls pass a method-and-path allow-list and go to a loopback admin URL only; redirects are refused.
- **CSRF and headers.** Server actions use Next's Origin check; the playground handler checks Origin against Host itself. A nonce-based CSP allows no inline or third-party scripts (`style-src 'unsafe-inline'` remains); `Referrer-Policy: same-origin`, `nosniff`, COOP.
- **Playground.** Disabled unless `CONSOLE_PLAYGROUND_KEY` and `CONSOLE_PLAYGROUND_TENANT` are set. Every request re-validates the caller's credential (`whoami`), refuses viewers and other tenants' admins, and refuses a configured tenant that is not a synthetic demo tenant (named `demo` or `demo-…`). Requests are attributed to the demo key, not to the console user.
- **Demo data.** The `demo-synthetic` tenant's traffic comes from the mock provider; every page of it carries a Synthetic data banner. `scripts/seed_demo.py` writes credentials and the playground key to `.demo/secrets.env` (created 0600, git-ignored), never to stdout, and revokes the console credentials of earlier runs. Its synthetic history (`scripts/seed_history.py`) refuses non-synthetic tenants and `NEXUS_ENV=production`, does not copy shadow results (no unleased shadow evidence), writes only as `nexus_app` inside the tenant's RLS transaction with the ledger's own statements, reserves and settles current-period spend through `BudgetLedger` (a hard budget still refuses; as in the gateway, the reservation precedes the row, a re-run never charges a request twice, and an interrupted lease is settled by the sweeper at its amount), and labels every row `trace_id = 'synthetic-history'`; ids are deterministic, so re-runs insert nothing twice.
- **Secret scanning.** gitleaks v8.30.0 over the full history (66 commits, `--log-opts=--all`) found no leaks on 2026-12-09; a scan of the working directory found none in files git can commit (only third-party packages, the downloaded dataset and Next's per-build keys in git-ignored folders). CI runs gitleaks on every push.
- **Deployment boundary.** OIDC, MFA and SSO are not implemented. The console must not be exposed to the public internet: the shipped Compose file publishes the reverse proxy on loopback only, and remote access needs an access-control layer in front of it (VPN, an identity-aware proxy or mutual TLS). See docs/OPERATIONS.md.
