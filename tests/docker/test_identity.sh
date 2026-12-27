#!/bin/bash
# Container identity tests (audit finding F06). Never touches production mounts:
# every host path is a fresh temporary directory, and only local containers run.
#
#   tests/docker/test_identity.sh                    # image + this repo's entrypoint
#   IMAGE=amm:dev USE_REPO_ENTRYPOINT=0 tests/docker/test_identity.sh
set -u

IMAGE="${IMAGE:-aiulian25/adult-media-manager:latest}"
USE_REPO_ENTRYPOINT="${USE_REPO_ENTRYPOINT:-1}"
REPOSITORY="$(cd "$(dirname "$0")/../.." && pwd)"
HOST_UID="$(id -u)"
HOST_GID="$(id -g)"
WORK="$(mktemp -d)"
FAILURES=0
ENTRYPOINT_ARGS=()
if [ "$USE_REPO_ENTRYPOINT" = "1" ]; then
    # The tracked file is not executable; the Dockerfile sets that at build time.
    install -m 755 "$REPOSITORY/docker-entrypoint.sh" "$WORK/entrypoint"
    ENTRYPOINT_ARGS=(-v "$WORK/entrypoint:/usr/local/bin/docker-entrypoint.sh:ro")
fi

cleanup() {
    # Containers may have written files under other IDs, so remove them as root.
    docker run --rm -v "$WORK:/w" --entrypoint sh "$IMAGE" -c 'rm -rf /w/*' >/dev/null 2>&1
    rm -rf "$WORK"
}
trap cleanup EXIT

check() {  # label expected actual
    if [ "$2" = "$3" ]; then
        echo "  PASS  $1"
    else
        echo "  FAIL  $1  — expected [$2], got [$3]"
        FAILURES=$((FAILURES + 1))
    fi
}

contains() {  # label needle haystack
    case "$3" in
        *"$2"*) echo "  PASS  $1" ;;
        *) echo "  FAIL  $1  — [$2] not in [${3:0:300}]"; FAILURES=$((FAILURES + 1)) ;;
    esac
}

fresh_mounts() {  # name → sets DATA and MEDIA
    DATA="$WORK/$1-data"
    MEDIA="$WORK/$1-media"
    mkdir -p "$DATA" "$MEDIA/sub"
    echo video > "$MEDIA/sub/scene.mp4"
    chmod 777 "$DATA" "$MEDIA" "$MEDIA/sub"
}

run_in_container() {  # [docker args…] -- command…
    local docker_args=()
    while [ "$1" != "--" ]; do docker_args+=("$1"); shift; done
    shift
    docker run --rm "${ENTRYPOINT_ARGS[@]}" -v "$DATA:/data" -v "$MEDIA:/media" \
        "${docker_args[@]}" "$IMAGE" "$@" 2>&1
}

IDENTITY_PROBE='echo ID=$(id -u):$(id -g); touch /data/fixture; echo FILE=$(stat -c %u:%g /data/fixture)'

echo "default identity"
fresh_mounts default
output="$(run_in_container -- sh -c "$IDENTITY_PROBE")"
contains "runs as 1000:1000 when unset" "ID=1000:1000" "$output"

echo "non-default identity"
fresh_mounts custom
output="$(run_in_container -e PUID=1234 -e PGID=2345 -- sh -c "$IDENTITY_PROBE")"
contains "process runs as 1234:2345" "ID=1234:2345" "$output"
contains "files it writes are owned by 1234:2345" "FILE=1234:2345" "$output"
contains "the banner states the real identity" "UID:GID 1234:2345" "$output"
contains "no root group is left behind" "GROUPS=2345." "$(run_in_container -e PUID=1234 -e PGID=2345 -- sh -c 'echo GROUPS=$(id -G).')"

echo "real server at a non-default identity"
fresh_mounts server
name="amm-identity-$$"
docker run -d --name "$name" "${ENTRYPOINT_ARGS[@]}" -v "$DATA:/data" -v "$MEDIA:/media" \
    -e PUID=1234 -e PGID=2345 -e AMM_UPDATE_CHECK=0 "$IMAGE" >/dev/null
status=""
for _ in $(seq 1 40); do
    status="$(docker exec "$name" curl -s -m 2 http://localhost:8887/api/health || true)"
    case "$status" in *healthy*) break ;; esac
    sleep 1
done
contains "server starts and reports healthy" "healthy" "$status"
check "server process has the requested uid" "1234" "$(docker exec "$name" sh -c "awk '/^Uid:/{print \$2}' /proc/1/status")"
check "server process has the requested gid" "2345" "$(docker exec "$name" sh -c "awk '/^Gid:/{print \$2}' /proc/1/status")"
check "catalog is created under that identity" "1234:2345" "$(docker exec "$name" stat -c %u:%g /data/catalog.db)"
docker rm -f "$name" >/dev/null

echo "IDs that already exist in the image"
fresh_mounts collision
output="$(run_in_container -e PUID=33 -e PGID=100 -- sh -c "$IDENTITY_PROBE")"
contains "an ID owned by another account still works (33:100)" "ID=33:100" "$output"

echo "media ownership"
fresh_mounts media
before="$(stat -c %u:%g "$MEDIA" "$MEDIA/sub/scene.mp4" | tr '\n' ' ')"
run_in_container -e PUID=1234 -e PGID=2345 -- true >/dev/null
check "mounted media is left alone by default" "$before" "$(stat -c %u:%g "$MEDIA" "$MEDIA/sub/scene.mp4" | tr '\n' ' ')"
run_in_container -e PUID=1234 -e PGID=2345 -e AMM_FIX_MEDIA_OWNERSHIP=1 -- true >/dev/null
check "the opt-in changes the mount point" "1234:2345" "$(stat -c %u:%g "$MEDIA")"
check "and never what is inside it" "$HOST_UID:$HOST_GID" "$(stat -c %u:%g "$MEDIA/sub/scene.mp4")"

