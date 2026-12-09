# Deploying NEXUS

This guide runs the complete platform on one host with Docker Compose. It is meant for
self-hosted evaluation and internal use. NEXUS is **not production-certified**: read
[Before exposing it to anyone else](#before-exposing-it-to-anyone-else) first.

## What runs

`deploy/compose/docker-compose.yml` is the infrastructure. `deploy/compose/platform.yml` adds
the application. Always use them together.

| Service | Image | Role |
|---|---|---|
| `postgres` | pgvector/pgvector pg17 (digest-pinned) | Data. Forced row-level security on every tenant table |
| `pgbouncer` | edoburu/pgbouncer 1.26 | Transaction pooler; the gateway connects as `nexus_app` |
| `valkey` | valkey 8.1 | Rate limits, cache, cross-replica invalidation |
| `migrate` | `nexus-gateway` | One-shot: migrations, database roles, registry seed |
| `pod` | `nexus-gateway` | Holds the shared network namespace (does nothing else) |
| `gateway` | `nexus-gateway` | Data plane on :8080; admin API and `/metrics` on 127.0.0.1:8081 |
| `console` | `nexus-console` | Management console on :3100 |
| `proxy` | caddy 2.10 | HTTPS entry point: `/v1/*` to the gateway, everything else to the console |
| `prometheus`, `grafana`, `otel-collector` | digest-pinned | Metrics, dashboards (`deploy/compose/grafana`), traces |
| `mock` (profile `demo`) | `nexus-gateway` | Deterministic mock provider on loopback |
| `seed` (profile `seed`) | `nexus-gateway-demo` | Builds the synthetic demo tenant once, with a labelled 27-day generated history |

**Network design.** The admin API binds 127.0.0.1 only (ADR-023). The gateway, console,
Prometheus and mock share one network namespace, so they reach the admin API on loopback and
nothing else can. The proxy routes only `/v1/*` and the console, and never forwards `/admin`
or `/metrics`. Every published port binds to the host's loopback by default.

What *is* reachable from other containers on the Compose network (and so must be trusted):
the console on `gateway:3100` (plain HTTP, without the proxy's TLS; it still needs a credential),
the data plane on `gateway:8080`, and Prometheus on `prometheus:9090` (unauthenticated, and on the
host's 127.0.0.1:9090), which exposes the gateway's scraped metrics: counts, latencies and
labels such as tenant and deployment ids, never content or secrets. Keep the host single-purpose
or firewall these. The `seed` container mounts the repository, including `platform.env`, and is
for demo hosts only.

**Images.** Both images run as non-root users on digest-pinned bases. The gateway image is built
from the hash-pinned `uv.lock`. The console image is the Next.js standalone server. Build them
with `--build` on `up`, or explicitly:

```sh
docker build -f deploy/gateway/Dockerfile -t nexus-gateway:local .
docker build -f deploy/gateway/Dockerfile --target demo -t nexus-gateway-demo:local .
docker build -f deploy/console/Dockerfile -t nexus-console:local .
```

## Install

Prerequisites: Docker Engine with Compose v2.24 or later, about 3 GB of disk for images, and
free host ports 8443, 5432, 6432, 6379, 9090, 3000, 4317 and 4318. Each port can be overridden.

1. **Configure.** Copy the template, then replace every `CHANGE_ME`. The template shows how to
   generate each value.
   ```sh
   cp deploy/compose/platform.env.example deploy/compose/platform.env
   chmod 600 deploy/compose/platform.env
   ```
2. **Start.** Migrations run first and must succeed; then the gateway (healthy once `/readyz`
   passes), the console, and the proxy start in order:
   ```sh
   COMPOSE="docker compose --env-file deploy/compose/platform.env -f deploy/compose/docker-compose.yml -f deploy/compose/platform.yml"
   $COMPOSE up -d --build --wait            # add --profile demo for the mock provider
   ```
3. **Verify.**
   ```sh
   $COMPOSE ps                                       # every service healthy; migrate exited 0
   curl -k -o /dev/null -w '%{http_code}\n' https://localhost:8443/login               # 200
   curl -k -o /dev/null -w '%{http_code}\n' -X POST https://localhost:8443/v1/chat/completions  # 401 without a key
   curl -k -o /dev/null -w '%{http_code}\n' https://localhost:8443/admin/v1/whoami    # 404: never routed
   ```
4. **First operator credential.** `NEXUS_ADMIN_TOKEN` is a break-glass token. Use it once to
   issue a named, expiring operator credential for the console, then keep the token offline.
   ```sh
   $COMPOSE exec gateway python -c "import httpx,os; r=httpx.post('http://127.0.0.1:8081/admin/v1/credentials', json={'role':'operator','name':'first operator','expires_in_days':30}, headers={'authorization':'Bearer '+os.environ['NEXUS_ADMIN_TOKEN']}); r.raise_for_status(); print(r.json()['token'])"
   ```
   The credential is shown once and is not logged; clear your terminal afterwards. The admin
   API stores only a hash of it, and it can be revoked on the console's Access page.
   Paste it into the console's sign-in page. Tenants, projects, keys and routes can then be
   managed through the console or the admin API.

### The demo tenant

```sh
$COMPOSE --profile demo up -d --wait
mkdir -p .demo
$COMPOSE --profile seed run --rm seed                    # Linux: NEXUS_SEED_USER="$(id -u):$(id -g)" before it
grep -E '^CONSOLE_PLAYGROUND_(KEY|TENANT)=' .demo/secrets.env >> deploy/compose/platform.env
$COMPOSE --profile demo up -d --wait console
```

The seed needs a clean git checkout: its evaluation runs record the commit and refuse dirty
trees. It writes `.demo/secrets.env`, which is owner-only and git-ignored. That file holds the
demo tenant-admin and viewer credentials (7 days; a re-run revokes the previous ones) and the
playground key. Credentials are never printed. `--operator-credential` also adds a 1-day
operator credential; CI uses this.

## Configuration reference

All settings are environment variables. Secrets are marked; never commit them. The full list,
with defaults, is `nexus.config.Settings`; the platform's effective non-secret configuration is
shown on the console's Platform health page.

| Variable | Secret | Purpose |
|---|---|---|
| `POSTGRES_PASSWORD` | yes | Schema owner (migrations and maintenance only) |
| `NEXUS_APP_DB_PASSWORD` | yes | `nexus_app`, the gateway's pooled role |
| `NEXUS_ADMIN_DB_PASSWORD` | yes | `nexus_admin`, the admin API's role; must differ from the app password |
| `NEXUS_KEY_PEPPERS`, `NEXUS_KEY_PEPPER_CURRENT` | yes | Versioned HMAC peppers for API keys (rotate by adding a version) |
| `NEXUS_ADMIN_TOKEN` | yes | Break-glass operator token, at least 32 characters |
| `NEXUS_CACHE_KEY` | yes | Enables the exact response cache; empty disables it |
| `CONSOLE_SESSION_SECRET` | yes | Encrypts console sessions; rotating it signs everyone out |
| `CONSOLE_PLAYGROUND_KEY`, `CONSOLE_PLAYGROUND_TENANT` | key: yes | Playground; refused unless the tenant is a synthetic `demo-…` tenant |
| `GRAFANA_ADMIN_PASSWORD` | yes | Grafana's admin user |
| `NEXUS_ENV` | no | `production` (default in containers) refuses development-only options |
| `NEXUS_ROUTE_ACTIVATION_GATE` | no | `enforce` (default) or `off` |
| `NEXUS_SITE_ADDRESS`, `NEXUS_TLS`, `NEXUS_DEFAULT_SNI` | no | Proxy host names and certificate source (below) |
| `NEXUS_HTTPS_PORT`, `NEXUS_PUBLISH_ADDRESS` | no | Published port (8443) and interface (127.0.0.1) |
| `NEXUS_*_PORT` | no | Loopback host ports of the infrastructure services |
| `NEXUS_SEED_USER` | no | Linux: run the seed as the checkout's owner |

Database passwords are embedded in URLs, so use URL-safe values (hex).

## TLS

The proxy is Caddy (`deploy/proxy/Caddyfile`). Choose one option:

| Option | Settings | When |
|---|---|---|
| Local CA (default) | `NEXUS_TLS=internal` | One machine or a private network; trust Caddy's root (`$COMPOSE exec proxy cat /data/caddy/pki/authorities/local/root.crt`) on clients |
| Let's Encrypt | `NEXUS_SITE_ADDRESS=nexus.example.com`, `NEXUS_TLS=you@example.com`, `NEXUS_DEFAULT_SNI=nexus.example.com`, publish 443 and port 80 (HTTP-01 challenge) with a Compose override file adding `"80:80"` to `proxy.ports` | A host with a public DNS name. **Only behind an access-control layer** (below) |
| Your own certificate | Mount the files and set `NEXUS_TLS="/certs/cert.pem /certs/key.pem"` | An internal CA |

The proxy sends HSTS, `X-Frame-Options: DENY` and no `Server` header. The console adds a
nonce-based CSP and its own security headers.

## Before exposing it to anyone else

- **Access control.** The console has no OIDC, MFA or SSO. An admin credential is a bearer
  token. Do not publish the proxy to the internet as it is. For remote access, put it behind a
  VPN, an identity-aware proxy (for example oauth2-proxy with your identity provider) or
  mutual TLS. Keep `NEXUS_PUBLISH_ADDRESS` on a private interface.
- **Secrets.** Keep `platform.env` owner-only. Prefer Docker secrets or your secret manager on
  shared hosts. Keep `NEXUS_ADMIN_TOKEN` offline after issuing named credentials.
- **Backups.** The drill (`scripts/backup_restore_drill.py`) is local only. Plan off-host,
  encrypted backups and point-in-time recovery separately ([OPERATIONS.md](OPERATIONS.md)).
- **Scale.** One host and one gateway replica are tested. Running several replicas needs
  `NEXUS_REPLICA_COUNT` and a load balancer, and has not been measured.

## Public demonstration on a VPS

A read-only, anonymous public demo with private administration is designed in
[PUBLIC_DEMO.md](PUBLIC_DEMO.md) (ADR-029); its VPS runbook and scripts are in
[deploy/vps/](../deploy/vps/README.md). It is the only supported way to put this stack on the
internet.

## Upgrading

```sh
git pull
$COMPOSE build
$COMPOSE up -d --wait        # migrate runs first; the gateway drains for up to 30 s on stop
```

Take a backup first. Migrations are forward-only.
