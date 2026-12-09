# Public demonstration (F4)

A publicly reachable, read-only NEXUS demonstration on one VPS, for prospective clients. It shows
the synthetic `demo-synthetic` tenant and a playground that answers from a local mock provider.
Nothing in it can spend money, reach a real model, or change configuration.

Status: **designed and rehearsed locally; not deployed.** Deployment needs the owner's approval
(hosting purchase, domain, DNS).

## Architecture

```
Internet ──443/80──▶ Caddy (Caddyfile.public-demo)
                        │  only the public console; /v1, /admin, /metrics, Grafana… → 404
                        ▼
              ┌──────────────── pod network namespace ────────────────┐
              │ console (public demo mode, :3100)                      │
              │   anonymous visitor → 1-hour read-only viewer session  │
              │ console-admin (:3200) ◀── host 127.0.0.1 ◀── ssh -L    │
              │ gateway data plane (:8080)  admin API (127.0.0.1:8081) │
              │ mock provider (127.0.0.1:9100)   Prometheus            │
              └────────────────────────────────────────────────────────┘
              Postgres, PgBouncer, Valkey, Grafana, OTel: internal network,
              host ports on 127.0.0.1 only (SSH tunnel for operators)
```

| Surface | Who | How it is reached |
|---|---|---|
| Public console (demo mode) | Anyone | `https://<domain>` |
| Admin console | Operator | `ssh -L 3200:127.0.0.1:3200 nexus@<host>`, then `http://localhost:3200` |
| Grafana | Operator | `ssh -L 3000:127.0.0.1:3000 …` |
| Gateway API, admin API, datastores, Prometheus | Nobody from outside | not routed, not published |

OIDC and MFA are not implemented, so administration is **never internet-facing**: it is only
reachable through SSH, which uses key-only authentication (no passwords, no root login).

## Demo-mode controls

| Requirement | Control | Where | Verified by |
|---|---|---|---|
| Explore without admin credentials | "Explore the demo" issues a 1-hour session on a server-held viewer credential. The credential is first checked to be a **viewer of a synthetic tenant**, otherwise refused. | `console/src/app/actions.ts` `startDemo` | probe: session issued, HttpOnly + SameSite=Strict |
| Privileged writes refused server-side | (1) The console's single admin client refuses every non-GET call in demo mode before any request leaves. (2) The admin API independently refuses viewer writes (role model, F2 probes). (3) Credential sign-in is refused on the public console. | `console/src/lib/admin.ts`, admin API | unit tests `demo-guards.test.ts`; probe: no write forms offered, no credential field |
| Playground only on approved mock models | (1) Console allow-list `CONSOLE_DEMO_MODELS` (route `support`, `demo/fast-eu`, `demo/private-local`). (2) The tenant's **gateway allow-list** is pinned to the seeded mock deployments, enforced on every attempt (ADR-013). | `api/playground/route.ts`; seed `--public-demo` | probe: 4 unapproved models → 403; direct gateway call with the playground key: `mock/echo`, `mock/public-eu`, `ollama/*` → 422 `no_eligible_model` |
| No paid inference | No provider API key exists in the deployment; every demo deployment points at the local mock (`127.0.0.1:9100`) with no egress. | `platform.env`, seed | allow-list test above |
| Request, concurrency and resource limits | Per visitor: 10 playground requests/min, 5 sessions/min; global: 120 requests/min, 4 concurrent streams, 300 sessions/min; prompts ≤ 1,000 chars, ≤ 128 output tokens, 30 s upstream timeout. Gateway tenant limits: 120 requests/min, 8 concurrent. Proxy: 16 KB bodies, header/body timeouts. Containers: memory, CPU and PID limits; bounded logs. | `lib/demo.ts`, seed, Caddyfile, `public-demo.yml` | probe: limit holds with a spoofed `X-Forwarded-For`; 413 on oversized body |
| No internal admin, databases or monitoring exposed | Proxy routes only the public console and refuses internal paths with its own 404; only 80/443 published; host firewall allows 22/80/443. | Caddyfile, `public-demo.yml`, `bootstrap-host.sh` | `check-public.sh` (7 paths refused **at the proxy**); `CHECK_PORTS=1` from outside |
| Secrets server-side | Viewer credential and playground key live only in the server env and the sealed, HttpOnly cookie (AES-256-GCM). | `lib/session.ts` | probe: none of 10 server secrets appears in any response |
| Public and private separation | Two console processes with **different session secrets**; the public console also seals under its own key label and accepts only demo viewer sessions, so no other cookie opens there; the proxy never routes the admin console. | `public-demo.yml` | probe: public cookie → redirect to sign-in on the admin console |
| Session isolation | Each visitor has their own sealed cookie; sessions are read-only and share nothing writable. | | |
| Abuse protection | Rate limits above; client address taken from the proxy-written `X-Forwarded-For` (Caddy discards client-supplied values); fail2ban on SSH; `noindex`. | | probe (spoofing) |
| Reset | `demo-reset.sh` daily: drops the database and limiter volumes, re-seeds, issues a new viewer credential, restarts the consoles. | `deploy/vps/` | rehearsed locally (2 min 31 s) |

Anonymous page views (documents, RSC payloads, prefetches, server actions) are limited to 180 a
minute per visitor and 6,000 in total; a page with its prefetches is about ten requests, and the
limit was measured live (177 of 180 allowed, then 429). Caddy must face clients directly: behind
a CDN or load balancer, configure `trusted_proxies` first, or every visitor shares one bucket.

The client address is per visitor IPv4 address or IPv6 /64, and the limit is counted before any upstream work. Visitors behind one NAT share a bucket; that errs
towards refusing, never towards spending.

## Operations

See [deploy/vps/README.md](../deploy/vps/README.md) for the step-by-step VPS runbook:
host bootstrap, first deploy, reset, backups, health checks, rollback, and secret handling.

Evidence of the local rehearsal: [docs/evidence/f4/](evidence/f4/).
