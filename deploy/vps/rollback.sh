#!/usr/bin/env bash
# Roll back to the last release that deployed successfully:   deploy/vps/rollback.sh [--restore-db]
#
# Migrations are forward-only. If the failed release applied a migration, the old code may not
# run on the new schema: --restore-db replaces the database with the dump deploy.sh took right
# before that deploy, restored into an empty database so nothing the migration created survives.
# For the synthetic demo, demo-reset.sh after a rollback is an equally valid way back.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

[[ -f "$STATE_DIR/previous" ]] || die "no earlier successful deployment recorded"
previous="$(cat "$STATE_DIR/previous")"
require_env_file
require_compose
take_lock
dump=""
if [[ "${1:-}" == "--restore-db" ]]; then
  [[ -f "$STATE_DIR/predeploy-dump" ]] || die "no pre-deploy dump recorded for the last deploy"
  dump="$(cat "$STATE_DIR/predeploy-dump")"
  [[ -f "$dump" ]] || die "the recorded dump $dump is missing"
fi
log "rolling back to $previous"
git -C "$NEXUS_HOME" -c advice.detachedHead=false checkout --quiet "$previous"
NEXUS_IMAGE_TAG="$(git -C "$NEXUS_HOME" rev-parse --short=12 "$previous")"; export NEXUS_IMAGE_TAG

if [[ -n "$dump" ]]; then
  log "restoring $dump into an empty database"
  "${COMPOSE[@]}" stop gateway console console-admin mock pgbouncer
  "${COMPOSE[@]}" exec -T postgres dropdb -U nexus_owner --force --if-exists nexus
  "${COMPOSE[@]}" exec -T postgres createdb -U nexus_owner -O nexus_owner nexus
  "${COMPOSE[@]}" exec -T postgres pg_restore -U nexus_owner -d nexus --single-transaction < "$dump"
fi

"${COMPOSE[@]}" up -d --build --wait --wait-timeout 300 --remove-orphans
echo "$previous" > "$STATE_DIR/current"
rm -f "$STATE_DIR/previous"
"$(dirname "$0")/check-public.sh" "$(public_url)"
log "rolled back to $previous"
