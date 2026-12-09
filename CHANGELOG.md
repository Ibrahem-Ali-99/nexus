# Changelog

All notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Static console showcase for GitHub Pages (docs/SHOWCASE.md): the production console rendered
  over a recorded snapshot of the synthetic tenant, with simulated actions and playground and a
  permanent "no live backend" banner. Built by `npm run build:showcase` without changing
  `console/src/`; CI builds it on every pull request; publishing is a manual workflow.

## [0.2.0] - 2026-12-09 (pre-release)

Public demonstration release: everything needed to run a read-only, anonymous NEXUS demo on one
VPS with private administration. Rehearsed locally; not yet deployed to a real server.

### Added

- Public demonstration mode (ADR-029, docs/PUBLIC_DEMO.md): anonymous, read-only console on the
  synthetic tenant; playground limited to approved mock models with per-visitor and global rate
  limits and a concurrency gate; writes and credential sign-in refused server-side; separate,
  loopback-only admin console reached over SSH.
- `deploy/compose/public-demo.yml` and `deploy/proxy/Caddyfile.public-demo`: resource limits on
  every container, bounded logs, internal paths refused at the proxy.
- `deploy/vps/`: host hardening, deploy, rollback (with database restore), daily demo reset,
  backups, partition maintenance, health and exposure checks, systemd timers, runbook.
- `scripts/seed_demo.py --public-demo` and `scripts/public_demo_probe.py` (black-box checks).
- Per-visitor limit on anonymous page views (180 a minute per address or IPv6 /64, 6,000 in
  total) in public demo mode; the playground keeps its tighter limiter.
- `deploy/vps/check-demo-session.py`: health opens a real anonymous demo session.

### Security

- In public demo mode the console accepts only demo viewer sessions, sealed under a separate
  key label, so a cookie from any other console mode cannot be used there.
- The VPS scripts refuse a private admin console that shares the public session secret.
- Playground requests are counted before any admin API or gateway work.

### Fixed

- VPS scripts are committed executable and pass shellcheck on Ubuntu 24.04.
- Rollback returns to the last successful release and restores exactly that deploy's dump into
  an empty database; deploy, reset, backup, rollback and maintenance never overlap (one lock).

### Known limitations

- Real-server checks are still outstanding: host hardening, firewall, systemd timers, a reboot, a
  public certificate and an external port scan (docs/evidence/f4/README.md).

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
