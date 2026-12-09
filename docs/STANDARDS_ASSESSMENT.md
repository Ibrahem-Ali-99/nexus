# Industry standards assessment (F2, 2026-12-09)

A self-assessment against public standards, with the evidence behind each status. **It is not a
certification or a claim of compliance**: no third party has audited NEXUS. Status values:
**Pass** (implemented and verified by the cited evidence), **Partial**, **Fail**, **Not verified**
(not tested in this audit) and **N/A**.

Evidence keys: `probe` = `scripts/security_probe.py` results in
[evidence/f2/](evidence/f2/) (60/60 held against the production containers); `rls` =
[evidence/f2/rls-probe.txt](evidence/f2/rls-probe.txt); `gate` = `scripts/check.py` (627 tests incl.
integration and isolation suites); `e2e` = Playwright suite on the production containers (axe in
light and dark); `ci` = [.github/workflows/ci.yml](../.github/workflows/ci.yml).

## Versions assessed

| Standard | Version | Source |
|---|---|---|
| OWASP ASVS | 5.0.0 (May 2025), Level 2 | github.com/OWASP/ASVS, tag v5.0.0 (official CSV) |
| OWASP Top 10 | 2025 | owasp.org/Top10/2025 |
| OWASP API Security Top 10 | 2023 | owasp.org/API-Security |
| OWASP Top 10 for LLM Applications | 2025 | genai.owasp.org/llm-top-10 |
| OWASP LLMSVS | 0.1 (incubator draft) | owasp.org/www-project-llm-verification-standard |
| NIST SSDF | SP 800-218 v1.1 | csrc.nist.gov/pubs/sp/800/218/final |
| OpenSSF Scorecard | v5 checks | github.com/ossf/scorecard |
| SLSA | v1.1, Build track | slsa.dev/spec |
| WCAG | 2.2, Level AA | w3.org/TR/WCAG22 |
| OpenAPI | 3.1 (as emitted by FastAPI; 3.2.0 is current) | spec.openapis.org |
| OpenTelemetry | traces/metrics stable; GenAI conventions in development | opentelemetry.io |
| SBOM | CycloneDX 1.5, SPDX 2.3 | cyclonedx.org, spdx.dev |

Requirement-level identifiers for the OWASP Top 10 2025 (A05-A09 names), the LLMSVS chapters,
SSDF practice IDs and SLSA level text were taken from the auditors' knowledge and not re-read from
the primary documents in this audit; ASVS IDs were read from the official v5.0.0 CSV.

## OWASP ASVS 5.0.0, applicable Level 1-2 requirements

