#!/usr/bin/env bash
# Rebuild the public demo's synthetic data from nothing:   deploy/vps/demo-reset.sh
# Run once after the first deploy, then daily from nexus-demo-reset.timer.
#
# Drops the database and limiter volumes (never the proxy's certificate volume), starts the
# platform, seeds the demo-synthetic tenant in public-demo mode (scripts/seed_demo.py
# --public-demo: mock deployments only, lowered limits, a fresh viewer credential, earlier ones
# revoked with the old database; the new one lasts 2 days, so a missed reset is noticed), and
# restarts the public console on the new credential.
# Visitors see the demo as unavailable for the few minutes this takes.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

require_env_file
require_clean_tree
take_lock
cd "$NEXUS_HOME"
docker image inspect "nexus-gateway:$NEXUS_IMAGE_TAG" "nexus-console:$NEXUS_IMAGE_TAG" >/dev/null 2>&1   || die "images for $NEXUS_IMAGE_TAG are not built; run deploy/vps/deploy.sh first"
log "demo reset: stopping the platform"
"${COMPOSE[@]}" down --remove-orphans
docker volume rm -f "${NEXUS_PROJECT}_pgdata" "${NEXUS_PROJECT}_valkeydata" >/dev/null

log "demo reset: starting with an empty database"
"${COMPOSE[@]}" up -d --wait --wait-timeout 300

log "demo reset: seeding the synthetic tenant (public demo mode)"
mkdir -p .demo && chmod 700 .demo
# Build the seed image on its own (quietly), so the seed log below holds only the seed's output.
"${COMPOSE[@]}" --profile seed build --quiet seed >&2
NEXUS_SEED_USER="$(id -u):$(id -g)" "${COMPOSE[@]}" --profile seed run --rm -T seed \
  python scripts/seed_demo.py --gateway http://127.0.0.1:8080 --admin http://127.0.0.1:8081 \
  --public-demo --viewer-days 2 > "$STATE_DIR/seed.log"
merge_env .demo/secrets.env "$ENV_FILE" \
  CONSOLE_DEMO_VIEWER_TOKEN CONSOLE_DEMO_MODELS CONSOLE_PLAYGROUND_KEY CONSOLE_PLAYGROUND_TENANT

log "demo reset: restarting the consoles on the new credential"
"${COMPOSE[@]}" up -d --wait --force-recreate console console-admin
"$(dirname "$0")/check-public.sh" "$(public_url)"
log "demo reset complete"
