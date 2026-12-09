#!/usr/bin/env bash
# Health probe (every 5 minutes from nexus-health.timer): every container running and healthy,
# and the public exposure check passing. A failure exits non-zero, which systemd records
# (journalctl -u nexus-health); pair it with an external uptime monitor on the demo URL.
set -uo pipefail
. "$(dirname "$0")/lib.sh"

bad="$("${COMPOSE[@]}" ps --format '{{.Service}} {{.State}} {{.Health}}' | awk '$2!="running" || ($3!="" && $3!="healthy")')"
if [[ -n "$bad" ]]; then log "unhealthy services: $bad"; exit 1; fi
used="$(df --output=pcent / | tail -1 | tr -dc 0-9)"
if (( used > 85 )); then log "disk ${used}% full"; exit 1; fi
"$(dirname "$0")/check-public.sh" "$(public_url)" > /dev/null || { log "public exposure check failed"; exit 1; }
log "healthy"
