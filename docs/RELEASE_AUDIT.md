# Release audit F2: publication readiness (2026-12-09)

Audit of commit `37ad2d7` plus the F2 changes, before any public repository exists. Standards
mapping: [STANDARDS_ASSESSMENT.md](STANDARDS_ASSESSMENT.md). Raw evidence:
[evidence/f2/](evidence/f2/).

## 1. Secrets and privacy

| Check | Method | Result |
|---|---|---|
| Secrets in the whole history (all branches: `main`, `m3a`; no tags, no stashes) | gitleaks 8.30.0, `git --log-opts=--all`, 56 MB | **0 findings** ([gitleaks-history.json](evidence/f2/gitleaks-history.json)) |
| Secrets in the publishable tree | gitleaks `dir` on the working copy, filtered to `git ls-files` | **0 findings in tracked files** (245 in ignored `.venv`, `node_modules`, build and cache directories, never published) |
| Environment files, keys, certificates, dumps | `git ls-files` patterns | none tracked; only `.env.example` placeholders |
| E-mail addresses in tracked files | regex over `git ls-files` | none |
| Machine paths | regex | benchmark provenance records `D:\Nexus\src` and NumPy's own CI build paths (`C:/Users/runneradmin/...`); no user names. Kept unchanged because they are part of hashed, cited run artefacts |
| Request/response content | review of `benchmarks/results` logs and CSVs | no prompts or model outputs; logs contain ids and metadata only |
| Screenshots | 54 images, PNG chunk scan; visual review | no `tEXt`/`iTXt`/`eXIf`/`tIME` metadata; content is the synthetic demo tenant only, no credentials |
| Assistant-specific metadata | grep | `CLAUDE.md` (assistant instruction file) **removed from the published tree** in F2 (kept locally, git-ignored); its rules live on in CONTRIBUTING.md. No generated-content trailers in any commit message |
| **Commit author metadata** | `git log --all --format` | all 80 commits carry the owner's personal e-mail address. **Owner decision required** (see §8); changing it needs a history rewrite, which was not performed |

No real secret was found, so no rotation is required.

## 2. Application and AI security

Adversarial, black-box probes against the production containers (`scripts/security_probe.py`):

