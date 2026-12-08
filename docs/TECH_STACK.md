# NEXUS — Technology Stack Evaluation

**Status:** Draft v2. Decisions reference ADRs in [DECISIONS.md](DECISIONS.md). Versions are **not pinned yet** — exact versions are chosen and hash-locked when dependencies are first installed (M0), after checking current releases and advisories.

Legend: **Adopt (MVP)** · **Adopt later** (with trigger) · **Integrate optional** · **Reject for now**

| Technology | Verdict | Justification | Alternatives considered |
|---|---|---|---|
| **Python 3.12+** | Adopt (MVP) | ML ecosystem (embeddings, sklearn, ONNX Runtime, eval tooling) and router code shared online/offline (ADR-002). Async I/O is sufficient for an I/O-bound proxy if the hot path stays lean. | Go (lower overhead, weaker ML ecosystem); Rust (best performance, slowest iteration). Revisit trigger: NF-1 missed after profiling. |
| **FastAPI + Uvicorn** | Adopt (MVP) | Typed request models, OpenAPI generation, mature ASGI. For streaming hot paths use raw `StreamingResponse` and avoid per-chunk Pydantic validation. | Starlette alone (less boilerplate help); Litestar (smaller community). |
| **Pydantic v2** | Adopt (MVP) | Schema validation at boundaries; fast core. | msgspec (faster; consider for hot-path serialization if profiling shows need). |
| **httpx (async)** | Adopt (MVP) | Streaming HTTP client with connection pooling and timeouts; adapters own protocol translation. | aiohttp (comparable); official provider SDKs (heavier, less uniform error handling). |
| **LiteLLM** | Reject as runtime dependency; use as **benchmark comparator**; optional adapter (U-08) | Core gateway must stay small and auditable; LiteLLM had two PyPI compromises in 2026; NEXUS needs only 3 protocols. | Embedding LiteLLM SDK for provider long tail behind adapter interface. |
| **PostgreSQL 16/17 + pgvector** | Adopt (MVP) | One durable store for config, usage, decisions, eval data and vectors; RLS for tenancy; partitioning for logs (ADR-004). | Separate vector DB (Qdrant) — unnecessary at expected scale; online kNN index is in-memory anyway. |
| **Redis (or Valkey)** | Adopt (MVP) | Atomic rate limits and budget counters (Lua) as a rebuildable cache of the Postgres ledger (ADR-017), circuit/quota/health state, config-invalidation pub/sub, encrypted exact cache (ADR-005). Valkey is a licence-friendly drop-in if preferred (U-14). | Postgres-only counters (too slow/contended for hot path). |
| **ClickHouse** | Adopt later | Excellent for analytics at scale; unnecessary below trigger in ARCHITECTURE §11. Langfuse brings its own if adopted. | Postgres + rollups (MVP). |
| **Kafka** | Reject for now | No multi-consumer streaming need; adds significant ops burden (ADR-006). | In-process buffer + local spill file (ADR-006); Redpanda if trigger fires. |
| **vLLM** | Integrate | Self-hosted serving for `restricted` tier via OpenAI-compatible API; no code coupling. | Ollama for local CPU dev; TGI/SGLang equally viable through same adapter. |
| **OpenTelemetry** | Adopt (MVP) | Vendor-neutral traces/metrics; GenAI semconv still Development → pin and isolate mapping (ADR-007). | Vendor SDKs (lock-in). |
| **Prometheus + Grafana** | Adopt (MVP) | Standard metrics/alerting; dashboards as code. | Managed equivalents in production. |
| **Langfuse** | Integrate optional | Trace exploration, annotation queues, prompt mgmt — via OTLP export; not a hard dependency (ADR-008). | Grafana Tempo for raw traces. |
| **Next.js + TypeScript** | Adopt later (post-MVP) | Console for routing decision explorer and eval reports; until then admin API + CLI + Grafana. | Server-rendered Python UI (simpler, less impressive/capable); Grafana-only. Decision U-04. |
| **Docker / Compose** | Adopt (MVP) | Reproducible local stack and demo deployment. | — |
| **Kubernetes + Helm** | Adopt later (post-MVP) | Production reference topology; not needed to demonstrate value. | Nomad, ECS. |
| **Terraform** | Adopt later (post-MVP), plan-only | Describe cloud reference infra; **no `apply`** without explicit approval and budget. | Pulumi, OpenTofu (licence-neutral fork — candidate, U-15). |
| **GitHub Actions** | Adopt (M0) | CI for lint/type/test/eval gates; local-only until a remote is authorised. | — |
| **uv** | Adopt (M0) | Fast, lockfile with hashes, reproducible envs. | pip-tools, Poetry. |
| **Ruff, mypy (strict on core modules), pytest, Hypothesis** | Adopt (M0) | Lint/format, types, tests, property tests for invariants. | pyright instead of mypy (either acceptable). |
| **import-linter** | Adopt (M0) | Enforces module boundaries in ARCHITECTURE §3. | Custom checks. |
| **Local embedding: ONNX Runtime + small sentence-embedding model** | Adopt (M2 offline, M5 online) | CPU-only, low-latency embeddings in-process; model choice by experiment E3/E8 (U-02). | Remote embedding API (adds 50 ms+ and egress of content — conflicts with privacy tiers). |
| **numpy / scipy** | Adopt (M2) | Vectorised kNN, bootstrap, exact binomial (Clopper-Pearson) and t-based bounds. scikit-learn deferred until logistic/isotonic models (P2). | — |
| **onnxruntime + tokenizers** | Adopt (M2) | Local CPU sentence embeddings from an SHA-256-pinned ONNX model file fetched once by a verified script (never at runtime). | sentence-transformers/torch (heavy, pickle-based checkpoints) |
| **Data loading** | stdlib `json`/`tarfile` (M2) | LLMRouterBench ships JSON in a tarball; no `datasets`/pyarrow needed yet. | HF `datasets` |
| **Task runner** | `scripts/check.py` via `uv run` (M0) | Cross-platform (Windows/Linux), single entrypoint for local and CI checks. | make (not on Windows), nox (extra dependency) |
| **Presidio** | Integrate (post-MVP) | PII detection; model files pinned and baked, no runtime download (ADR-018). | Cloud DLP APIs (conflict with privacy tiers). |
| **Prompt-injection classifier (open model)** | Integrate (post-MVP) | Served locally; choice by measured TPR/FPR. | Commercial APIs. |
| **k6 or Locust** | Adopt (M1/M4) | Load and overhead benchmarks. | wrk/vegeta (lower-level). |
| **Job queue** | Proposed: Postgres-backed (`SKIP LOCKED`) for worker jobs (U-01 open) | Durable, transactional with app data, no new infra; volume is low. Usage writes are not jobs (ADR-006). | Redis Streams-based queue; Celery (heavier). |

