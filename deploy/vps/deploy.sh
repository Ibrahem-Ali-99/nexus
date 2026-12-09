#!/usr/bin/env bash
# Deploy a tagged release of NEXUS on the VPS:   deploy/vps/deploy.sh v0.1.1
# Checks out the tag, rebuilds the images, starts everything and waits for health, then runs
# the public exposure check. Records the previous ref for deploy/vps/rollback.sh.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

ref="${1:-}"
[[ -n "$ref" ]] || die "usage: deploy.sh <git tag or commit>"
require_env_file
require_clean_tree
require_compose
take_lock

git -C "$NEXUS_HOME" fetch --tags --quiet origin
git -C "$NEXUS_HOME" rev-parse --verify --quiet "$ref^{commit}" >/dev/null || die "unknown ref $ref"
# Roll back to the last release that deployed successfully, never to a failed attempt: a retried
# failed deploy must not make the broken release the rollback target.
if [[ -f "$STATE_DIR/current" ]]; then last_good="$(cat "$STATE_DIR/current")"; else last_good=""; fi
target="$(git -C "$NEXUS_HOME" rev-parse "$ref^{commit}")"
log "deploying $ref ($target), last good ${last_good:-none}"
if [[ -n "$last_good" && "$last_good" != "$target" ]]; then echo "$last_good" > "$STATE_DIR/previous"; fi

# Snapshot the database (with the running release's compose files) before migrations can change
# it, and record exactly which dump belongs to this deploy for rollback.sh --restore-db.
running="$("${COMPOSE[@]}" ps --status running --services)"
if grep -qx postgres <<<"$running"; then
  NEXUS_BACKUP_RECORD="$STATE_DIR/predeploy-dump" NEXUS_LOCK_HELD=1 "$(dirname "$0")/backup.sh" pre-deploy
elif [[ -n "$last_good" ]]; then
  die "postgres is not running, so no pre-deploy backup can be taken; start the stack first"
fi
git -C "$NEXUS_HOME" -c advice.detachedHead=false checkout --quiet "$target"

NEXUS_IMAGE_TAG="$(git -C "$NEXUS_HOME" rev-parse --short=12 "$target")"; export NEXUS_IMAGE_TAG
if ! "${COMPOSE[@]}" up -d --build --wait --wait-timeout 300 --remove-orphans; then
  log "start failed; see: ${COMPOSE[*]} ps / logs. Roll back with deploy/vps/rollback.sh"
  exit 1
fi
echo "$target" > "$STATE_DIR/current"
# Keep this release's and the rollback target's images; drop older ones and stale build cache.
keep="$(git -C "$NEXUS_HOME" rev-parse --short=12 "$target")"
if [[ -n "$last_good" ]]; then keep="$keep|$(git -C "$NEXUS_HOME" rev-parse --short=12 "$last_good")"; fi
docker images --format '{{.Repository}}:{{.Tag}}' \
  | grep -E '^nexus-(gateway|gateway-demo|console):[0-9a-f]{12}$' | grep -vE ":($keep)$" \
  | xargs -r docker image rm >/dev/null || log "some old images are still in use; left in place"
docker builder prune -f --filter until=168h >/dev/null
# The first deploy has no seeded demo yet (demo-reset.sh comes next), so skip the session check.
CHECK_SESSION="$([[ -n "$last_good" ]] && echo 1 || echo 0)" "$(dirname "$0")/check-public.sh" "$(public_url)"
log "deployed $ref"
