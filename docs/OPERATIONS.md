# NEXUS operations

Runbooks for the containerised platform ([DEPLOYMENT.md](DEPLOYMENT.md)). All commands assume:

```sh
COMPOSE="docker compose --env-file deploy/compose/platform.env -f deploy/compose/docker-compose.yml -f deploy/compose/platform.yml"
```

## Health at a glance

| Check | Command | Healthy |
|---|---|---|
| Services | `$COMPOSE ps` | All `healthy` (pgbouncer and mock have no health check: `running`); `migrate` exited 0 |
| Gateway readiness | `$COMPOSE exec gateway python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8081/readyz').status)"` | `200`. Checks the database and the shared limiter; false while draining |
| Through the proxy | `curl -k -o /dev/null -w '%{http_code}' https://localhost:8443/login` | `200` |
| Metrics | Prometheus targets at <http://127.0.0.1:9090/targets> | `nexus-gateway` and `otel-collector` up |
| Dashboards | Grafana at <http://127.0.0.1:3000> (admin / `GRAFANA_ADMIN_PASSWORD`) | NEXUS dashboards load |
| Console | Platform health page (operator) | Ready; configuration fingerprint equal across replicas |
| Audit chain | Console → Audit trail → Verify (operator) | Intact |

## Routine operations

**Start, stop, restart.**

```sh
$COMPOSE up -d --wait          # start or apply configuration changes
$COMPOSE restart gateway       # drains in-flight requests for up to 30 s first
$COMPOSE stop                  # keep data
$COMPOSE down                  # remove containers, keep volumes
```

The gateway, console, Prometheus and mock can each restart on their own. If the `pod` service is
recreated (after `down`, or after rebuilding the gateway image, which `pod` also runs), recreate
its members too: `$COMPOSE --profile demo up -d --force-recreate gateway console prometheus mock`
(drop `mock` and the profile outside the demo). Otherwise a member keeps the old network
namespace and, for example, the gateway answers 503 `unavailable` because the mock is unreachable.

**Monthly partition maintenance** (usage and decision partitions ahead, and those past retention
dropped). Schedule it daily; it is idempotent:

```sh
$COMPOSE run --rm --no-deps migrate python -m nexus.store.maintain
```

**Backup and restore.** A logical backup of the whole database:

```sh
$COMPOSE exec -T postgres pg_dump -U nexus_owner -d nexus -Fc > nexus-$(date +%Y%m%d).dump
```

Restore into an empty database of a stack with the same roles (run `migrate` first so the roles
exist):

```sh
$COMPOSE stop gateway console
$COMPOSE exec -T postgres pg_restore -U nexus_owner -d nexus --clean --if-exists < nexus-YYYYMMDD.dump
$COMPOSE up -d --wait
```

The in-place restore above has not been drilled; rehearse it on a copy first. The restore drill `scripts/backup_restore_drill.py` restores into a scratch database and verifies
row counts, migrations, forced RLS, policies and the audit hash chain. Last run on the containerised
stack: [evidence](../benchmarks/results/backup-restore-drill-20261209T100856Z-7bd2b6d7/drill.json).
Run it after every upgrade (it needs the repository, `uv`, and the owner URL on the published
Postgres port):

```sh
NEXUS_OWNER_DATABASE_URL=postgresql://nexus_owner:<password>@127.0.0.1:5432/nexus \
  uv run python scripts/backup_restore_drill.py --container <project>-postgres-1
```

Not covered: off-host copies, encryption at rest of dump files, WAL archiving and point-in-time
recovery. Add them before relying on the platform.

**Rotating secrets.**