| ID | Applicability | Implementation | Evidence | Status | Remaining risk / remediation |
|---|---|---|---|---|---|
| V1.2.4 parameterised queries | Yes | asyncpg positional parameters throughout `store`, `metering`, `governance` | gate; probe (SQL metacharacters: 422/200, no internals) | Pass | - |
| V1.2.1 output encoding | Console | React escaping; no `dangerouslySetInnerHTML` with data | e2e, code review | Pass | - |
| V1.3.6 SSRF allow-lists | Provider egress | `providers/egress.py`: resolve once, check every address (IPv4-mapped, NAT64, 6to4, Teredo, metadata), connect to checked IPs, https only | unit tests of `address_allowed`; review | Pass | Add a test that every egress client is built by `guarded_client` |
| V2.4.1 anti-automation | Gateway | per-key rate and concurrency limits, budgets, body limit | probe (8 MiB body 413, chunked 413); M4 evidence | Pass | Console sign-in has no lockout; front with an access-control layer |
| V3.3.1/3.3.4 cookie Secure, HttpOnly | Console | `actions.ts` (`secure` in production, `httpOnly`) | code; e2e | Pass | - |
| V3.3.2 SameSite | Console | `sameSite: "strict"` | code | Pass | - |
| V3.3.3 `__Host-` prefix | Console | cookie named `nx_session` | code | Partial | Rename to `__Host-nx_session` on HTTPS |
| V3.4.1 HSTS >= 1 year | Proxy | Caddy `max-age=31536000` | probe | Pass | - |
| V3.4.3 CSP with `object-src 'none'`, `base-uri 'none'` | Console | nonce CSP, `object-src 'none'`, `base-uri 'self'`, `frame-ancestors 'none'` | probe / response header | Partial | Set `base-uri 'none'` |
| V3.4.4/3.4.5/3.4.6 nosniff, Referrer-Policy, frame-ancestors | Proxy/console | headers present | probe | Pass | - |
| V4.1.1 content type and charset | API | FastAPI JSON responses | probe | Pass | - |
| V4.1.3 proxy-set headers not overridable | Proxy | Caddy routes `/v1/*` only; admin API loopback-only | probe (admin, /metrics unreachable; CL.TE and duplicate CL handled) | Pass | - |
| V6.3.2 no default accounts | All | credentials minted per deployment by the seed / operator CLI | code | Pass | - |
| V6.4.1 initial secrets random and short-lived | Credentials | random credentials, `expires_in_days` <= 90 | code; probe | Pass | - |
| V7.2.1 session verified by trusted backend | Console | every request re-checks the credential via `/admin/v1/whoami` | code; e2e | Pass | - |
| V7.2.4 new token on authentication | Console | sealed cookie created on each sign-in | code | Pass | - |
| V7.4.1/7.4.2 terminated/revoked sessions unusable | Console/admin | revocation checked on every call | integration tests | Pass | - |
| V7.4.4 visible logout | Console | Sign out in top bar | e2e | Pass | - |
| V6 multi-factor, V10 OIDC | Console | not implemented | - | Fail (documented) | **Required before internet-facing administration** |
| V8.1.1 documented access rules | Admin | `governance/rbac.py`, docs/SECURITY.md | review | Pass | - |
| V8.2.1 function-level authorisation | Admin | `authorize()` on every route | probe (privilege refusals, all 403 with valid bodies) | Pass | - |
| V8.2.2 object-level authorisation (BOLA) | Admin | tenant check + forced RLS | probe (cross-tenant reads 403); rls (0 rows across tenants) | Pass | - |
| V8.3.1 enforced server-side | All | admin API and database | probe; rls | Pass | - |
| V11.4.1 approved hashes | Credentials, audit | HMAC-SHA-256 with a rotating pepper over 256-bit random secrets, constant-time comparison (`auth/keys.py`) | code | Pass | - |
| V11.5.1 CSPRNG >= 128 bits | Credentials | `secrets` module | code | Pass | - |
| V12.1.1 / V12.2.1 TLS | Edge, egress | Caddy TLS; egress refuses plain http | probe; egress tests | Pass | Local demo uses Caddy's internal CA |
| V12.2.2 publicly trusted certificates | Edge | operator-provided | - | N/A (deployment) | Configure an ACME/public certificate |
| V13.3.1 secrets out of source | Repo | `.env.example` placeholders; generated demo secrets git-ignored | gitleaks (all refs, 0 findings) | Pass | - |
| V13.4.1 VCS metadata not served | Images | `.dockerignore` | image build | Pass | - |
| V13.4.2/13.4.5 no debug, docs or metrics exposed | Gateway | `docs_url=None`, `openapi_url=None`; /metrics loopback | probe | Pass | - |
| V14.2.1 no sensitive data in URLs | API | bearer headers; bodies | code | Pass | - |
| V14.2.2 server-side caching of sensitive data | Exact cache | tenant-scoped, encrypted, opt-in (ADR-026) | integration tests | Pass | - |
| V15.1.1 remediation timeframes | Process | ADR-014 cool-down; security updates immediate | docs | Partial | Publish SLA in SECURITY.md once maintained publicly |
| V15.1.2 component inventory (SBOM) | Repo | [sbom/](../sbom/) CycloneDX 1.5 / SPDX 2.3 | files | Pass | Generate image SBOMs in CI |
| V15.2.3 no test code in production | Images | runtime image without tests; demo image separate | Dockerfiles | Pass | - |
| V16.2.1/16.3.1/16.3.2 security events logged | Admin | hash-chained audit incl. denials | probe (17 new audit records after refusals; chain verifies) | Pass | - |
| V16.2.5 no secrets/content in logs | All | ADR-012 redaction | gate (log tests) | Pass | - |
| V16.5.1 generic errors | API | error envelopes without internals | probe (no tracebacks/SQL in any response) | Pass | - |

## OWASP Top 10:2025 and API Security Top 10:2023

| ID | Status | Evidence / note |
|---|---|---|
| A01 Broken Access Control (incl. SSRF) / API1, API5, API7 | Pass | probe, rls, egress guard |
| A02 Security Misconfiguration / API8 | Partial | secure defaults verified; demo Compose publishes datastores on 127.0.0.1 for operators; console needs an access layer |
| A03 Software Supply Chain Failures | Pass | pinned lockfiles, digests and Action SHAs; audits clean; Trivy image scan: no fixable or reachable HIGH/CRITICAL (RELEASE_AUDIT §3); no signed provenance yet (see SLSA) |
| A04 Cryptographic Failures | Pass | AES-256-GCM session seal, TLS, encrypted cache |
| A05 Injection | Pass | parameterised SQL; probe |
| A06 Insecure Design | Pass | threat model in docs/SECURITY.md; ADR-013 constraints |
| A07 Authentication Failures / API2 | Partial | strong bearer credentials, revocation; no MFA/OIDC |
| A08 Software or Data Integrity Failures | Pass | signed data-only policy artefacts (ADR-018), audit hash chain |
| A09 Logging and Alerting Failures | Partial | audit and metrics present; alert rules are examples only |
| A10 Mishandling of Exceptional Conditions | Pass | fail-closed budgets and limits (M4 fault-injection evidence) |
| API3 Object Property Level Authorisation | Pass | strict Pydantic models (`extra="forbid"`) |
| API4 Unrestricted Resource Consumption | Pass | body limit, max_tokens bound, rate/concurrency limits, budgets |
| API6 Sensitive Business Flows | Pass | route activation needs a passing evaluation gate |
| API9 Improper Inventory Management | Pass | single versioned `/v1` and `/admin/v1` surface |
| API10 Unsafe Consumption of APIs | Pass | provider responses validated; guarded egress |

