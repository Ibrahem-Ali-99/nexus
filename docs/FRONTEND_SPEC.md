# NEXUS Console — Frontend Specification

Status: draft for implementation (2026-12-09). Scope: Part C of the backend-completion authorisation. Nothing here is a production certification.

## 1. Purpose and audience

The console is the operator and tenant-admin interface to a self-hosted NEXUS gateway. Its users are platform engineers (operator role), tenant administrators and read-only viewers (RBAC roles from ADR-023). Its main job is to answer: **where did this request go, why, and what did it cost, and who changed the policy that decided it?**

## 2. What comparable consoles do, and where NEXUS differs

Patterns from public documentation of Portkey, LiteLLM, Langfuse and Vercel AI Gateway, used as patterns only:

| Adopt | Source pattern |
|---|---|
| Filters, time range and selected record in the URL | Vercel logs |
| Detail drawer over a list; full page only for deep records | Portkey, LiteLLM, Vercel |
| One card per provider attempt in a request's detail | Vercel routing cards |
| Group-by summary tables with a fixed metric set | Portkey summary, Vercel requests |
| Content off by default; metrics-only detail with the reason shown | Portkey Do-Not-Track, LiteLLM |
| Immutable versions and an explicit active pointer | Langfuse prompt labels |
| "—" for unreported values, never 0 | general |

Gaps the documented consoles leave, and which NEXUS can fill because the backend already records them:

1. **Why a model was chosen.** NEXUS stores the eligible set and which constraint removed each candidate (decision records, ADR-013). The console's signature view is the *constraint funnel*.
2. **Evaluation evidence bound to activation** (ADR-025): show the run, fingerprints and verdict that allowed a version to go live.
3. **Tamper-evident audit**: the audit chain has a verify endpoint; the console shows the chain's verification result, not just a log.
4. **Visible data freshness and retention**, including for synthetic data.

## 3. Information architecture

Primary navigation is grouped by the question a user is asking. A tenant selector scopes every tenant page; operators see all tenants, others only their own.

| Group | Module | Route | Backend source |
|---|---|---|---|
| Overview | 1 Executive overview | `/` | usage (day, model), decisions, budget, readyz |
| Try | 2 Playground (streaming) | `/playground` | gateway `/v1/chat/completions` via BFF, demo key held server side |
| Route | 3 Providers and models | `/models` | `GET /admin/v1/tenants/{t}/models` (new, read-only) |
| | 4 Routing policy studio | `/routes` | routes create/get/activate/deactivate |
| | 5 Decisions and replay | `/decisions` | decisions list/get |
| | 11 Shadow policies | `/shadow` | shadow list/report/state |
| Spend | 6 Usage and cost | `/usage` | usage grouped by day/model/project/key |
| | 7 Budgets and limits | `/budgets` | budget get/put, limits put |
| Operate | 8 Reliability | `/reliability` | decision attempts, Prometheus link (Grafana dashboards OB-2) |
| | 15 Platform health and config | `/platform` | readyz, `/admin/v1/config` |
| Evaluate | 9 Experiments | `/evaluations` | eval runs list/get/compare |
| | 10 Regression gate and activation | `/routes/[name]` gate panel | eval run + route activation (ADR-025) |
| Govern | 12 Tenants and projects | `/tenants` | tenants, projects |
| | 13 Credentials and keys | `/access` | credentials, API keys |
| | 14 Audit trail | `/audit` | audit list + verify |

Rules:
- A page whose backend is not configured (503 "not configured") shows that state and the setting that enables it, never an empty chart.
- Permission is enforced by the admin API. The console hides actions the role lacks, but a 403 from the API is still handled and shown.

## 4. Security architecture (BFF)

- The browser never receives an admin credential, provider key, API key or pepper. The Next.js server holds a **session**: the user signs in by pasting an admin credential once; the server validates it with `/admin/v1/whoami`, then stores it encrypted (AES-256-GCM, key from `CONSOLE_SESSION_SECRET`) in an `HttpOnly; Secure; SameSite=Strict` cookie with an 8-hour lifetime. Nothing is put in `localStorage` or client JS.
- All admin calls go through server route handlers / server components to the loopback admin API (`NEXUS_ADMIN_URL`). The BFF forwards only an allow-list of paths and methods.
- Mutations are POST route handlers that check `Origin` against the console origin (CSRF) in addition to SameSite.
- The playground uses a demo API key stored server side (`CONSOLE_PLAYGROUND_KEY`) and only targets the demo tenant; responses are streamed through.
- CSP: `default-src 'self'`; no third-party scripts; fonts self-hosted at build.
- Prompt and response content is never rendered unless the gateway stored it (it does not by default, ADR-012).

## 5. Visual identity

**Concept: "the switchyard".** A gateway is a set of tracks and switches. The interface is calm, technical and legible, like a signal box diagram: quiet surfaces, precise rules, and colour reserved for state.

### Colour tokens

