#!/usr/bin/env bash
# Copy the 18 cluster of one volume into a new 19 volume and prove both equal. (The image refuses
# to initialise 19 in a volume that holds 18.) The caller has stopped every container that uses
# the 18 volume; its server runs here with no network, no archiving and read-only transactions.
# Any failure leaves 18 as the cluster to start again and removes the new volume. Runbook: docs/runbooks/postgres-major-upgrade.md
set -euo pipefail

(($# == 2)) && [[ "$1" =~ ^bfx[a-z0-9_-]+$ && "$2" =~ ^bfx[a-z0-9_-]+$ && "$1" != "$2" ]] \
  || { echo "usage: upgrade.sh <18 volume> <new 19 volume>" >&2; exit 2; }
OLD_VOLUME="$1"
NEW_VOLUME="$2"
CREATED=0
OLD_IMAGE="${BFX_PG_OLD_IMAGE:-bfx-postgres:18}"
NEW_IMAGE="${BFX_PG_NEW_IMAGE:-bfx-postgres:19}"
RUN="bfx-pgupgrade-$$"
OLD="$RUN-old"
NEW="$RUN-new"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

step() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$1"; }
cleanup() {
  docker stop -t 120 "$NEW" "$OLD" >/dev/null 2>&1 || true
  docker rm "$NEW" "$OLD" >/dev/null 2>&1 || true
  docker volume rm "$RUN-sock" "$RUN-dump" >/dev/null 2>&1 || true
  ((CREATED == 0)) || docker volume rm "$NEW_VOLUME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

wait_ready() {
  for _ in $(seq 1 120); do
    [[ "$(docker inspect -f '{{.State.Running}}' "$1")" == true ]] || break
    # The init server of a new cluster listens on the socket too; only PID 1 being postgres
    # means the real server is up.
    if docker exec "$1" sh -c 'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U bfx -d postgres'; then
      return 0
    fi
    sleep 1
  done
  docker logs --tail 20 "$1" >&2
  return 1
}

[[ -z "$(docker ps -q --filter "volume=$OLD_VOLUME")" ]] || { echo "volume_in_use" >&2; exit 2; }
docker volume inspect "$OLD_VOLUME" >/dev/null
! docker volume inspect "$NEW_VOLUME" >/dev/null 2>&1 || { echo "new_volume_exists" >&2; exit 2; }
docker run --rm --network none -v "$OLD_VOLUME:/v:ro" --entrypoint sh "$OLD_IMAGE" -c \
  'test -f /v/18/docker/PG_VERSION && test ! -e /v/18/docker/postmaster.pid' \
  || { echo "volume_not_ready: needs a cleanly stopped 18" >&2; exit 2; }
docker volume create "$NEW_VOLUME" >/dev/null
CREATED=1

docker volume create "$RUN-sock" >/dev/null
docker volume create "$RUN-dump" >/dev/null
docker run --rm --network none -v "$RUN-sock:/s" -v "$RUN-dump:/d" --entrypoint chown "$NEW_IMAGE" 70:70 /s /d

step "start 18 read-only"
docker run -d --name "$OLD" --network none --shm-size 1g -v "$OLD_VOLUME:/var/lib/postgresql" \
  -v "$RUN-sock:/var/run/postgresql" "$OLD_IMAGE" postgres \
  -c listen_addresses= -c archive_mode=off -c default_transaction_read_only=on >/dev/null
wait_ready "$OLD"

step "init 19"
docker run -d --name "$NEW" --network none --shm-size 1g -v "$NEW_VOLUME:/var/lib/postgresql" \
  -v "$RUN-sock:/old:ro" -v "$RUN-dump:/dump" \
  -e POSTGRES_USER=bfx -e POSTGRES_DB=postgres -e POSTGRES_PASSWORD="$(openssl rand -hex 24)" \
  "$NEW_IMAGE" postgres -c listen_addresses= -c archive_mode=off \
  -c shared_preload_libraries=pg_stat_statements >/dev/null
wait_ready "$NEW"

step "dump 18"
docker exec -u postgres "$NEW" sh -ec '
  pg_dumpall -h /old -U bfx --globals-only --restrict-key=bfx > /dump/globals.sql
  pg_dump -h /old -U bfx -d bfx --create -Fd -j 4 --no-sync -f /dump/bfx'
step "restore into 19"
# initdb made the bfx role; its password and attributes follow in the ALTER ROLE.
docker exec -u postgres "$NEW" sh -ec '
  grep -v "^CREATE ROLE bfx;$" /dump/globals.sql | psql -X -q -v ON_ERROR_STOP=1 -U bfx -d postgres
  pg_restore -U bfx -d postgres --create --exit-on-error -j 4 /dump/bfx'
step "analyze 19"
docker exec -u postgres "$NEW" vacuumdb -q -U bfx --all --analyze-only -j 4
step "compare"
python3 "$SCRIPT_DIR/compare_clusters.py" "$NEW" --old-host /old --new-host /var/run/postgresql
step "stop both"
docker stop -t 120 "$NEW" >/dev/null
docker stop -t 120 "$OLD" >/dev/null
CREATED=0
step "done: $NEW_VOLUME holds 19, $OLD_VOLUME still holds 18"