## Dependency policy (summary of ADR-014)

- Every dependency needs a one-line justification and licence check in the PR.
- Hash-pinned lockfiles; 7-day cool-down for non-security updates.
- Prefer the standard library and a few well-maintained libraries over frameworks.

## M1 runtime dependencies (added 2026-12-07)

Hash-pinned in `uv.lock`; licences read from installed package metadata; `pip-audit --strict`
clean at the M1 commit.

| Package | Version | Licence | Why |
|---|---|---|---|
| fastapi | 0.165.0 | MIT | HTTP API layer (TECH_STACK core choice) |
| uvicorn | 0.55.0 | BSD-3-Clause | ASGI server; `DrainingServer` subclass for graceful drain |
| httpx | 0.29.0 | BSD-3-Clause | Upstream egress client (custom DNS-pinned transport, no redirects, no env proxies) |
| certifi | 2026.11.20 | MPL-2.0 | CA bundle for the egress client (unmodified use; MPL file-level copyleft not triggered) |
| asyncpg | 0.32.0 | Apache-2.0 | Postgres driver (statement cache off for PgBouncer transaction mode) |
| prometheus-client | 0.26.0 | Apache-2.0 AND BSD-2-Clause | `/metrics` on the admin port |
| opentelemetry-api / -sdk / -exporter-otlp-proto-http | 1.45.2 | Apache-2.0 | Traces (OB-1), GenAI semconv pinned to 1.37.0 |
| openai (dev only) | 3.60.0 | Apache-2.0 | Acceptance tests drive the gateway with the official SDK (A1); not a runtime dependency |

LiteLLM remains excluded (ADR-003).
