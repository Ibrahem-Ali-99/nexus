# NEXUS portfolio Loom walkthrough (`fix/portfolio-presentation`)

Recorded **2026-12-10**. Tenant **`3c1f44db-2deb-436d-8788-996007a8fe53`** (`demo-synthetic`). Snapshot **`capturedAt` 2026-12-10T20:21:11Z** (refreshed showcase fixtures). All UI traffic is **demonstration data from local mock providers**, not production customers.

## Public showcase (GitHub Pages)

After merge, publish via **Actions → showcase-pages → Run workflow**, then open:

**https://ibrahem-ali-99.github.io/nexus/**

Local rehearsal of the same static site:

```powershell
cd D:\Nexus\console
npm run build:showcase
npm run preview:showcase
# http://127.0.0.1:4321/nexus/login/ → Open demo workspace
```

New visitors default to **dark theme**; **light** and **system** remain in the header theme control and persist via `nx_theme`.

## Live rehearsal stack (playground streams through the gateway)

```powershell
cd D:\Nexus

docker compose -p nexus-pubdemo --env-file deploy/compose/platform.env `
  -f deploy/compose/docker-compose.yml `
  -f deploy/compose/platform.yml `
  -f deploy/compose/public-demo.yml --profile demo up -d --wait

# After seed, sync viewer/playground keys from .demo/secrets.env into platform.env, then:
docker compose -p nexus-pubdemo --env-file deploy/compose/platform.env `
  -f deploy/compose/docker-compose.yml `
  -f deploy/compose/platform.yml `
  -f deploy/compose/public-demo.yml up -d --force-recreate console --wait
```

Open **`https://localhost:31443`** (Caddy local CA). Operator credential: `seed_demo.py --operator-credential` → `.demo/secrets.env` (`DEMO_OPERATOR_CREDENTIAL`).

**If the proxy returns 502** with `lookup gateway: no such host`, recreate the **pod** (network aliases attach at create):

```powershell
docker compose -p nexus-pubdemo ... up -d --force-recreate pod proxy console gateway --wait
```

## Capture settings

- **1920×1080**, zoom 100%
- **~3–4 minutes** (table below)
- Default **dark** on first paint

## Demonstration sequence (verified records)

| Time | Show | Route / ID |
|------|------|------------|
| 0:00–0:30 | **Demo workspace** header + one info popover hover | `/login` or overview |
| 0:30–1:00 | Overview KPIs (14d) | `/t/3c1f44db-2deb-436d-8788-996007a8fe53/` |
| 1:00–1:40 | Route **`support`** — v2 live; try v3 + eval **`demo-support-v3`** → regression block | `…/routes/support/` |
| 1:40–2:20 | Decision **`02656d3d-4c28-5378-980b-b111bdad7ef3`** — region/privacy funnel; attempts: `demo/flaky-local` **circuit_open** → **`demo/private-local`** ok | `…/decisions/02656d3d-…/` |
| 2:20–2:50 | **Reliability** + **Budgets** | `…/reliability/`, `…/budgets/` |
| 2:50–3:20 | Eval run **`eval-demo-support-v3-20261209t165053z-59172b04`** (regression) | `/evaluations/eval-demo-support-v3-…/` |
| 3:20–3:45 | **Playground** route `support` (live stack only) | `…/playground/` |

Alternate cheapest pick: **`074dd32d-e47a-44e6-ac1f-5cde034964f8`** → `demo/fast-eu`. Region-only failure: **`024c01cb-5a8c-49fe-b2e0-af1bc4a13867`**.

## Screenshots

`docs/evidence/portfolio-loom/screenshots/` — regenerate:

```powershell
cd D:\Nexus\console && npm run preview:showcase
node showcase/capture-loom-screenshots.mjs
```

Includes **dark** and **light** overview captures; axe on **15 routes × 2 themes**.

## Verification (2026-12-10)

| Check | Result |
|-------|--------|
| `public_demo_probe.py` → `public-demo-probe.json` | **27/27** (after viewer token sync + mock healthy) |
| Playwright E2E (HTTPS `8443`, `nexus-e2e`, 14 passed) | Local + CI job **e2e** on PR #3 |
| GitHub Pages deploy | **`d5c437d`** — workflow **48648031405** success |
| Production smoke | https://ibrahem-ali-99.github.io/nexus/ — dark default, decision `02656d3d…` shows circuit open → ok fallback |
| `uv run --env-file deploy/compose/integration.env python scripts/check.py` | **627** tests pass |
| Showcase `build:showcase` | **223** pages |

Do not commit `platform.env`, `integration.env`, `e2e.local.env`, or `.demo/secrets.env`.