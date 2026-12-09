# NEXUS console

A management console for a self-hosted NEXUS gateway: overview, streaming playground, models, routing policies with gated activation, decisions and the constraint funnel, shadow policies, usage and cost, budgets and limits, reliability, tenants and projects, access, the audit trail, experiments and platform health. Design and security notes: [docs/FRONTEND_SPEC.md](../docs/FRONTEND_SPEC.md) and ADR-028.

Admin credentials never reach the browser. You sign in by pasting an admin credential once; the console server checks it, then keeps it encrypted in an HttpOnly cookie and calls the loopback admin API on your behalf. The admin API enforces every permission.

## Run the demo locally

The simplest way is the containerised platform: see [docs/DEPLOYMENT.md](../docs/DEPLOYMENT.md#the-demo-tenant). The steps below run the console from source against a gateway started with `uv`.

Nothing here calls a paid provider: every model is the local mock.

1. Start the Compose stack and migrate it (see the main README), with `NEXUS_REDIS_URL` set.
2. Start the mock provider:
   ```powershell
   uv run python -m nexus.providers.mock --port 9100
   ```
3. Start the gateway on the demo ports, with the activation gate on (the default) and, optionally, the response cache:
   ```powershell
   $env:NEXUS_GATEWAY_PORT=18080; $env:NEXUS_ADMIN_PORT=18081; uv run --env-file <env> python -m nexus.serve
   ```
4. Seed the demo tenant. This needs a clean git tree, because the evaluation runs that activate the routes refuse dirty trees:
   ```powershell
   uv run --env-file <env> python scripts/seed_demo.py
   ```
   It prints the tenant id and what it activated and refused. The tenant-admin and viewer credentials (valid 7 days) and the playground key go to `.demo/secrets.env`: owner-only, git-ignored and never printed.
5. Configure and start the console:
   ```powershell
   cd console; npm ci; Copy-Item .env.example .env.local
   ```
   Fill in `.env.local`:
   - `CONSOLE_SESSION_SECRET`: 32 random bytes, base64.
   - For the playground, `CONSOLE_PLAYGROUND_TENANT` (the demo tenant id) and `CONSOLE_PLAYGROUND_KEY` (an API key of that tenant).

   Then start it:
   ```powershell
   npm run dev
   ```
   Open http://127.0.0.1:3100 and sign in with a credential from `.demo/secrets.env`, or with an operator credential.

### What the demo shows

| Where | What to look at |
|---|---|
| Decisions, then a `cheapest` decision | The constraint funnel: `demo/premium-us` leaves at *Tenant region* (the tenant allows eu and local only). |
| Playground, data classification set to `restricted` | Public-tier models drop out at *Privacy tier*. |
| Reliability | `demo/flaky-local` always answers 503; requests recover by falling back. |
| Routing policies, then `support` | v1 and v2 went live on passing evaluation runs (the audit evidence is shown). v3, which routes everything to the failing model, was refused for regression. |
| Experiments (operator) | The three runs, each with commit, dataset fingerprint and per-arm results. |
| Budgets and limits | A tiny hard key budget stops its requests; a soft project budget is past its alert ratio; one key is limited to 5 requests a minute. |
| Shadow policies | `private-only` records what it would have chosen beside `support`, with agreement and a 95% interval. |
| Audit trail | Every change above, hash-chained; operators can re-verify the chain. |

Every page of the demo tenant carries a **Synthetic data** banner. Its numbers describe the mock. They are not benchmark results: MEASURED results live only under `benchmarks/results/`.

## Tests

```powershell
npm run typecheck; npm run lint; npm test
```

The end-to-end suite runs against a live demo stack. It reads its credentials from the environment only: `E2E_OPERATOR_TOKEN`, `E2E_TENANT_ADMIN_TOKEN`, `E2E_VIEWER_TOKEN` and `E2E_TENANT`.

```powershell
npm run e2e
```
