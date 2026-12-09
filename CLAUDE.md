# NEXUS — Project Instructions

NEXUS is a self-hostable LLM gateway whose core contribution is a constraint-aware, evaluation-driven model router. Start with [docs/PROJECT_VISION.md](docs/PROJECT_VISION.md).

## Current phase

**M0, M2, M2b (gate G1: FAIL), M1 (gateway vertical slice), M1 hardening, M3a (constraint routing and decision records), M4 (reliability and budgets) with its hardening pass, M6 (multi-tenant governance) with its follow-up, M7 (evaluation, regression gate and shadow mode, 2026-12-08), the backend completion pass and management console (2026-12-09) and F1 (release readiness: containers, CI, runbooks, documentation, 2026-12-09) are complete; no further milestone is authorised. Repository publication and external deployment await the owner's authorisation.** Learned routing stays disabled in production. Do not start M3b, M5 or later milestones, provision infrastructure, spend money, call paid model APIs, create remote repositories or push until the project owner explicitly authorises it (see [docs/IMPLEMENTATION_ROADMAP.md](docs/IMPLEMENTATION_ROADMAP.md)).

## Document map

| Doc | Read when |
|---|---|
| docs/REQUIREMENTS.md | Implementing any feature — cite requirement IDs (e.g. RT-3) in commits/tests |
| docs/ARCHITECTURE.md | Touching module boundaries, data model, request pipeline, failure handling |
| docs/ROUTING_ENGINE_DESIGN.md | Anything in `routing` or `evaluation` |
| docs/SECURITY.md | Auth, tenancy, secrets, guardrails, dependencies |
| docs/EVALUATION_STRATEGY.md | Writing benchmarks or reporting any number |
| docs/TECH_STACK.md / docs/DECISIONS.md | Adding a dependency or changing a decision |

## Non-negotiable rules

1. **Never fabricate results.** Every number in docs/README is labelled **TARGET** or **MEASURED**; MEASURED numbers link to a run artefact (`benchmarks/results/<run-id>/`) with git SHA, data hash, seed and hardware.
2. **Policy constraints never relax** (ADR-013): privacy tier, region, allow-lists, capabilities, context window, open circuits and hard budgets are re-checked for every attempt — route, concrete alias, fallback, escalation, exploration, default model, cache hit — and the privacy/region/allow-list check applies to **every egress path** carrying tenant content (embeddings, judges, verifiers, eval runs, detectors, exporters). Budgets are reserved per attempt. Any change here needs property-based tests.
3. **Tenant isolation:** every tenant-owned table has `tenant_id` + forced RLS from the first migration (SECURITY.md §5); cache keys and routing indices are tenant-scoped; the isolation suite must stay green.
4. **Never load pickled artefacts or download models at runtime** (ADR-018, SECURITY §9). Policy artefacts are server-built, data-only, signed.
5. **No content in logs/traces** unless the tenant opted in (ADR-012). No secrets anywhere in the repo; use `.env.example` placeholders.
6. **`routing` is I/O-free** and shared by the gateway and `nexus-eval`; keep online/offline parity tests passing.
7. **Dependencies:** hash-pinned, justified in the PR, licence-checked, 7-day cool-down for non-security updates (ADR-014). LiteLLM is not a runtime dependency (ADR-003).
8. **Decisions:** changing an ADR or resolving a `U-xx` item updates docs/DECISIONS.md in the same change.

## Engineering conventions (to apply once implementation starts)

- Python 3.12+, FastAPI, httpx, Pydantic v2; strict mypy on `routing`, `policy`, `metering`, `resilience`.
- Ruff for lint/format; pytest + Hypothesis; import-linter contracts mirror ARCHITECTURE §3.
- Tests never call live providers; use the mock provider or recorded fixtures. Live smoke tests are opt-in.
- Commit messages: professional, imperative, reference requirement IDs; no generated-content attribution.

## Commands

- `uv sync --locked`: create the environment from the hash-pinned lockfile.
- `uv run python scripts/check.py [--fast]`: run the quality gate (format, lint, strict mypy, import contracts, tests with coverage, and pip-audit unless `--fast`).
- `uv run python scripts/fetch_llmrouterbench.py` and `uv run python scripts/fetch_embedding_model.py`: fetch the pinned, SHA-256-verified data and model.
- `uv run python -m nexus.evaluation.m2 [--cost-policy as_recorded]`: run the pre-registered M2 experiment. It refuses dirty trees and writes to `benchmarks/results/<run-id>/`.
- `uv run python -m nexus.store.migrate`: apply migrations and the registry seed (needs `NEXUS_OWNER_DATABASE_URL`, `NEXUS_APP_DB_PASSWORD`).
- `uv run python -m nexus.store.maintain`: create monthly partitions ahead and drop those past retention (schema owner; schedule it).
- `uv run python -m nexus.serve`: run the gateway (and the loopback admin API); `uv run python -m nexus.providers.mock --port 9100` runs the mock provider.
- `uv run --env-file <env> python scripts/check.py`: with `NEXUS_DATABASE_URL`/`NEXUS_OWNER_DATABASE_URL` set (Compose Postgres + PgBouncer), the integration and isolation suites run too; without them they are skipped.
- Integration needs `NEXUS_REDIS_URL` too (Compose Valkey) for the M4 limiter suite; `NEXUS_M4_EVIDENCE=<dir>` makes the M4 fault-injection tests write their measured values there.
- `uv run --env-file <env> python scripts/bench_overhead.py`: the pre-registered M1 overhead benchmark (refuses dirty trees; writes `benchmarks/results/m1-overhead-*`).
- `uv run python -m nexus.evaluation.experiments run|compare|history`: M7 experiments (refuses dirty trees; exit 3 on regression; the endpoint executor needs `NEXUS_EVAL_API_KEY` and a loopback endpoint).
- `uv run --env-file <env> python scripts/backup_restore_drill.py`: local backup/restore drill (OP-2).
- Containerised platform: `docker compose --env-file deploy/compose/platform.env -f deploy/compose/docker-compose.yml -f deploy/compose/platform.yml up -d --build --wait` (profiles `demo`, `seed`; see docs/DEPLOYMENT.md).
- Console: `cd console && npm ci && npm run typecheck && npm run lint && npm test && npm run build`; `npm run e2e` against a live stack (E2E_* variables).
- `uv run python scripts/fetch_autobench.py` then `uv run python -m nexus.evaluation.m2b`: fetch the second suite and run the pre-registered M2b experiments (both suites; suite 1 must reproduce the committed M2 run exactly).
