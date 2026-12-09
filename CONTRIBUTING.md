# Contributing to NEXUS

Thank you for your interest. Start with [docs/PROJECT_VISION.md](docs/PROJECT_VISION.md) and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Ground rules

1. **Never fabricate results.** Every number in the docs is labelled **TARGET** or **MEASURED**;
   a MEASURED number links to a run artefact under `benchmarks/results/<run-id>/` with git SHA,
   data hash, seed and hardware. Synthetic demonstration data is never evidence.
2. **Policy constraints never relax** (ADR-013): privacy tier, region, allow-lists, capabilities,
   context window, open circuits and hard budgets are re-checked on every attempt and on every
   egress path. Changes here need property-based tests.
3. **Tenant isolation:** every tenant-owned table has `tenant_id` and forced row-level security;
   cache keys and routing indices are tenant-scoped; the isolation suite must stay green.
4. **No content in logs or traces** unless the tenant opted in; no secrets in the repository.
5. **`routing` is I/O-free** and shared by the gateway and the evaluation tooling.
6. **Dependencies** are hash-pinned, justified and licence-checked (7-day cool-down for
   non-security updates). Changing an architectural decision updates
   [docs/DECISIONS.md](docs/DECISIONS.md) in the same change.
7. Tests never call live model providers; use the mock provider or recorded fixtures.

## Development

```bash
uv sync --locked                          # Python 3.12 environment from the lockfile
uv run python scripts/check.py --fast     # format, lint, strict mypy, import contracts, tests
uv run python scripts/check.py            # the same plus pip-audit
cd console && npm ci && npm run typecheck && npm run lint && npm test && npm run build
```

With `NEXUS_DATABASE_URL`, `NEXUS_OWNER_DATABASE_URL` and `NEXUS_REDIS_URL` set (the Compose
Postgres, PgBouncer and Valkey), `check.py` also runs the integration and tenant-isolation
suites. `npm run e2e` runs the browser suite against a live stack (see
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)), and `scripts/security_probe.py` runs the black-box
adversarial probes.

## Pull requests

- One focused change per pull request, with tests; cite requirement IDs (for example `RT-3`)
  from [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) in commits and tests.
- Commit messages are imperative and professional.
- CI must pass: quality gate, secret scan, image pinning and non-root checks, console checks and
  the end-to-end suite.
- Report security issues privately, as described in [SECURITY.md](SECURITY.md).
