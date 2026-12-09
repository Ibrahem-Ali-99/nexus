#!/usr/bin/env bash
# Logical database backup:   deploy/vps/backup.sh [label]     (daily from nexus-backup.timer)
# Writes /var/backups/nexus/nexus-<label>-<UTC time>.dump (custom format, owner-only) and keeps
# the newest 7 of each label. The demo's data is synthetic and rebuildable (demo-reset.sh), so
# these dumps protect against a bad deploy, not data loss; the provider's server backups
# (or snapshots) cover the disk, and platform.env must be kept separately (deploy/vps/README.md).
set -euo pipefail
. "$(dirname "$0")/lib.sh"

if [[ -z "${NEXUS_LOCK_HELD:-}" ]]; then take_lock; fi
label="${1:-daily}"
[[ "$label" =~ ^[a-z-]+$ ]] || die "label must be lower-case letters and dashes"
dir="$BACKUP_DIR"
mkdir -p "$dir" && chmod 700 "$dir"
out="$dir/nexus-$label-$(date -u +%Y%m%dT%H%M%SZ).dump"
umask 077
"${COMPOSE[@]}" exec -T postgres pg_dump -U nexus_owner -d nexus -Fc > "$out.part"
# A dump that pg_restore cannot list is not a backup.
"${COMPOSE[@]}" exec -T postgres pg_restore --list < "$out.part" > /dev/null
mv "$out.part" "$out"
if [[ -n "${NEXUS_BACKUP_RECORD:-}" ]]; then echo "$out" > "$NEXUS_BACKUP_RECORD"; fi
ls -1t "$dir"/nexus-"$label"-*.dump | tail -n +8 | xargs -r rm -f --
log "backup written: $out ($(stat -c %s "$out") bytes)"
