#!/usr/bin/env bash
# Roll back to the ref deployed before the last deploy.sh run:   deploy/vps/rollback.sh
#
# Migrations are forward-only. If the failed release applied a migration, the old code may not
# run on the new schema: restore the pre-deploy dump first (--restore-db), which replaces the
# database with the snapshot deploy.sh took. For the synthetic demo, demo-reset.sh after a
# rollback is an equally valid way back to a consistent state.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

[[ -f "$STATE_DIR/previous" ]] || die "no previous deployment recorded"
previous="$(cat "$STATE_DIR/previous")"
require_env_file
log "rolling back to $previous"
git -C "$NEXUS_HOME" -c advice.detachedHead=false checkout --quiet "$previous"
NEXUS_IMAGE_TAG="$(git -C "$NEXUS_HOME" rev-parse --short=12 "$previous")"; export NEXUS_IMAGE_TAG

if [[ "${1:-}" == "--restore-db" ]]; then
  dump="$(ls -1t /var/backups/nexus/nexus-pre-deploy-*.dump 2>/dev/null | head -1)"
  [[ -n "$dump" ]] || die "no pre-deploy dump in /var/backups/nexus"
  log "restoring $dump"
  "${COMPOSE[@]}" stop gateway console console-admin mock
  "${COMPOSE[@]}" exec -T postgres pg_restore -U nexus_owner -d nexus --clean --if-exists \
    --single-transaction < "$dump"
fi

"${COMPOSE[@]}" up -d --build --wait --wait-timeout 300 --remove-orphans
echo "$previous" > "$STATE_DIR/current"
"$(dirname "$0")/check-public.sh" "$(public_url)"
log "rolled back to $previous"
