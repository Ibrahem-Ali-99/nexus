# VPS runbook: NEXUS public demo

For one Ubuntu 24.04 LTS VPS (2 vCPU and 4 GB RAM minimum; see docs/PUBLIC_DEMO.md for why).
Every command runs on the VPS unless marked **local**.

## 0. Before you start

- A domain or subdomain, with an `A` record (and `AAAA` if the VPS has IPv6) pointing at the VPS.
- An SSH key pair on your laptop (`ssh-keygen -t ed25519`).
- In the provider's panel: enable the provider firewall with inbound TCP 22, 80 and 443 only;
  enable server backups (or scheduled snapshots); set a billing alert.

## 1. Harden the host (once, as root)

```sh
sudo NEXUS_ADMIN_SSH_KEY="ssh-ed25519 AAAA... you@laptop" bash bootstrap-host.sh
```

Copy `deploy/vps/bootstrap-host.sh` over first (`scp`), and read it before running. It:
- creates the `nexus` user and enables key-only SSH;
- turns on ufw (22, 80 and 443 only), fail2ban and unattended upgrades;
- adds 2 GB of swap;
- installs Docker from Docker's own repository.

Log in as `nexus` from now on. Before closing your root session, check that `ssh nexus@<host>`
works.

## 2. Check out a release

```sh
git clone https://github.com/Ibrahem-Ali-99/nexus.git /opt/nexus
cd /opt/nexus && git checkout v0.2.0     # the release tag to deploy
```

## 3. Provision secrets (never in git, never in chat or tickets)

```sh
cp deploy/compose/platform.env.example deploy/compose/platform.env
chmod 600 deploy/compose/platform.env
```

1. Fill every `CHANGE_ME`, generating each value on the VPS with the commands in the template.
2. Set the public-demo block:
   - `NEXUS_SITE_ADDRESS=<domain>`
   - `NEXUS_TLS=<your e-mail>`
   - `NEXUS_HTTPS_PORT=443`
   - `NEXUS_PUBLISH_ADDRESS=0.0.0.0`
   - `CONSOLE_ADMIN_SESSION_SECRET=<a new value>`
3. Add no provider API keys: the demo must not be able to call a paid model.
4. Keep an encrypted copy of `platform.env` off the server, for example in your password manager.
   It is the only thing that cannot be rebuilt.

## 4. Deploy and seed

```sh
deploy/vps/deploy.sh v0.2.0        # build, start, wait for health, exposure check
deploy/vps/demo-reset.sh           # seed the synthetic tenant, start demo mode
```

Then, **from your laptop**, check the firewall from outside:

```sh
CHECK_PORTS=1 deploy/vps/check-public.sh https://<domain>
```

## 5. Schedule the timers

```sh
sudo cp deploy/vps/systemd/nexus-*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nexus-demo-reset.timer nexus-backup.timer nexus-maintain.timer nexus-health.timer
```

- Daily backup at 02:45 UTC, keeping 7.
- Daily reset at 03:30 UTC.
- Daily partition maintenance at 04:15 UTC.
- Health every 5 minutes (`journalctl -u nexus-health`): every service running and healthy, the
  disk, the exposure checks, and an anonymous demo session that opens and reads its data.

The scripts take one lock (`.deploy/lock`), so a deploy, reset, backup, rollback or maintenance
run never overlaps another; health skips while one is running.

Add a free external uptime monitor on `https://<domain>/login` to be alerted when the site is down.

## 6. Private administration

```sh
ssh -L 3200:127.0.0.1:3200 -L 3000:127.0.0.1:3000 nexus@<host>   # local
```

- **Admin console:** `http://localhost:3200`.
- **Grafana:** `http://localhost:3000`.
- **First operator credential:** issue it with the break-glass token, then keep the token offline:
  ```sh
  docker compose -p nexus --env-file deploy/compose/platform.env -f deploy/compose/docker-compose.yml \
    -f deploy/compose/platform.yml -f deploy/compose/public-demo.yml exec gateway python -c \
    "import httpx,os; r=httpx.post('http://127.0.0.1:8081/admin/v1/credentials', json={'role':'operator','name':'vps operator','expires_in_days':30}, headers={'authorization':'Bearer '+os.environ['NEXUS_ADMIN_TOKEN']}); r.raise_for_status(); print(r.json()['token'])"
  ```
  Clear your terminal afterwards.

## Upgrades and rollback

```sh
deploy/vps/deploy.sh v0.2.1      # takes a pre-deploy database dump first
deploy/vps/rollback.sh           # back to the last release that deployed successfully
deploy/vps/rollback.sh --restore-db   # also restore that deploy's dump (needed if a migration ran)
```

- The rollback target is always the last successful release, even after a failed deploy was
  retried.
- `--restore-db` restores exactly the dump the last deploy took, into an empty database, so
  nothing a newer migration created survives.
- Images are tagged with their commit. A successful deploy keeps the current and the rollback
  release's images and prunes older ones and week-old build cache.
After any rollback, `demo-reset.sh` returns the demo data to a known state.

## Backup and recovery

- **Database:** `backup.sh` dumps to `/var/backups/nexus` and checks each dump is readable.
  Restore with `pg_restore --clean` (`rollback.sh --restore-db` shows how). The demo data is
  synthetic and can always be rebuilt with `demo-reset.sh`.
- **Server:** provider backups or snapshots.
- **Secrets:** the off-server copy of `platform.env`.
- **Full rebuild on a new VPS:** steps 1–5 with the saved `platform.env`. The TLS certificate is
  re-issued automatically.

## Patching and reboots

- Unattended upgrades apply Ubuntu security updates daily; they do not update Docker, which
  comes from Docker's own repository, and they do not reboot.
- Monthly, or when health logs "a reboot is pending": `sudo apt update && sudo apt full-upgrade`,
  then `sudo reboot` outside the reset window. After the reboot, run
  `deploy/vps/health.sh`; if a service did not come back, `deploy/vps/deploy.sh <current tag>`
  re-applies the stack in order.

## Limits and costs

- **Container limits:** about 3.3 GB of memory in total (`public-demo.yml`), so a 4 GB host
  keeps headroom. Logs are capped at 30 MB per container.
- **Cost:** the provider's plan price is a fixed monthly cap. With the provider's backup add-on,
  the expected total is under €10 or $30 a month (docs/PUBLIC_DEMO.md).
- **Inference:** no paid inference exists in this deployment.

## Incident: suspected abuse or compromise

1. **Stop the public site:** `docker compose … stop proxy`.
2. **Revoke and rotate:** issue a new viewer credential with `demo-reset.sh`, rotate
   `CONSOLE_SESSION_SECRET`, and revoke operator credentials in the admin console.
3. **Review** the audit trail and `journalctl`.
4. **If in doubt, rebuild** from a fresh VPS (steps 1–5).