| Secret | Procedure | Impact |
|---|---|---|
| API key pepper | Add version `n+1` to `NEXUS_KEY_PEPPERS`, set `NEXUS_KEY_PEPPER_CURRENT=n+1`, `up -d`. Old keys keep working; rotate keys, then remove the old version | None if done in that order |
| An API key | Console → Access → Revoke, or `POST /admin/v1/tenants/{t}/keys/{id}/rotate` | Propagates to every replica over Valkey; the grace period is `NEXUS_KEY_ROTATION_GRACE_SECONDS` |
| An admin credential | Console → Access → Revoke | Immediate; the console session ends on its next request |
| `CONSOLE_SESSION_SECRET` | Change it, `up -d console` | Everyone signs in again |
| `NEXUS_ADMIN_TOKEN` | Change it, `up -d gateway` | Break-glass only; named credentials are unaffected |
| `NEXUS_CACHE_KEY` | Change it, `up -d gateway` | The cache is effectively emptied |
| Database passwords | `ALTER ROLE … PASSWORD …` as owner, update `platform.env`, `up -d` | A brief restart of the gateway and pooler |

**Tenant changes.** Suspending a tenant stops its keys within the auth-cache interval (10 s by
default). Deleting a tenant purges its data after `NEXUS_TENANT_PURGE_GRACE_DAYS`. Both are audited.

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| `migrate` exits non-zero | Wrong `POSTGRES_PASSWORD`, or a password with URL-unsafe characters | `$COMPOSE logs migrate`; use hex passwords |
| `gateway` never healthy | Database or Valkey unreachable, bad `NEXUS_KEY_PEPPERS` JSON, or a production-mode refusal | `$COMPOSE logs gateway`. The settings error names the variable |
| Proxy answers 502 | The console or gateway is down, or left in a stale network namespace after the `pod` was recreated | `$COMPOSE ps`; `$COMPOSE up -d --force-recreate gateway console prometheus` |
| TLS handshake fails on `https://127.0.0.1` | The client sends no SNI and `NEXUS_DEFAULT_SNI` is not one of the site names | Use `https://localhost:8443` or set `NEXUS_DEFAULT_SNI` |
| Browser warns about the certificate | Caddy's local CA is not trusted | Trust `root.crt` ([DEPLOYMENT.md](DEPLOYMENT.md#tls)) or use a real certificate |
| Console sign-in says "not accepted" | Wrong, expired or revoked credential | Issue a new one ([DEPLOYMENT.md](DEPLOYMENT.md#install), step 4) |
| A console page says "Could not load … (403)" | The credential's role or tenant does not allow it | Expected for viewers and other tenants; sign in with the right role |
| A console page says "This page could not be shown" | An unexpected server error | `$COMPOSE logs console` and search for the reference shown |
| Playground: "not configured" or "synthetic demo tenants only" | `CONSOLE_PLAYGROUND_*` unset, or set to a non-demo tenant | By design; see the demo steps in DEPLOYMENT.md |
| Requests get 429 `rate_limit_exceeded` | Tenant or key rate/concurrency limit | Console → Budgets and limits |
| Requests get 429 `rate_limited` (with `retry-after`) | The upstream provider rate-limited every eligible attempt | Check the provider's quota; Reliability page |
| Requests get 429 `insufficient_quota` / `budget_exceeded` (no `retry-after`) | A hard budget has no headroom this UTC month | Raise the budget or wait for the next month |
| Requests get 422 "no eligible model" | The constraint filter excluded every candidate | Open the decision (console → Decisions): the funnel shows which constraint |
| Route activation refused (409) | The evaluation gate: no run, a stale or dirty run, or a regression | The refusal names the reason; run the experiment for that exact version |
| Seed fails "dirty tree" | Uncommitted changes in the checkout | Commit or stash; the runner refuses dirty trees by design |
| Seed cannot write `.demo/` (Linux) | Container user differs from the checkout's owner | `NEXUS_SEED_USER="$(id -u):$(id -g)"` |
| Docker: "all predefined address pools have been fully subnetted" | Too many Docker networks on the host | Remove unused networks, or give the project a subnet in an override file |

## Logs and data handling

Logs and traces never contain prompts or responses unless a tenant opted in (ADR-012), and never
contain secrets. Decision records and the audit trail are content-free. Retention: usage
`NEXUS_USAGE_RETENTION_MONTHS` (13), audit `NEXUS_AUDIT_RETENTION_DAYS` (400), reservations
`NEXUS_RESERVATION_RETENTION_DAYS` (90).
