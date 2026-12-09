#!/usr/bin/env bash
# Partition maintenance (daily from nexus-maintain.timer): create monthly partitions ahead and
# drop those past retention, as the schema owner (docs/OPERATIONS.md). The daily demo reset
# recreates the database too, but this must not depend on the reset succeeding.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

require_env_file
take_lock
"${COMPOSE[@]}" run --rm -T --no-deps migrate python -m nexus.store.maintain
log "partition maintenance done"
