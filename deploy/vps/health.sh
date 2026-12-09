#!/usr/bin/env bash
# Health probe (every 5 minutes from nexus-health.timer): every expected service running and
# healthy, disk below 85%, and the public check (exposure plus a real demo session) passing.
# A failure exits non-zero, which systemd records (journalctl -u nexus-health); pair it with an
# external uptime monitor on the demo URL.
set -uo pipefail
. "$(dirname "$0")/lib.sh"

exec 9>"$STATE_DIR/lock"
if ! flock -n 9; then log "maintenance in progress; skipped"; exit 0; fi
expected="$("${COMPOSE[@]}" config --services | grep -vxE 'migrate|seed' | sort)"
running="$("${COMPOSE[@]}" ps --status running --services | sort)"
missing="$(comm -23 <(echo "$expected") <(echo "$running"))"
if [[ -n "$missing" ]]; then log "services not running: $(echo $missing)"; exit 1; fi
bad="$("${COMPOSE[@]}" ps --format '{{.Service}} {{.Health}}' | awk '$2!="" && $2!="healthy"')"
if [[ -n "$bad" ]]; then log "unhealthy services: $bad"; exit 1; fi
used="$(df --output=pcent / | tail -1 | tr -dc 0-9)"
if (( used > 85 )); then log "disk ${used}% full"; exit 1; fi
if [[ -f /var/run/reboot-required ]]; then log "note: a reboot is pending for system updates"; fi
"$(dirname "$0")/check-public.sh" "$(public_url)" > /dev/null || { log "public check failed"; exit 1; }
log "healthy"