## OWASP Top 10 for LLM Applications 2025 and LLMSVS

| ID | Status | Note |
|---|---|---|
| LLM01 Prompt Injection | N/A (gateway) / Partial | NEXUS forwards prompts and takes no actions on model output; applications remain responsible |
| LLM02 Sensitive Information Disclosure | Pass | privacy-tier and residency routing on every egress path; no content in logs by default |
| LLM03 Supply Chain | Partial | as A03; models are not downloaded at runtime (ADR-018) |
| LLM04 Data and Model Poisoning | Pass | learned routing disabled; policy artefacts signed and data-only |
| LLM05 Improper Output Handling | Pass | console renders output as text |
| LLM06 Excessive Agency | N/A | no tools or agents |
| LLM07 System Prompt Leakage | N/A | no system prompts held by the gateway |
| LLM08 Vector and Embedding Weaknesses | Pass | embeddings offline only, tenant-scoped indices |
| LLM09 Misinformation | N/A | |
| LLM10 Unbounded Consumption | Pass | budgets, limits, max_tokens bound (probe) |
| LLMSVS V1, V5, V7, V8 | Partial | covered by the controls above; LLMSVS is a 0.1 draft, so no formal mapping is claimed |

## NIST SSDF SP 800-218

| Practice | Status | Evidence |
|---|---|---|
| PO.1 security requirements | Pass | docs/REQUIREMENTS.md, docs/SECURITY.md |
| PO.3 toolchains / PO.4 check criteria | Pass | `scripts/check.py`, CI gates |
| PO.5 secure environments | Partial | local development only; no hardened build environment yet |
| PS.1 protect code | Partial | branch protection to be configured on publication |
| PS.2 release integrity | Fail | releases not yet signed (no attestations) |
| PS.3 archive and provenance | Partial | SBOMs committed; no build provenance |
| PW.1/PW.2 design and review | Pass | ADRs in docs/DECISIONS.md; independent reviews |
| PW.4 vetted components | Pass | hash-pinned, licence-checked, cool-down |
| PW.5/PW.7/PW.8 coding, review, testing | Pass | strict mypy, ruff, 627 tests, e2e, adversarial probes |
| PW.9 secure defaults | Pass | admin loopback, fail-closed |
| RV.1-RV.3 vulnerability response | Partial | SECURITY.md reporting process; no published track record |

## OpenSSF Scorecard (expected on publication, not measured)

Pass expected: Pinned-Dependencies, Token-Permissions, Dangerous-Workflow, Security-Policy,
SAST (ruff/mypy, not CodeQL: Partial), Vulnerabilities, Binary-Artifacts, CI-Tests, License (once
chosen). Not yet: Branch-Protection, Code-Review (single maintainer), Signed-Releases,
Dependency-Update-Tool (no Dependabot/Renovate), Fuzzing (Hypothesis property tests only),
CII-Best-Practices, Maintained (new repository). **Not verified**: Scorecard cannot run before
publication.

## SLSA v1.1 Build track

Current level: **L0-L1 (Partial)**: builds are scripted and reproducible from pinned inputs, but no
provenance is generated. Reaching L2 requires building release images in GitHub Actions with
signed provenance (artifact attestations); not done before publication.

## WCAG 2.2 AA

**Partial / not certified.** Evidence: axe-core (WCAG 2.x A/AA rules) passes on every console page
in light and dark themes and on mobile (e2e); tooltips hoverable and Escape-dismissible (1.4.13), focus not obscured by the sticky bar (2.4.11), 24 px info targets (2.5.8); keyboard operation of navigation, theme switch,
charts and menus; visible focus; contrast fixes in [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md). Not done:
manual screen-reader testing (NVDA/VoiceOver) and a full manual WCAG 2.2 audit (for example 2.5.8
target size and 3.3.8 accessible authentication are reviewed by inspection only).

## OpenAPI

**Partial.** The admin API's schema is generated by FastAPI (OpenAPI 3.1) but its routes are
disabled at runtime (`docs_url=None`); the gateway's OpenAI-compatible surface follows OpenAI's
published contract and exposes no schema (`openapi_url=None`). No committed, versioned OpenAPI
document yet; remediation: export and commit `openapi/admin.json` in CI.

## OpenTelemetry

**Pass (traces, metrics).** OTLP/HTTP export via the OpenTelemetry SDK, collector in Compose,
Prometheus metrics. GenAI semantic conventions (`gen_ai.*`) are not adopted, deliberately while
they are in development; content capture is off (ADR-012).

## SPDX and CycloneDX

**Pass for source dependencies:** [sbom/](../sbom/) holds CycloneDX 1.5 (Python, from `uv.lock`;
console) and SPDX 2.3 (console). **Not done:** image SBOMs (Trivy can emit them; add to the release build).
