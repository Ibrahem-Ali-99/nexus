# Changelog

All notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] - unreleased (release candidate)

First public release candidate: a self-hostable gateway for evaluation, not production-certified.
Licensed under the Apache License 2.0.

### Added

- OpenAI-compatible `POST /v1/chat/completions` (streaming and non-streaming) with adapters for
  OpenAI-compatible providers, Anthropic, Gemini and a deterministic mock provider.
- Constraint-aware routing: privacy tier, residency, allow-lists, capabilities, context window,
  circuit state and hard budgets re-checked on every attempt, with versioned routes and an
  auditable decision record for every request.
- Reliability: retries, fallbacks, circuit breakers, per-deployment capacity, rate and
  concurrency limits, budget reservation and settlement.
- Multi-tenant governance: tenants, projects, API keys, roles (operator, tenant admin, viewer),
  forced PostgreSQL row-level security and a hash-chained audit trail.
- Evaluation: experiments, a regression gate that guards route activation, and shadow policies.
- Management console (Next.js) with overview dashboard, decision explorer and constraint funnel,
  routing policies, evaluation lab, shadow policies, budgets, reliability and audit views.
- Container images, Compose deployment with HTTPS reverse proxy, CI, runbooks, backup and
  restore drill, SBOMs and a labelled synthetic demonstration tenant.

### Research result

- Learned routing was evaluated against pre-registered gate G1, which **failed**; learned routing
  is shipped disabled. See [docs/CASE_STUDY.md](docs/CASE_STUDY.md).

### Known limitations

- No OIDC, MFA or SSO for the console; not for internet-facing administration as is.
- See the limitations sections of [README.md](README.md) and
  [docs/RELEASE_AUDIT.md](docs/RELEASE_AUDIT.md).
