#!/bin/bash
set -e

# Adult Media Manager entrypoint script
# Handles PUID/PGID/UMASK for file permissions

# Get PUID, PGID, and UMASK from environment or use defaults.
# UMASK controls the permission bits of new files created by the container.
# Default 002 → new files are 664 (group-writable), new dirs are 775.
# Use 022 if you want stricter 644/755 defaults.
DEFAULT_ID=1000
HIGHEST_ID=4294967294
# The app's built-in media roots, from ALLOWED_ROOTS in app/main.py.
MEDIA_MOUNT_PATTERN='^/(media|mnt|downloads|organized|home|srv|nas|storage|run/media)(/|$)'
PROCESS_HOME=/tmp
UMASK=${UMASK:-002}

fail_invalid_id() {
    echo "ERROR: $1='$2' is not usable. Set $1 to a whole number from 1 to ${HIGHEST_ID} (run: id -u / id -g on the host). Nothing was changed." >&2
    exit 1
}

# Prints the ID as a plain decimal, so "0123" compares equal to what stat reports.
validated_id() {
    local setting="$1" value="$2"
    [[ "$value" =~ ^[0-9]{1,10}$ ]] || fail_invalid_id "$setting" "$value"
    local number=$((10#$value))
    # Root is refused too: this server moves files on request.
    if [ "$number" -lt 1 ] || [ "$number" -gt "$HIGHEST_ID" ]; then
        fail_invalid_id "$setting" "$value"
    fi
    echo "$number"
}

# Every media volume actually mounted, including ones nested under /mnt. The bare
# directories in the image are not media. mountinfo writes a space as \040.
media_mounts() {
    awk '{print $5}' /proc/self/mountinfo | grep -E "$MEDIA_MOUNT_PATTERN" | while read -r mount_point; do
        printf '%b\n' "$mount_point"
    done
}

PUID=$(validated_id PUID "${PUID:-$DEFAULT_ID}")
PGID=$(validated_id PGID "${PGID:-$DEFAULT_ID}")

# Ensure correct ownership of app data.
#
# Recurse ONLY when ownership is actually wrong. /data accumulates a thumbnails/
# directory (six JPEGs per manually-edited file), so chowning it unconditionally
# spent seconds of every startup re-setting ownership that was already correct.
#
# The test is O(top-level entries), not O(files): -maxdepth 1 covers the mount
# point itself AND its immediate children, and -quit stops at the first
# mismatch. That keeps both cases the recursion existed for:
#   • first run    — a fresh volume is root-owned, so the mount point mismatches;
#   • PUID change  — everything is owned by the previous uid, same result;
# and it also catches a backup restored as root, which lands exactly there
# (settings.json, catalog.db, thumbnails/ …).
#
# Not detected: a mismatch DEEPER than one level (a file inside thumbnails/ owned
# by root while thumbnails/ itself is not). Nothing in normal operation creates
# that — the app writes as PUID:PGID, and this runs before privileges are dropped — and
# `docker exec <container> chown -R PUID:PGID /data` repairs it by hand.
#
# /app is not included: the image makes it world-readable and nothing writes there.
apply_identity() {
    if [ -n "$(find /data -maxdepth 1 \( ! -uid "$PUID" -o ! -gid "$PGID" \) -print -quit 2>/dev/null)" ]; then
        echo "Fixing ownership of /data (first run, restored data, or PUID/PGID change)…"
        chown -R "$PUID:$PGID" /data || echo "WARNING: could not change every file in /data to ${PUID}:${PGID}."
    fi

    # Media belongs to the host. Only an explicit opt-in touches it, and then only
    # each mount point itself: renaming needs write access on the directory, not
    # on the files inside it.
    media_mounts | while read -r mount_point; do
        if [ "${AMM_FIX_MEDIA_OWNERSHIP:-0}" = "1" ]; then
            chown "$PUID:$PGID" "$mount_point" 2>/dev/null || true
        fi
        if ! gosu "$PUID:$PGID" test -w "$mount_point"; then
            echo "WARNING: $mount_point is not writable by ${PUID}:${PGID}, so renames and moves there will fail. If it is not read-only on purpose, set PUID/PGID to its owner on the host, or set AMM_FIX_MEDIA_OWNERSHIP=1."
        fi
    done
}

CURRENT_ID="$(id -u):$(id -g)"
if [ "$(id -u)" = "0" ]; then
    apply_identity
    CURRENT_ID="${PUID}:${PGID}"
elif [ "$CURRENT_ID" != "${PUID}:${PGID}" ]; then
    echo "NOTE: started as ${CURRENT_ID} by docker --user, so PUID/PGID (${PUID}:${PGID}) do not apply."
fi

# Apply the requested umask for all subsequent child processes
umask "${UMASK}"

# Print startup message
echo "========================================="
echo "Adult Media Manager v${AMM_VERSION:-}"
echo "========================================="
echo "Running as UID:GID ${CURRENT_ID}  umask ${UMASK}"
echo "Web UI: http://localhost:${AMM_PORT:-8887}"
echo "Data directory: /data"
echo "Media directory: /media"
echo ""
echo "⚠️  IMPORTANT:"
echo "Set TPDB_API_KEY environment variable"
echo "Get your key at: https://theporndb.net/"
echo "========================================="

# Start application with port from AMM_PORT, or execute a custom command if provided.
#
# --workers 1 is REQUIRED, not just the uvicorn default: AMM keeps match
# sessions and embed-job progress in process-local memory, so >1 worker would
# break the SSE match stream and embed-status polling (see review item P7).
# Pinning it explicitly also guards against a future change to uvicorn's default.
if [ $# -eq 0 ]; then
    set -- python -m uvicorn app.main:app \
        --host "${AMM_HOST:-0.0.0.0}" \
        --port "${AMM_PORT:-8887}" \
        --workers 1
fi

export HOME="$PROCESS_HOME"
if [ "$(id -u)" != "0" ]; then
    exec "$@"
fi
# Numeric on purpose: any ID works, including one another image account already
# holds, with no edit to /etc/passwd, so a read-only root filesystem works as well.
# gosu resets HOME from the account database, hence env.
exec gosu "$PUID:$PGID" env HOME="$PROCESS_HOME" "$@"
