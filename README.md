# NEXUS

A self-hostable, OpenAI-compatible LLM gateway whose core is a **constraint-aware,
evaluation-gated model router**. Every request is routed only to models its tenant's policy
allows: privacy tier, data residency, allow-lists, capabilities, context window, open circuits
and hard budgets are re-checked on every attempt. Routing changes go live only on passing
evaluation evidence, and every decision is recorded with the reason each candidate was kept or
excluded.

> **Status: release candidate for self-hosted evaluation, not production-certified.** The
> gateway, governance and the management console are complete and tested. The console has no
> OIDC, MFA or SSO yet, so it must not be exposed to the public internet without an
> access-control layer in front of it ([SECURITY.md](docs/SECURITY.md)). Learned routing is
> implemented offline but **disabled**: its pre-registered acceptance gate G1 **failed**
> (MEASURED, below).

![Why this model: the constraint funnel for one routing decision](docs/evidence/screenshots/decisions/decision-funnel.png)

## Contents

- [Screenshots](#screenshots)
- [What it does](#what-it-does)
- [Architecture](#architecture)
- [Quick start: the complete platform in containers](#quick-start-the-complete-platform-in-containers)
- [Using the API](#using-the-api)
- [Features and limitations](#features-and-limitations)
- [Measured results](#measured-results)
- [Development](#development)
- [Documentation map](#documentation-map)

## Screenshots

All screenshots show the labelled synthetic demo tenant, captured from the production containers.

| Overview | Regression gate |
|---|---|
| ![Overview dashboard](docs/evidence/screenshots/overview/overview.png) | ![Evaluation run with the regression gate](docs/evidence/screenshots/evaluate/experiment-run.png) |
| **Dark theme** | **Mobile** |
| ![Overview in the dark theme](docs/evidence/screenshots/overview/overview-dark.png) | ![Overview on a phone](docs/evidence/screenshots/overview/overview-mobile.png) |

## What it does

| Capability | How |
|---|---|
| One API for many models | OpenAI-compatible `POST /v1/chat/completions` (streaming and non-streaming). Adapters: OpenAI-compatible, Anthropic Messages, Gemini `generateContent`, plus a deterministic mock. |
| Policy that never relaxes | A constraint filter (privacy tier, region, tenant and key allow-lists, capabilities, context window, prices, open circuits, budgets) applied to the route, its fallbacks, retries, shadow decisions and cache hits alike (ADR-013, property-tested). |
| Explainable routing | Versioned routes (`static`, `cheapest`, `rule`) per tenant. Each request stores a content-free decision record: every candidate, the first constraint it failed, and every attempt. The console draws it as a "constraint funnel". |
| Evaluation-gated changes | A route version can be activated only with a registered, clean-tree evaluation run bound to that exact version that does not regress against the live one (ADR-025). |
| Shadow policies | A candidate policy decides beside the live route on a sample of requests, never serves or calls a provider, and reports agreement and a predicted cost change. |
| Reliability | Retries before the first byte, constraint-preserving fallback, circuit breakers, timeouts, drain on shutdown. |
| Spend control | Hard and soft monthly budgets per tenant, project and key, with per-attempt worst-case reservations; rate and concurrency limits. |
| Multi-tenant governance | Forced row-level security on every tenant table; operator, tenant admin and viewer roles with expiring credentials; a hash-chained audit trail. |
| Exact response cache | Optional, per-tenant HMAC keys and AES-GCM encryption, constraints re-checked on every hit (ADR-026). |
| Management console | Next.js console for all of the above; admin credentials never reach the browser (ADR-028). |

## Architecture

```mermaid
flowchart LR
    client([Client / OpenAI SDK]) -->|HTTPS /v1/*| proxy[Caddy reverse proxy<br/>TLS, loopback by default]
    browser([Operator browser]) -->|HTTPS| proxy

    subgraph pod [Shared network namespace]
        gateway[Gateway<br/>data plane :8080]
        admin[Admin API + /metrics<br/>127.0.0.1:8081 only]
        console[Console<br/>Next.js :3100]
        prom[Prometheus]
        mock[Mock provider<br/>demo profile]
    end

    proxy -->|/v1/*| gateway
    proxy -->|everything else| console
    console -->|user's credential, loopback| admin
    prom -->|loopback scrape| admin

    gateway --> pgb[(PgBouncer)] --> pg[(Postgres<br/>forced RLS)]
    admin -->|nexus_admin role| pg
    gateway --> valkey[(Valkey<br/>limits, cache, invalidation)]
    gateway -->|egress permit per attempt| providers([Model providers / mock])
    grafana[Grafana] --> prom
```

Inside the gateway, every attempt passes the same pipeline:

```mermaid
flowchart LR
    req[Request] --> auth[API key + tenant policy] --> cls[Classification floor] --> route[Route version]
    route --> filter{Constraint filter<br/>tier, region, allow-lists,<br/>capabilities, context, price,<br/>circuit, budget}
    filter -->|eligible, ranked| attempt[Reserve budget<br/>egress permit<br/>call provider]
    filter -->|nothing eligible| refuse[Fail closed]
    attempt -->|retryable failure| filter
    attempt --> settle[Settle usage<br/>decision record<br/>metrics]
```

`nexus.routing` is I/O-free and shared by the gateway and the offline evaluation tools, so a
stored decision can be replayed and re-derived exactly. The module boundaries, data model and
failure handling are described in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quick start: the complete platform in containers

Needs Docker with Compose v2.24 or later. Nothing here calls a paid provider: the demo uses the
local mock. Full guide: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

```sh
git clone <this repository> nexus && cd nexus
cp deploy/compose/platform.env.example deploy/compose/platform.env   # replace every CHANGE_ME
COMPOSE="docker compose --env-file deploy/compose/platform.env -f deploy/compose/docker-compose.yml -f deploy/compose/platform.yml"

$COMPOSE --profile demo up -d --build --wait           # migrations, gateway, console, proxy, mock
mkdir -p .demo
$COMPOSE --profile seed run --rm seed                  # the synthetic demo tenant (once)
# Linux: prefix the line above with NEXUS_SEED_USER="$(id -u):$(id -g)" so it can write .demo/
grep -E '^CONSOLE_PLAYGROUND_(KEY|TENANT)=' .demo/secrets.env >> deploy/compose/platform.env
$COMPOSE --profile demo up -d --wait console           # enable the playground
```

Open <https://localhost:8443>. The certificate comes from Caddy's local CA. Sign in with
`DEMO_TENANT_ADMIN_CREDENTIAL` or `DEMO_VIEWER_CREDENTIAL` from `.demo/secrets.env`. That file
is owner-only and git-ignored; the seed never prints credentials. A walkthrough of the demo
scenarios is in [console/README.md](console/README.md#what-the-demo-shows).

Everything in the demo tenant (`demo-synthetic`) is **synthetic**: its traffic and evaluation
runs come from the mock provider, and every console page for it says so. None of it is a
benchmark result. The seed also generates a labelled multi-day history
([scripts/seed_history.py](scripts/seed_history.py)) by resampling the tenant's own recorded
requests and decisions across the previous 27 days, so the dashboard has days to show. It writes
as the serving role under row-level security, settles spend through the real budget ledger, marks
every row `trace_id = 'synthetic-history'`, and refuses any tenant not named `demo`/`demo-…`.
The console's visual language is described in [docs/DESIGN_SYSTEM.md](docs/DESIGN_SYSTEM.md).

## Using the API

Clients call the gateway exactly like the OpenAI API, with a NEXUS API key (`nx_…`).

```sh
curl https://localhost:8443/v1/chat/completions \
  -H "authorization: Bearer $NEXUS_API_KEY" -H "content-type: application/json" \
  -d '{"model": "support", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 64}' -i
```

`model` is a concrete alias (`demo/fast-eu`) or a tenant route (`support`). The response
carries coarse routing headers; the full reasons are in the decision record:

```
x-nexus-request-id: 19e4f1cc-1ffa-41f6-a1ba-27fb352179e5
x-nexus-model: demo/fast-eu
x-nexus-route-reason: cheapest
x-nexus-policy-version: support@v2
```

With the OpenAI Python SDK, streaming, and a per-request data classification. A classification
can only tighten the key's floor, never loosen it:

```python
from openai import OpenAI

client = OpenAI(base_url="https://localhost:8443/v1", api_key=NEXUS_API_KEY)
stream = client.chat.completions.create(
    model="support",
    messages=[{"role": "user", "content": "Summarise the refund policy."}],
    max_tokens=128,
    stream=True,
    stream_options={"include_usage": True},
    extra_body={"nexus": {"classification": "restricted"}},  # public-tier models drop out
)
for chunk in stream:
    if chunk.choices:  # the final chunk carries only usage
        print(chunk.choices[0].delta.content or "", end="")
```

(For Caddy's local CA, trust its root certificate or pass an `httpx` client with your CA bundle.)

The **admin API** (`/admin/v1/…`) is reachable only on the gateway's loopback: through the
console, or from inside the stack. For example, to look up why a request went where it did:

```sh
$COMPOSE exec gateway python -c "import httpx,os; print(httpx.get(
  'http://127.0.0.1:8081/admin/v1/tenants/<tenant-id>/decisions/<request-id>',
  headers={'authorization': 'Bearer ' + os.environ['NEXUS_ADMIN_TOKEN']}).json())"
```

Common admin calls, all audited:

| Call | Purpose |
|---|---|
| `POST /admin/v1/tenants/{t}/keys` `{"project_id": …}` | Issue an API key; the secret is returned once |
| `POST /admin/v1/tenants/{t}/routes` `{"name": "support", "definition": {"strategy": "cheapest", "candidates": […]}}` | Create a route version |
| `POST /admin/v1/tenants/{t}/routes/{name}/activate` `{"version": 2, "evaluation_run_id": …}` | Activate it on evaluation evidence; 409 if the gate refuses |
| `PUT /admin/v1/tenants/{t}/budget` `{"limit_usd": "2.00", "mode": "hard"}` | Monthly budget |
| `GET /admin/v1/tenants/{t}/decisions?limit=50` | Recent decision records |
| `POST /admin/v1/credentials` `{"role": "viewer", "tenant_id": …, "name": "…"}` | Issue an expiring console credential |

## Features and limitations

| Area | Available | Not available / limits |
|---|---|---|
| API surface | Chat completions, streaming, usage in streams | No embeddings, images, audio or Responses API endpoints |
| Providers | OpenAI-compatible, Anthropic, Gemini, mock | No provider tested live in CI (tests use the mock and recorded fixtures) |
| Routing | `static`, `cheapest`, `rule`; fallback; replayable decisions | **Learned routing disabled** (G1 FAIL); no latency-aware or quality-aware online routing |
| Evaluation | Offline experiments, regression gate on activation, shadow policies | Shadow cost changes are PREDICTED from list prices, not realised |
| Governance | RLS tenancy, roles, expiring credentials, audit hash chain, retention and purge | No OIDC/MFA/SSO; audit chain not anchored externally; no crypto-shredding |
| Console | 16 modules, light and dark, mobile layout, WCAG 2.2 AA checks (axe) | Signing out does not revoke the credential; playground uses one demo key |
| Deployment | Containers, Compose, HTTPS proxy, health checks, CI, backup drill | Single host only; no Helm/Kubernetes manifests; no HA Postgres or off-host backups |
| Performance | MEASURED on one Windows development host (below) | No production-scale or multi-host measurements |

## Measured results

Every number in this repository is labelled **TARGET** or **MEASURED**. Measured numbers link to
an artefact under [benchmarks/results/](benchmarks/results/) with the git commit, data hash, seed
and hardware.

| Result | Value | Evidence |
|---|---|---|
| Learned routing, suite 1 (LLMRouterBench; older models, method validation) | At α = 0.95 the certified kNN router cost $0.0180/item less than the certified non-routing convex hull, 95 % CI [$0.0103, $0.0310]. Pooled quality hides large per-benchmark losses (HLE quality retention 0.44). | [m2 run](benchmarks/results/m2-impute_median-20261207T165811Z-ce57f907/) |
| Learned routing, suite 2 (AutoBench ARB 2026-10, CC-BY-4.0) | No saving over the hull: Δ = −$0.00002/item, 95 % CI [−$0.00154, $0.00011]. **Gate G1: FAIL.** Under per-family quality floors the router certifies nothing but the reference model on suite 1. | [m2b run](benchmarks/results/m2b-20261207T184749Z-a6f77ec3/), [benchmarks/README.md](benchmarks/README.md#results) |
| Gateway overhead (mock upstream, 4 pinned CPUs) | Non-streaming p50 1.38 ms / p99 1.85 ms at concurrency 1 (TARGET ≤ 5 / ≤ 20 ms); 711 RPS at concurrency 64 with 0 errors (TARGET ≥ 300); 500/500 concurrent streams | [m1 overhead](benchmarks/results/m1-overhead-20261208T092337Z-b528b6b0/), [protocol](benchmarks/protocols/m1_overhead.md) |
| Streaming relay before/after | Large-stream overhead p50 at concurrency 1: 10.24 → 1.84 ms (Δ −8.40 ms, 95 % CI [−8.50, −8.29]); at concurrency 16: 193.98 → 47.94 ms; no cell regressed | [baseline](benchmarks/results/m1h-streaming-20261208T120537Z-9dea5275/), [candidate](benchmarks/results/m1h-streaming-20261208T123434Z-9dea5275/) |
| Overhead with governance on | Ungoverned tenants p50 1.31 ms (meets NF-1); tenants with a budget and limits p50 6.83 ms (**misses** NF-1) | [m4 overhead](benchmarks/results/m4-overhead-20261208T143356Z-7df083c9/), [protocol](benchmarks/protocols/m4_overhead.md) |
| Fault injection | 200/200 requests served during a provider outage; a 60-request hard-budget race stayed within its limit with no reservation left | [m4 fault injection](benchmarks/results/m4-fault-injection-20261208T141034Z/) |
| Regression gate on recorded data | Against `static-gpt-5`, the `cheapest-3` route cost ratio 0.026 but lost 0.163 quality (95 % CI −0.182 to −0.144): **regression**, so it could not be activated | [e2 route policies](benchmarks/results/eval-e2-route-policies-20261208t193830z-12e8f10e/report.md) |
| Backup and restore | Restored copy of the containerised database matched row counts, migrations, forced RLS, policies and the audit hash chain | [drill](benchmarks/results/backup-restore-drill-20261209T100856Z-7bd2b6d7/drill.json) |

Not claimed: that routing saves money in general, that the gateway performs at production
scale, or that any number above holds on other hardware or models.

## Development

```sh
uv sync --locked                                   # Python 3.12 environment from the hash-pinned lockfile
uv run python scripts/check.py                     # format, lint, strict types, import contracts, tests, audit
cd console && npm ci && npm run typecheck && npm run lint && npm test && npm run build
```

Integration and tenant-isolation suites run when `NEXUS_DATABASE_URL`, `NEXUS_OWNER_DATABASE_URL`
and `NEXUS_REDIS_URL` point at the infrastructure stack (`deploy/compose/docker-compose.yml`). The
console's Playwright suite runs against a live stack ([console/README.md](console/README.md#tests)).
CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs all of these, including the full
platform from an empty database. Offline experiments are in [benchmarks/README.md](benchmarks/README.md).

| Path | Contents |
|---|---|
| `src/nexus/api/` | Gateway and admin API (FastAPI) |
| `src/nexus/pipeline/` | Request pipeline: auth, routing, attempts, streaming, settlement |
| `src/nexus/routing/` | I/O-free constraint filter and strategies, shared with offline replay |
| `src/nexus/policy/`, `metering/`, `resilience/`, `governance/`, `cache/` | Routes, budgets and limits, breakers and retries, roles and audit, exact cache |
| `src/nexus/providers/` | Provider adapters and the mock |
| `src/nexus/evaluation/` | Offline experiments, the regression gate, M2 routing lab |
| `console/` | Management console (Next.js) |
| `deploy/` | Dockerfiles, Compose stack, reverse proxy, Grafana dashboards, registry seed |
| `benchmarks/` | Protocols and committed MEASURED artefacts |
| `docs/evidence/screenshots/` | Console screenshots by module, from the production containers |

## Documentation map

| Document | Read for |
|---|---|
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Containers, configuration, TLS, access control |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Runbooks and troubleshooting |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Modules, data model, request pipeline, failure handling |
| [docs/SECURITY.md](docs/SECURITY.md) | Threat model, tenancy, secrets, known limitations |
| [docs/ROUTING_ENGINE_DESIGN.md](docs/ROUTING_ENGINE_DESIGN.md) | Constraint filter, strategies, learned-routing research |
| [docs/EVALUATION_STRATEGY.md](docs/EVALUATION_STRATEGY.md) | How results are produced and reported |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Architecture decision records |
| [docs/FRONTEND_SPEC.md](docs/FRONTEND_SPEC.md) | Console design system and information architecture |
| [docs/CASE_STUDY.md](docs/CASE_STUDY.md) | Technical case study (draft) |
| [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) | A 90-second product demonstration |
| [docs/IMPLEMENTATION_ROADMAP.md](docs/IMPLEMENTATION_ROADMAP.md) | Milestones and what is authorised |

Licence: [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE); decision `U-06` in [docs/DECISIONS.md](docs/DECISIONS.md)).
Third-party attributions: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Security reports:
[SECURITY.md](SECURITY.md). Contributing: [CONTRIBUTING.md](CONTRIBUTING.md). Changes:
[CHANGELOG.md](CHANGELOG.md). Release audit and standards self-assessment:
[docs/RELEASE_AUDIT.md](docs/RELEASE_AUDIT.md), [docs/STANDARDS_ASSESSMENT.md](docs/STANDARDS_ASSESSMENT.md);
SBOMs: [sbom/](sbom/).