echo "unwritable media is reported, not hidden"
fresh_mounts unwritable
chmod 755 "$MEDIA"
output="$(run_in_container -e PUID=1234 -e PGID=2345 -- true)"
contains "the startup log says which mount" "/media is not writable" "$output"
contains "a nested mount with a space is found too" "/srv/my library is not writable" "$(run_in_container -v "$MEDIA:/srv/my library" -e PUID=1234 -e PGID=2345 -- true)"

echo "data directory repair"
fresh_mounts repair
touch "$DATA/old-file"
docker run --rm -v "$DATA:/d" --entrypoint chown "$IMAGE" -R 1000:1000 /d >/dev/null 2>&1
run_in_container -e PUID=1234 -e PGID=2345 -- true >/dev/null
check "existing data follows a PUID change" "1234:2345" "$(stat -c %u:%g "$DATA/old-file")"
output="$(run_in_container -e PUID=1234 -e PGID=2345 -- true)"
case "$output" in
    *"Fixing ownership"*) check "correct data is not repaired again" "no repair" "repair" ;;
    *) check "correct data is not repaired again" "no repair" "no repair" ;;
esac

echo "invalid IDs fail clearly and change nothing"
for bad in abc -1 0 1.5 "12;id" 99999999999 ""; do
    fresh_mounts invalid
    before="$(stat -c %u:%g "$DATA")"
    output="$(run_in_container -e PUID="$bad" -e PGID=2345 -- sh -c 'echo STARTED')"
    code=$?
    if [ "$bad" = "" ]; then
        contains "empty PUID uses the default" "STARTED" "$output"
    else
        check "PUID=[$bad] stops the container" "1" "$code"
        contains "PUID=[$bad] names the setting" "PUID" "$output"
        check "PUID=[$bad] leaves the data alone" "$before" "$(stat -c %u:%g "$DATA")"
    fi
done
output="$(run_in_container -e PUID=1234 -e PGID=abc -- sh -c 'echo STARTED')"
contains "an invalid PGID names the setting" "PGID" "$output"

echo "hardened and unusual starts"
fresh_mounts nnp
output="$(run_in_container --security-opt no-new-privileges -e PUID=1234 -e PGID=2345 -- sh -c "$IDENTITY_PROBE")"
contains "works with no-new-privileges" "ID=1234:2345" "$output"
# The options the bundled docker-compose.yml starts the container with
# (tests/test_config_contract.py holds the two in step).
SHIPPED_HARDENING=(--security-opt no-new-privileges --cap-drop ALL
                   --cap-add CHOWN --cap-add DAC_READ_SEARCH --cap-add SETGID --cap-add SETUID)
fresh_mounts shipped
output="$(run_in_container "${SHIPPED_HARDENING[@]}" -e PUID=1234 -e PGID=2345 -- sh -c "$IDENTITY_PROBE")"
contains "the shipped hardening starts on a fresh data folder" "ID=1234:2345" "$output"
check "and gives it to PUID:PGID" "1234:2345" "$(stat -c %u:%g "$DATA")"
fresh_mounts closed
docker run --rm -v "$DATA:/data" --entrypoint sh "$IMAGE" -c \
    'mkdir /data/thumbnails && touch /data/thumbnails/kept && chown -R 1000:1000 /data && chmod 750 /data /data/thumbnails'
output="$(run_in_container "${SHIPPED_HARDENING[@]}" -e PUID=1234 -e PGID=2345 -- \
    sh -c 'touch /data/written; echo KEPT=$(stat -c %u:%g /data/thumbnails/kept) WRITTEN=$(stat -c %u:%g /data/written)')"
contains "a data folder closed to its previous owner follows a changed PUID" "KEPT=1234:2345 WRITTEN=1234:2345" "$output"
fresh_mounts rofs
output="$(run_in_container --read-only --tmpfs /tmp -e PUID=1234 -e PGID=2345 -- sh -c "$IDENTITY_PROBE")"
contains "works on a read-only root filesystem" "ID=1234:2345" "$output"
fresh_mounts romedia
output="$(docker run --rm "${ENTRYPOINT_ARGS[@]}" -v "$DATA:/data" -v "$MEDIA:/media:ro" -e PUID=1234 -e PGID=2345 "$IMAGE" sh -c "$IDENTITY_PROBE" 2>&1)"
contains "works with read-only media" "ID=1234:2345" "$output"
fresh_mounts dockeruser
output="$(run_in_container --user 1234:2345 -- sh -c "$IDENTITY_PROBE")"
contains "docker --user is respected without root" "ID=1234:2345" "$output"
fresh_mounts conflict
output="$(run_in_container --user 1234:2345 -e PUID=4321 -- sh -c "$IDENTITY_PROBE")"
contains "a PUID that --user prevents is reported" "PUID" "$output"

echo "umask still applies"
fresh_mounts mask
output="$(run_in_container -e PUID=1234 -e PGID=2345 -e UMASK=027 -- sh -c 'touch /data/m; stat -c MODE=%a /data/m')"
contains "new files follow UMASK" "MODE=640" "$output"

if [ "$FAILURES" -gt 0 ]; then
    echo; echo "FAILED ($FAILURES)"; exit 1
fi
echo; echo "OK — the container runs as the identity it was asked to use."
