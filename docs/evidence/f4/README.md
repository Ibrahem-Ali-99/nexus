# F4 evidence: local rehearsal of the public demo

All runs on 2026-12-09, on the development workstation (Windows 11, Docker Desktop, Compose
5.1.3), with production containers from `deploy/compose/public-demo.yml` in a separate Compose
project (`nexus-pubdemo`). It ran from a clean clone of `f4-public-demo` through the
`deploy/vps/` scripts. The public site used Caddy's internal CA, at https://localhost:31443.
Nothing was deployed outside this machine.

| File | What it shows |
|---|---|
| `probe-public-demo.json` | `scripts/public_demo_probe.py` against commit `59172b0`: **27/27 probes held** (entry, read-only pages, cross-tenant refusal, operator pages, playground allow-list, prompt cap, origin check, per-visitor limit with spoofed `X-Forwarded-For`, admin-console separation, no secret in any response). |
| `deploy-final.log`, `reset-final.log` | `deploy.sh 59172b0` (exit 0, every public check ok) then `demo-reset.sh` (exit 0, 141 s). Build output removed. |
| `deploy-e9ac.log`, `rollback.log` | Deploy of `e9acbe3`, then `rollback.sh --restore-db` to the last good release `9dcc5d4`: the recorded pre-deploy dump restored into an empty database; the demo session read worked on it. Its one FAIL is the older release's own body-size check (fixed in `e9acbe3`). |
| `resources-rehearsal-idle.txt` | `docker stats` of the rehearsal stack at idle with the production limits: about 0.6 GiB in total. |
| `load-local-platform-60s-c16.json` | 60-second, 16-way burst through the proxy on the local platform stack: p50 14.1 ms, p95 46.6 ms; peak gateway 116 % CPU / 133 MiB, Postgres 77 % / 162 MiB; whole stack 701 MiB. |

Also measured, not saved as a file:
- **Gateway allow-list:** a direct call with the playground key. `support` and `demo/fast-eu`
  returned 200 (served by `demo/fast-eu`). `mock/echo`, `mock/public-eu` and
  `ollama/qwen2.5-0.5b` returned 422 `no_eligible_model`.
- **RLS footprint:** the same after the restore as after a fresh migration (18 forced-RLS tables,
  29 others).

Not covered by this rehearsal (Windows host):
- the `flock` lock (a pass-through stand-in was used; Ubuntu provides util-linux `flock`);
- file modes (`chmod 600` checks are skipped off Linux);
- `bootstrap-host.sh`, ufw and fail2ban, the systemd timers;
- a host reboot;
- a public certificate;
- `CHECK_PORTS` from outside the host.

These need the VPS.
