# shellcheck shell=bash
# Shared settings for the deploy/vps scripts. Sourced, not executed.
# The checkout lives at NEXUS_HOME (default /opt/nexus) and is owned by the "nexus" user.

NEXUS_HOME="${NEXUS_HOME:-/opt/nexus}"
NEXUS_PROJECT="${NEXUS_PROJECT:-nexus}"
ENV_FILE="$NEXUS_HOME/deploy/compose/platform.env"
STATE_DIR="$NEXUS_HOME/.deploy"   # git-ignored: deployed refs and logs
# shellcheck disable=SC2034 # used by the scripts that source this file
BACKUP_DIR="${NEXUS_BACKUP_DIR:-/var/backups/nexus}"
# Images are tagged with the commit they were built from, so every script runs the images of
# the checked-out release, never a stale or foreign "local" tag. deploy.sh builds them.
NEXUS_IMAGE_TAG="${NEXUS_IMAGE_TAG:-$(git -C "$NEXUS_HOME" rev-parse --short=12 HEAD)}"
export NEXUS_IMAGE_TAG
COMPOSE=(docker compose -p "$NEXUS_PROJECT" --env-file "$ENV_FILE"
  -f "$NEXUS_HOME/deploy/compose/docker-compose.yml"
  -f "$NEXUS_HOME/deploy/compose/platform.yml"
  -f "$NEXUS_HOME/deploy/compose/public-demo.yml")
# Optional host-specific Compose file (e.g. a fixed subnet where Docker's pools are exhausted).
if [[ -n "${NEXUS_COMPOSE_EXTRA:-}" ]]; then COMPOSE+=(-f "$NEXUS_COMPOSE_EXTRA"); fi
COMPOSE+=(--profile demo)

# One operation at a time: a reset dropping the database under a backup, deploy or restore would
# corrupt it. Every script that changes state takes this lock; health skips while it is held.
take_lock() {
  mkdir -p "$STATE_DIR"
  exec 9>"$STATE_DIR/lock"
  flock -w "${1:-1800}" 9 || die "another deploy, reset, backup or rollback is running"
}

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

require_env_file() {
  [[ -f "$ENV_FILE" ]] || die "$ENV_FILE is missing (copy platform.env.example and fill it)"
  # Owner-only on Linux (the VPS). Other hosts (a Windows rehearsal) cannot express the mode.
  if [[ "$(uname -s)" == Linux ]]; then
    local mode
    mode="$(stat -c %a "$ENV_FILE")"
    [[ "$mode" == "600" ]] || die "$ENV_FILE must be mode 600 (is $mode)"
  fi
  if grep -q 'CHANGE_ME' "$ENV_FILE"; then die "$ENV_FILE still contains CHANGE_ME values"; fi
  # The private admin console must not share the public console's session secret.
  local pub adm
  pub="$(grep -E '^CONSOLE_SESSION_SECRET=' "$ENV_FILE" | cut -d= -f2- || true)"
  adm="$(grep -E '^CONSOLE_ADMIN_SESSION_SECRET=' "$ENV_FILE" | cut -d= -f2- || true)"
  if [[ -z "$adm" || "$adm" == "$pub" ]]; then die "CONSOLE_ADMIN_SESSION_SECRET must be set and differ from CONSOLE_SESSION_SECRET"; fi
}

require_clean_tree() {
  git -C "$NEXUS_HOME" diff --quiet && git -C "$NEXUS_HOME" diff --cached --quiet \
    || die "the checkout has local changes; deploy only clean, tagged commits"
}

# Copy KEY=value lines for the given keys from one env file into another, replacing existing
# lines. Values are never printed.
merge_env() {
  local from="$1" to="$2"; shift 2
  python3 - "$from" "$to" "$@" <<'PY'
import os, sys
src, dst, *keys = sys.argv[1:]
values = {}
for line in open(src, encoding="utf-8"):
    if "=" in line and not line.startswith("#"):
        k, v = line.rstrip("\n").split("=", 1)
        if k in keys:
            values[k] = v
missing = [k for k in keys if k not in values]
if missing:
    sys.exit(f"missing in {src}: {', '.join(missing)}")
lines = [l for l in open(dst, encoding="utf-8") if l.split("=", 1)[0] not in values]
tmp = dst + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.writelines(lines)
    f.writelines(f"{k}={v}\n" for k, v in values.items())
os.replace(tmp, dst)
PY
}

# Compose v2.24+ is needed for the !override and !reset tags in public-demo.yml.
require_compose() {
  local v
  v="$(docker compose version --short)"
  [[ "$(printf '%s\n2.24.0\n' "${v#v}" | sort -V | head -1)" == 2.24.0 ]] \
    || die "Docker Compose $v is too old (need 2.24 or later)"
}

public_url() {
  local site
  site="$(grep -E '^NEXUS_SITE_ADDRESS=' "$ENV_FILE" | cut -d= -f2- | cut -d, -f1 | tr -d ' ')"
  local port
  port="$(grep -E '^NEXUS_HTTPS_PORT=' "$ENV_FILE" | cut -d= -f2- || true)"
  echo "https://${site}${port:+:$port}"
}