| Token | Light | Dark | Role |
|---|---|---|---|
| `paper` | `#F3F5F4` | `#0E1417` | page background (cool mineral grey, not cream) |
| `sheet` | `#FFFFFF` | `#151D21` | panels |
| `ink` | `#16232B` | `#E3EAEC` | text |
| `graphite` | `#56656D` | `#93A3AA` | secondary text, axes |
| `rule` | `#D5DDDF` | `#26333A` | borders |
| `signal` | `#1F5FAD` | `#7AAEF0` | primary action, selected route (signal blue) |
| `pass` | `#16794F` | `#4FC28A` | healthy, passed, allowed |
| `hold` | `#9A5B00` | `#E3A646` | degraded, inconclusive, near budget |
| `stop` | `#B3261E` | `#F2867E` | failed, denied, regression |
| `synthetic` | `#6B4FA0` | `#B9A2E6` | marks demo or synthetic data, only that |

All text/background pairs meet WCAG 2.2 AA (4.5:1 body text, 3:1 large text and UI). State is never shown by colour alone: every state carries a word and a shape (●, ▲, ■).

### Typography

- **Instrument Sans** (UI and headings): narrow-ish, technical, tabular numerals via `font-variant-numeric: tabular-nums` in tables.
- **IBM Plex Mono** only for identifiers that are copied: request IDs, hashes, fingerprints, aliases.
- Scale (1.2 ratio, 14 px base for a dense console): 12 / 14 / 16 / 19 / 23 / 28. Headings in sentence case, weight 600; no all-caps labels.

### Layout

```
┌──────────┬──────────────────────────────────────────────────────┐
│ NEXUS    │ Tenant ▾  · page title           time range  theme  │
│          ├──────────────────────────────────────────────────────┤
│ Overview │ filter bar (URL-backed)                              │
│ Try      │ ┌───────────────────────────────┬──────────────────┐ │
│ Route    │ │ dense table / chart            │ detail drawer    │ │
│ Spend    │ │                                │ (resizable)      │ │
│ Operate  │ │                                │                  │ │
│ Evaluate │ └───────────────────────────────┴──────────────────┘ │
│ Govern   │                                                      │
└──────────┴──────────────────────────────────────────────────────┘
```

Left-aligned throughout. Panels are separated by 1 px rules, not shadows; radius 6 px for controls, 2 px for data cells, none for the page frame. Sidebar collapses to a top bar under 900 px; tables scroll horizontally with a sticky first column on mobile.

### Signature element: the constraint funnel

In a decision's detail, candidates are drawn as tracks entering a sequence of switches (privacy tier, region, allow-list, capabilities, context window, circuit, budget). Each excluded candidate leaves the track at the switch that removed it, labelled with the reason; the survivors are ranked, and the chosen one is drawn in `signal`. This is the only illustrative element in the product. Everything else is plain tables and charts.

### Motion

Only in response to actions: drawer opens (120 ms), streaming tokens appear in the playground, toasts. `prefers-reduced-motion` disables transitions.

## 6. Data honesty

- Every figure comes from an API response at render time. There are no hard-coded numbers in the UI.
- The demo tenant is named `demo — synthetic data` and a persistent `synthetic` badge is shown on every page scoped to it.
- MEASURED benchmark results (M2/M2b/M1 overhead) are only cited as links to `benchmarks/results/<run-id>/` with their run ID; they are never mixed into demo charts.
- Estimated usage (`usage_estimated`) is marked as such in tables.

## 7. Technology

| Choice | Version | Why |
|---|---|---|
| Next.js (App Router) | 16.4.6 | latest stable outside the 7-day cool-down (16.5.x released 2026-12-02/07) |
| React | 19.3.1 | required by Next 16 |
| TypeScript | strict | |
| Tailwind CSS | 4.3.5 | tokens as CSS variables with `@theme` |
| Native elements | | the current controls (select, table, form) need no component library; React Aria stays the choice if dialogs or comboboxes are added |
| Charts | own SVG | single-series columns with hover titles and table equivalents; no chart dependency |
| ESLint + eslint-config-next | 10.16.0 / 16.4.6 | lint |
| Vitest + Testing Library | 5.1.2 | unit |
| Playwright + axe-core | 1.65.2 / 4.14.1 | end-to-end and accessibility |

No analytics, no telemetry, no external fonts or CDNs at runtime.

## 8. Implementation plan

1. Narrow backend additions: read-only `GET /admin/v1/tenants/{t}/models` (eligible deployments with tier, region, capabilities, prices), `GET .../limits`. Each gets permission checks and tests.
2. Console scaffold: tokens, shell, session/BFF, error and permission states.
3. Vertical slice: sign-in → overview → decisions list → decision detail with constraint funnel.
4. Remaining modules, in order: usage, budgets, routes + gate, evaluations, shadow, playground, tenants/projects, access, audit, platform, reliability, models.
5. Demo tenant seed script (`scripts/seed_demo.py`): idempotent, uses the admin API and the mock provider only.
6. Tests: unit (formatters, BFF allow-list, session crypto), Playwright (sign-in, role-scoped navigation, tenant isolation through the UI, gate rejection, axe on every page, light/dark, mobile viewport).
