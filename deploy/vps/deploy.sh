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
mkdir -p "$STATE_DIR"

git -C "$NEXUS_HOME" fetch --tags --quiet origin
git -C "$NEXUS_HOME" rev-parse --verify --quiet "$ref^{commit}" >/dev/null || die "unknown ref $ref"
previous="$(git -C "$NEXUS_HOME" rev-parse HEAD)"
target="$(git -C "$NEXUS_HOME" rev-parse "$ref^{commit}")"
log "deploying $ref ($target), previous $previous"
echo "$previous" > "$STATE_DIR/previous"
git -C "$NEXUS_HOME" -c advice.detachedHead=false checkout --quiet "$target"

# Snapshot the database before migrations can change it (rollback across a migration needs it).
if "${COMPOSE[@]}" ps --status running --services 2>/dev/null | grep -qx postgres; then
  "$(dirname "$0")/backup.sh" pre-deploy
fi

NEXUS_IMAGE_TAG="$(git -C "$NEXUS_HOME" rev-parse --short=12 "$target")"; export NEXUS_IMAGE_TAG
if ! "${COMPOSE[@]}" up -d --build --wait --wait-timeout 300 --remove-orphans; then
  log "start failed; see: ${COMPOSE[*]} ps / logs. Roll back with deploy/vps/rollback.sh"
  exit 1
fi
echo "$target" > "$STATE_DIR/current"
"$(dirname "$0")/check-public.sh" "$(public_url)"
log "deployed $ref"
