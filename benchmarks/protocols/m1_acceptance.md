# M1 acceptance checks (pre-registered)

**Status:** frozen before M1 verification. These checks make the roadmap's M1 acceptance
criteria concrete and are not weakened afterwards. If a check cannot be run, it is reported as
**not verified**, with the reason.

| # | Roadmap criterion | Check | Evidence |
|---|---|---|---|
| A1 | OpenAI SDK unmodified against the mock | The official `openai` Python SDK (pinned dev dependency) is used with only `base_url`/`api_key` changed. It must pass non-stream, stream, stream with `include_usage`, an error mapping (429 → `RateLimitError`) and an unknown-model case (→ 422 `no_eligible_model`), against a real uvicorn gateway and the mock. | `tests/integration/test_stack.py` (`test_openai_sdk_*`; corrected path, 2026-12-08) |
| A2 | OpenAI SDK against local Ollama/vLLM | Same SDK, non-stream and stream against a local Ollama chat model. This needs a local model; if none is available, the check is reported as not verified. | manual run log in the M1 report |
| A3 | Cancel propagates (GW-8) | A client disconnecting mid-stream causes the gateway to close the upstream connection. The mock records the disconnect, and the usage row is written with `status='cancelled'` and `usage_estimated=true`. | integration test |
| A4 | Streamed usage recorded (GW-9, PV-6) | A stream without `include_usage` gets no usage chunk downstream, yet the ledger row carries the provider-reported tokens (`usage_estimated=false`). A mid-stream drop gives an SSE error event and an estimated usage row. | integration tests |
| A5 | Isolation suite green (TN-1, NF-7) | Run as `nexus_app` through PgBouncer in transaction mode, with two tenants. It covers: no rows without tenant context; only own rows with context; WITH CHECK rejecting cross-tenant inserts and updates; no context leakage across pooled connection reuse; `auth_lookup` returning only principal fields; and the app role being unable to bypass RLS or read partitions directly. | `tests/integration/test_isolation.py` |
| A6 | Overhead MEASURED and committed (EV-7) | As in [m1_overhead.md](m1_overhead.md). | `benchmarks/results/m1-overhead-*` |
| A7 | Egress property-test scaffold (TN-7) | Hypothesis tests that no `EgressPermit` can be built below the classification or outside the allowed regions, and that the guarded backend refuses non-global, metadata and mapped addresses. | `tests/test_egress.py` |
| A8 | Auth (AC-1, AC-5) | Keys are 256-bit and HMAC-peppered, with versioned pepper rotation. Revoked, expired, malformed and unknown keys all give an identical 401. The admin token is required, and the dev bootstrap token is single-use and loopback-only. | unit + integration tests |
| A9 | Ledger never drops (M1.6) | When the database is unavailable, rows spill to a local file and replay idempotently when the database returns. | unit + integration tests |
| A10 | Health and drain (RL-7) | `/livez` and `/readyz` work, with readiness failing when the database is down. On shutdown, readiness flips and in-flight streams finish within the grace period. | integration test |
| A11 | Quality gate | `scripts/check.py` passes: format, lint, strict mypy, import contracts, tests with coverage ≥ 85 % on routing/policy/metering, and pip-audit. | gate output |

Deferred to later milestones by the roadmap, and not M1 checks:
- routes (`nexus/route:`) and `cheapest`/`rule` strategies (M3a);
- retries, fallback and circuit breakers (M4);
- budgets and rate limits (M4);
- Redis pub/sub key revocation (with Redis in M4; M1 revocation takes effect within the auth-cache TTL);
- `GET /v1/models` (GW-4, P1);
- the Anthropic adapter (M4).
