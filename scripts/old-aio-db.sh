#!/usr/bin/env bash
# Start the OLD Nextcloud AIO PostgreSQL database in a temporary, read-only-use
# container so ncmigrate can read it. The original volume is never modified:
# its files are copied to a work directory first.
#
#   scripts/old-aio-db.sh start     # start temp DB on 127.0.0.1:55432
#   scripts/old-aio-db.sh status
#   scripts/old-aio-db.sh stop      # remove container, keep copied data
#   scripts/old-aio-db.sh purge     # remove container and copied data
#
# Environment:
#   OLD_AIO_VOLUMES  directory containing the old volumes (default /var/lib/docker/volumes)
#   WORK_DIR         where the DB copy lives (default /srv/ncmigrate-olddb)
#   PORT             host port (default 55432, bound to 127.0.0.1 only)
#   MODE             auto | raw | dump   (auto: raw data files if present, else SQL dump)
#   PG_DUMP_IMAGE    image used in dump mode (default postgres:16-alpine)
set -euo pipefail

VOLUMES="${OLD_AIO_VOLUMES:-/var/lib/docker/volumes}"
WORK="${WORK_DIR:-/srv/ncmigrate-olddb}"
PORT="${PORT:-55432}"
MODE="${MODE:-auto}"
NAME="ncmigrate-old-db"
CONFIG_PHP="$VOLUMES/nextcloud_aio_nextcloud/_data/config/config.php"

die() { echo "ERROR: $*" >&2; exit 1; }
php_val() { grep -oP "'$1'\s*=>\s*'\K[^']*" "$CONFIG_PHP" | head -n1; }

wait_ready() {
  echo -n "Waiting for PostgreSQL "
  for _ in $(seq 1 120); do
    if docker exec "$NAME" pg_isready -q -h 127.0.0.1 >/dev/null 2>&1; then echo " ready."; return 0; fi
    echo -n "."; sleep 1
  done
  echo; docker logs --tail 50 "$NAME"; die "database did not become ready"
}

start() {
  [ -f "$CONFIG_PHP" ] || die "config.php not found at $CONFIG_PHP (set OLD_AIO_VOLUMES)"
  docker ps -a --format '{{.Names}}' | grep -qx "$NAME" && die "$NAME already exists (run '$0 stop' first)"
  local dbname dbuser
  dbname="$(php_val dbname)"; dbuser="$(php_val dbuser)"
  [ -n "$dbname" ] && [ -n "$dbuser" ] || die "could not read dbname/dbuser from $CONFIG_PHP"

  local pgsrc pgver_file="" dump=""
  pgsrc="$VOLUMES/nextcloud_aio_database/_data"
  [ -d "$pgsrc" ] && pgver_file="$(find "$pgsrc" -maxdepth 2 -name PG_VERSION -print -quit)"
  [ -d "$VOLUMES/nextcloud_aio_database_dump/_data" ] && \
    dump="$(find "$VOLUMES/nextcloud_aio_database_dump/_data" -maxdepth 1 -name '*.sql' -print -quit)"

  if [ "$MODE" = auto ]; then
    if [ -n "$pgver_file" ]; then MODE=raw; elif [ -n "$dump" ]; then MODE=dump; else
      die "neither PostgreSQL data (PG_VERSION) nor a *.sql dump found under $VOLUMES"; fi
  fi

  mkdir -p "$WORK"
  printf 'local all all trust\nhost all all 0.0.0.0/0 trust\nhost all all ::/0 trust\n' > "$WORK/pg_hba.conf"
  chmod 644 "$WORK/pg_hba.conf"

  if [ "$MODE" = raw ]; then
    [ -n "$pgver_file" ] || die "no PG_VERSION found under $pgsrc"
    local pgdata ver
    pgdata="$(dirname "$pgver_file")"; ver="$(cat "$pgver_file")"
    echo "Old AIO database: PostgreSQL $ver data files in $pgdata"
    if [ ! -f "$WORK/pgdata/PG_VERSION" ]; then
      echo "Copying database files to $WORK/pgdata (original stays untouched) ..."
      mkdir -p "$WORK/pgdata"
      cp -a "$pgdata/." "$WORK/pgdata/"
      rm -f "$WORK/pgdata/postmaster.pid"
    fi
    docker run -d --name "$NAME" -p "127.0.0.1:$PORT:5432" \
      -v "$WORK/pgdata:/var/lib/postgresql/data" \
      -v "$WORK/pg_hba.conf:/etc/ncmigrate_hba.conf:ro" \
      "postgres:${ver}-alpine" postgres -c hba_file=/etc/ncmigrate_hba.conf -c listen_addresses='*' >/dev/null
    wait_ready
  else
    [ -n "$dump" ] || die "no *.sql dump found in nextcloud_aio_database_dump"
    local image="${PG_DUMP_IMAGE:-postgres:16-alpine}"
    echo "Restoring SQL dump $dump into $image (dump is only as current as the last clean AIO shutdown!)"
    docker run -d --name "$NAME" -p "127.0.0.1:$PORT:5432" \
      -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_USER=postgres -e POSTGRES_DB=postgres \
      "$image" >/dev/null
    wait_ready
    docker exec "$NAME" psql -q -U postgres -c "CREATE ROLE \"$dbuser\" LOGIN;" \
      -c "CREATE DATABASE \"$dbname\" OWNER \"$dbuser\";"
    docker exec -i "$NAME" psql -q -U postgres -d "$dbname" -v ON_ERROR_STOP=0 < "$dump" >/dev/null
  fi

  echo
  echo "Old database is reachable at 127.0.0.1:$PORT (database '$dbname', user '$dbuser', trust auth, localhost only)."
  docker exec "$NAME" psql -U "$dbuser" -d "$dbname" -tAc \
    "SELECT 'Nextcloud version: ' || configvalue FROM oc_appconfig WHERE appid='core' AND configkey='installedversion'" \
    || true
}

case "${1:-}" in
  start)  start ;;
  status) docker ps -a --filter "name=^${NAME}$" ;;
  stop)   docker rm -f "$NAME" >/dev/null && echo "Removed $NAME (data copy kept in $WORK)" ;;
  purge)  docker rm -f "$NAME" >/dev/null 2>&1 || true; rm -rf "$WORK"; echo "Removed $NAME and $WORK" ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