- **Edge, 22/22 held** (including two preconditions: the stack answers and a gateway key is supplied, so an unreachable stack can never pass) ([probe-edge.json](evidence/f2/probe-edge.json)): admin API, `/metrics` and
  `/readyz` answered by the console's HTML 404, never by the gateway or admin API; security headers present (HSTS, CSP with nonces,
  `frame-ancestors 'none'`, nosniff, Referrer-Policy) and no version banner; unauthenticated and
  forged-key requests 401; malformed JSON 400 without internals; 8 MiB bodies 413 with and without
  Content-Length; CL.TE smuggling toward `/admin` handled by the proxy (the trailing request is
  routed to the console's 404, never to the admin API); duplicate Content-Length 400; path-like,
  SQL-metacharacter model names and absurd `max_tokens` 422.
- **Admin plane, 38/38 held** (including preconditions: all roles' credentials supplied, a *real* second tenant (`default`) found by the operator, audit chain intact beforehand) ([probe-admin.json](evidence/f2/probe-admin.json)): forged or
  missing credentials 401; a tenant admin cannot mint operator credentials, credentials for other
  tenants or credentials outliving its own, cannot read platform scope, change shared deployment
  capacity, register evaluation runs, read or write another tenant's usage, decisions, keys,
  audit, budgets, routes or projects (each paired with a control read of its own tenant's same
  path that must succeed, so a 403 cannot come from a missing route), relax its privacy envelope or delete its tenant (all 403);
  a viewer cannot mint, change budgets, create keys or purge the cache; refusals are written to
  the audit trail (17 new records) and the hash chain verifies afterwards.
- **Database, RLS** ([rls-probe.txt](evidence/f2/rls-probe.txt)): as the application role, no
  tenant or an unknown tenant sees 0 rows; the demo tenant sees only its own rows; RLS is enabled
  and forced on the tenant tables; the role holds no direct grants on `audit_log`.

Code review covered the egress guard (DNS rebinding and IPv6 embeddings), the console session
seal (AES-256-GCM), the playground route (origin check, per-request `whoami`, demo-tenant-only,
bounded inputs, abort on disconnect) and credential minting rules. Earlier milestones' suites
cover budgets under concurrency, cache isolation and encryption, audit tampering, streaming
cancellation, the evaluation gate and the synthetic-history restrictions (627 tests).

**Findings:** no critical, high or medium vulnerability. Low / hardening items, not blocking:

| # | Finding | Remediation |
|---|---|---|
| L1 | Session cookie lacks the `__Host-` prefix (ASVS V3.3.3) | rename on HTTPS deployments |
| L2 | CSP `base-uri 'self'` instead of `'none'` (V3.4.3) | tighten |
| L3 | Demo Compose publishes Postgres, PgBouncer, Valkey, Grafana and Prometheus on 127.0.0.1 | documented operator convenience; remove for shared hosts |
| L4 | Caddy answers unknown `Host` values with an empty 200 | add a catch-all that returns 421/404 |
| L5 | Console sign-in has no lockout/MFA/OIDC | required before internet-facing administration (already documented) |

## 3. Supply chain

| Check | Result |
|---|---|
| Python lockfile | `uv sync --locked`; hash-pinned `uv.lock`; `pip-audit --strict` clean (quality gate) |
| JavaScript lockfile | `npm ci`; `npm audit`: 0 vulnerabilities (all and production) |
| Image contents vs lockfile | the gateway image's 53 Python distributions equal the locked runtime set |
| External image digests | every external image and Dockerfile `FROM` is pinned by `@sha256` (CI-enforced) |
| GitHub Actions | every `uses:` pinned to a full commit SHA; workflow `permissions: contents: read` |
| Images run as non-root | `nexus` and `node` users (CI-enforced) |
| SBOMs | [sbom/](../sbom/): CycloneDX 1.5 (Python runtime 54 components, Python all 100; console 13 production packages as resolved by `npm sbom --omit dev`), SPDX 2.3 (console) |
| Container image CVE scan | Trivy 0.69.1 (digest-pinned, owner-approved) on both images ([trivy-images.txt](evidence/f2/trivy-images.txt)). The first scan found HIGH/CRITICAL issues with fixes available: Debian packages (glibc, PAM, util-linux, zlib, zstd) older than Debian's security updates, and the console's bundled npm CLI (tar, cross-spawn, pacote, sigstore and others). **Remediated:** runtime stages now apply Debian security updates and the console image drops npm, npx and corepack (never used by `node server.js`). **After:** 0 HIGH/CRITICAL with a fix available. Remaining HIGH/CRITICAL have no Debian fix and no reachable path: Kerberos (linked only by libtirpc, never loaded), SQLite (only Python's unused `sqlite3` module), zlib CVE-2023-45853 (minizip, will-not-fix), ncurses, perl, gzip, acl and systemd libraries (no network input). Re-scan on every image build after publication |

## 4. Licensing and redistribution

**Accessibility fixes from the final review** (WCAG 2.2): tooltips are hoverable and dismissible with Escape (1.4.13), chart readouts close with Escape, the line chart announces the selected day, focused elements are not hidden under the sticky bar (2.4.11), and info buttons have 24 px targets (2.5.8).

No committed material was found that may not be redistributed. Details and attributions:
[THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md). Committed benchmark artefacts hold only item
ids and numeric outcomes (LLMRouterBench, MIT; AutoBench, CC BY 4.0 with attribution); no fonts,
models or vendored code are committed; dependencies are permissive or file-level copyleft used
unmodified (MPL-2.0), with LGPL libvips only inside built console images; Grafana (AGPL-3.0) runs
unmodified as a separate service. Residual uncertainty: GPQA and HLE terms on publishing per-item
scores were not re-read (ids and scores reveal no item content; low risk). The project licence is
**Apache-2.0** (`U-06`, chosen by the owner on 2026-12-09).

## 5. Engineering quality and tests

See §7 of the final report in the commit history; the evidence is:
`scripts/check.py` (format, lint, strict mypy, import contracts, 627 tests including integration
and isolation suites, pip-audit), console type check, lint, unit tests and production build, the
Playwright suite on the production containers (axe on every page, light and dark, mobile), the
backup/restore drill (OP-2, F1) and container health checks. Gate output: [quality-gate.txt](evidence/f2/quality-gate.txt). Benchmarks were not re-run: F2 made
no change to the request path.

## 6. Publication gate

| Criterion | State |
|---|---|
| No real secret or confidential information | Met (owner e-mail in commit metadata is the owner's decision) |
| No unresolved critical/high exploitable vulnerability | Met: application, dependencies and images (no fixable or reachable HIGH/CRITICAL; see §3) |
| Redistribution licensing certain | Met: committed assets cleared; project licence Apache-2.0 |
| Mandatory tests pass | Met (see final report) |
| No unsupported documentation claims | Reviewed; standards are self-assessed, not certified |
| Required release evidence present | Met: `docs/evidence/f2/` (scans, probes, RLS, gate, e2e) |

**Gate result: PASS**, with the licence chosen (Apache-2.0); the author e-mail in commit metadata remains the owner's decision.
