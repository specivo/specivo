#!/usr/bin/env bash
# Move the bundled PostgreSQL database to a newer major version.
#
#   scripts/pg-upgrade.sh [--from IMAGE] [--yes] IMAGE
#
# IMAGE is the new database image, for example pgvector/pgvector:pg19. Run it
# from the Specivo directory (the one with docker-compose.yml and .env), with
# the stack running on the old major. It:
#
#   1. checks that the new major is newer, that no cluster of it exists yet and
#      that the disk has room for a dump and a second copy of the database;
#   2. stops the app containers (nginx, api, Celery) and keeps `db` running;
#   3. dumps the roles (pg_dumpall --roles-only) and the database (pg_dump,
#      custom format) into <data>/postgresql/pg-upgrade/;
#   4. starts the new major on its own directory (<data>/postgresql/<new>/
#      upgrade-staging), restores the roles and the dump, runs ANALYZE;
#   5. compares the row count of every table and the Alembic revision between
#      the old and the new database, and runs Specivo's database check against
#      the new one. Any difference stops the script with nothing switched;
#   6. moves the new cluster to <data>/postgresql/<new>/docker, sets
#      SPECIVO_PG_IMAGE in .env, starts the stack and rebuilds the search index.
#
# The old cluster (<data>/postgresql/<old>/docker) is only read, never changed:
# it is the way back. Safe to run again after a failure: it starts over from a
# fresh dump, or, when the new cluster is already in place, finishes the last
# step. See "Upgrading PostgreSQL" in the guide's Upgrading page.
# The sh -c '...' bodies below are expanded by the container's shell, not this one.
# shellcheck disable=SC2016
set -euo pipefail

GUIDE_URL="https://specivo.io/docs/specivo/install/upgrading/#upgrading-postgresql"
BASE=/var/lib/postgresql
WORK="$BASE/pg-upgrade"
APP_SERVICES="nginx api celery-worker celery-embeddings celery-media celery-beat"

TARGET=""
FROM=""
ASSUME_YES=0

usage() {
    sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//'
    echo "See $GUIDE_URL"
}

say() { printf '==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        --from) FROM="${2:?--from needs an image}"; shift 2 ;;
        --yes | -y) ASSUME_YES=1; shift ;;
        -h | --help) usage; exit 0 ;;
        -*) usage >&2; die "unknown option: $1" ;;
        *) [ -z "$TARGET" ] || die "only one image, please"; TARGET="$1"; shift ;;
    esac
done
[ -n "$TARGET" ] || { usage >&2; exit 2; }

# The Specivo directory: the parent of scripts/.
cd "$(dirname "$0")/.."
[ -f docker-compose.yml ] || die "no docker-compose.yml in $(pwd)"
[ -f .env ] || die "no .env in $(pwd)"
if [ -n "${SPECIVO_PG_IMAGE:-}" ]; then
    die "SPECIVO_PG_IMAGE is set in your shell. Unset it: the script reads and writes it in .env."
fi

dc() { docker compose "$@"; }
services="$(dc config --services)"
has_service() {
    case "
$services
" in *"
$1
"*) return 0 ;; esac
    return 1
}
EXTERNAL_GUIDE_URL="https://specivo.io/docs/specivo/install/configuration/#upgrading-an-external-database"
has_service db || die "this compose project has no bundled db service; with your own database, upgrade it with its own tools. See $EXTERNAL_GUIDE_URL"
# A DATABASE_URL of your own (in the shell or .env) means the bundled db, even if
# it is still defined, is not the database Specivo uses.
db_url="${DATABASE_URL:-$(sed -n 's/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}DATABASE_URL=//p' .env | tail -n 1 | tr -d "\"'")}"
case "$db_url" in
    "" | *@db:* | *@db/*) ;;
    *) die "DATABASE_URL names your own database, not the bundled db, so there is nothing here to upgrade. Upgrade it with its own tools. See $EXTERNAL_GUIDE_URL" ;;
esac

project="$(dc config | sed -n 's/^name: //p' | head -n 1)"
[ -n "$project" ] || die "could not read the compose project name"
STAGE="${project}-pg-upgrade"

app_running=""
for s in $APP_SERVICES; do
    has_service "$s" && app_running="$app_running $s"
done

# Runs in the old db container: as root, or psql as the postgres OS user over
# the local socket (no password needed inside the container).
db_root() { dc exec -T -u root db "$@"; }
db_sql() { dc exec -T -u postgres db psql -X -q -v ON_ERROR_STOP=1 -tA -U "$PGU" -d "${2:-$PGD}" -c "$1"; }
stage_sql() { docker exec -u postgres "$STAGE" psql -X -q -v ON_ERROR_STOP=1 -tA -U "$PGU" -d "${2:-$PGD}" -c "$1"; }

image_major() {
    docker run --rm --entrypoint postgres "$1" -V | sed -n 's/^[^0-9]*\([0-9][0-9]*\).*/\1/p'
}

set_env_image() {
    # Replace (or add) SPECIVO_PG_IMAGE in .env, keeping the file's owner and mode.
    # A fresh run saves the file first (.env.before-pg-upgrade).
    tmp="$(mktemp)"
    awk -v img="$1" '
        /^[[:space:]]*SPECIVO_PG_IMAGE=/ { if (!done) print "SPECIVO_PG_IMAGE=" img; done = 1; next }
        { print }
        END { if (!done) print "SPECIVO_PG_IMAGE=" img }
    ' .env >"$tmp"
    cat "$tmp" >.env
    rm -f "$tmp"
}

# Row count of every table, one "schema.table|count" line each, then the Alembic revision.
# Sorted bytewise, so both servers sort alike whatever their collation library.
COUNT_SQL="SELECT l FROM (SELECT n.nspname || '.' || c.relname || '|' ||
  (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I.%I', n.nspname, c.relname), false, true, '')))[1]::text AS l
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%') t
  ORDER BY l COLLATE \"C\""
SEQ_SQL="SELECT l FROM (SELECT schemaname || '.' || sequencename || '|' || coalesce(last_value::text, '') AS l
  FROM pg_sequences) t ORDER BY l COLLATE \"C\""
REV_SQL="SELECT coalesce(string_agg(version_num, ',' ORDER BY version_num), '') FROM alembic_version"

tmpdir="$(mktemp -d)"
app_stopped=0
switched=0
cleanup() {
    rc=$?
    rm -rf "$tmpdir"
    if [ "$rc" != 0 ] && [ "$app_stopped" = 1 ] && [ "$switched" = 0 ]; then
        echo "Your PostgreSQL ${OLD:-old} database is as it was. To start Specivo on it again: docker compose up -d" >&2
    fi
    # A staging server left running by a failed run is stopped; its files stay
    # until the next run replaces them.
    docker rm -f "$STAGE" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# --------------------------------------------------------------------------
# Old and new major.
# --------------------------------------------------------------------------
say "Reading the new image $TARGET"
docker image inspect "$TARGET" >/dev/null 2>&1 || docker pull "$TARGET" >/dev/null
NEW="$(image_major "$TARGET")"
[ -n "$NEW" ] || die "could not read the PostgreSQL version of $TARGET"

say "Starting the database on the current image"
if [ -n "$FROM" ]; then
    up_db() { SPECIVO_PG_IMAGE="$FROM" dc up -d --wait --wait-timeout 120 db; }
else
    up_db() { dc up -d --wait --wait-timeout 120 db; }
fi
up_db >/dev/null 2>&1 || die "the database does not start. If you already changed SPECIVO_PG_IMAGE in .env, set it back to the old image (or pass --from <old image>) and run the script again. See: docker compose logs db"

dbenv="$(dc exec -T db sh -c 'printf "%s\n%s\n" "${POSTGRES_USER:-postgres}" "${POSTGRES_DB:-${POSTGRES_USER:-postgres}}"')"
PGU="$(printf '%s\n' "$dbenv" | sed -n 1p)"
PGD="$(printf '%s\n' "$dbenv" | sed -n 2p)"
[ "$PGD" != "postgres" ] || die "POSTGRES_DB is 'postgres'; this script needs Specivo's database to have its own name."
# A staging server left by a failed run would show up as a second db container.
docker rm -f "$STAGE" >/dev/null 2>&1 || true
db_id="$(dc ps -q db | head -n 1)"
SOURCE_IMAGE="$(docker inspect -f '{{.Config.Image}}' "$db_id")"
OLD="$(db_sql "SELECT current_setting('server_version_num')::int / 10000")"
# The host directory mounted at /var/lib/postgresql, for messages.
HOSTDIR="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Source}}{{end}}{{end}}' "$db_id")"
HOSTDIR="${HOSTDIR:-<data dir>/postgresql}"

finish() {
    # The new cluster is in place: point .env at it, start everything, rebuild
    # the search index. Every step here is safe to repeat.
    say "Setting SPECIVO_PG_IMAGE=$TARGET in .env (the file before the upgrade is .env.before-pg-upgrade)"
    set_env_image "$TARGET"
    say "Starting Specivo on PostgreSQL $NEW"
    dc up -d --wait --wait-timeout 600 || die "the stack did not become healthy. See docker compose ps and docker compose logs; then run the script again."
    running="$(db_sql "SELECT current_setting('server_version_num')::int / 10000")"
    [ "$running" = "$NEW" ] || die "the database runs PostgreSQL $running, not $NEW"
    if has_service api; then
        say "Rebuilding the search index (PostgreSQL $NEW may stem words differently)"
        dc exec -T api python -m specivo.cli.reindex_fts || die "the search index rebuild failed. Run the script again, or: docker compose exec api python -m specivo.cli.reindex_fts"
    fi
    db_root sh -c 'touch "$1/done"' sh "$WORK"
}

print_after() {
    # $1: old major, $2: old image
    cat <<EOF

Done: Specivo runs on PostgreSQL $NEW.

Your PostgreSQL $1 cluster is unchanged in $HOSTDIR/$1, and the dump in
$HOSTDIR/pg-upgrade. Keep both until you have used Specivo on $NEW for a while.

To roll back (anything written since the upgrade is lost):
    docker compose stop $app_running
    set SPECIVO_PG_IMAGE=$2 in .env
    docker compose up -d

When you are sure, free the space (as root on the host):
    rm -rf $HOSTDIR/$1 $HOSTDIR/pg-upgrade
EOF
}

# --------------------------------------------------------------------------
# Already moved? Then only the last step may be missing.
# --------------------------------------------------------------------------
if [ "$OLD" = "$NEW" ]; then
    if db_root test -f "$WORK/switched" && ! db_root test -f "$WORK/done"; then
        switched=1
        say "The database already runs PostgreSQL $NEW; finishing the earlier run"
        prev_major="$(db_root cat "$WORK/from-major")"
        prev_image="$(db_root cat "$WORK/from-image")"
        finish
        print_after "$prev_major" "$prev_image"
        exit 0
    fi
    say "The database already runs PostgreSQL $NEW. Nothing to do."
    exit 0
fi
[ "$OLD" -lt "$NEW" ] || die "the database runs PostgreSQL $OLD, newer than $NEW. To go back after an upgrade, set SPECIVO_PG_IMAGE to the old image instead (see $GUIDE_URL)."

datadir="$(db_sql "SHOW data_directory")"
[ "$datadir" = "$BASE/$OLD/docker" ] || die "the database keeps its files in $datadir, not $BASE/$OLD/docker; this script handles the default layout only."

stop_app() {
    if [ -n "$app_running" ]; then
        say "Stopping the app containers:$app_running"
        app_stopped=1
        # shellcheck disable=SC2086 # a list of service names
        dc stop $app_running >/dev/null
    fi
}

if db_root test -s "$BASE/$NEW/docker/PG_VERSION"; then
    move_away="Move it away (for example rename $HOSTDIR/$NEW/docker to docker.old; keep it until you are sure) and run the script again."
    if db_root test -f "$WORK/done"; then
        die "$HOSTDIR/$NEW/docker holds the PostgreSQL $NEW database of an earlier upgrade, and Specivo has run on PostgreSQL $OLD since then: it lacks what was written after the rollback. $move_away"
    fi
    db_root test -f "$WORK/switched" || die "a PostgreSQL $NEW cluster already exists in $HOSTDIR/$NEW/docker. It was not made by this script. $move_away"
    # An earlier run moved the new cluster into place and stopped before the
    # end. It is only current if the old database has not changed since its dump.
    stop_app
    db_sql "$COUNT_SQL" >"$tmpdir/now-counts"
    db_sql "$SEQ_SQL" >"$tmpdir/now-seqs"
    db_sql "$REV_SQL" >"$tmpdir/now-rev"
    for f in counts seqs rev; do
        db_root cat "$WORK/old-$f" >"$tmpdir/saved-$f" 2>/dev/null || die "the earlier run left no record of the old database. $move_away"
        diff "$tmpdir/saved-$f" "$tmpdir/now-$f" >/dev/null ||
            die "the PostgreSQL $OLD database changed after the earlier run dumped it, so $HOSTDIR/$NEW/docker is out of date. $move_away"
    done
    say "The PostgreSQL $NEW cluster is already in place; finishing the earlier run"
    dc stop db >/dev/null
    # The old server ran after the switch, but wrote nothing (checked above):
    # mark the new cluster as the newer one, or the db service refuses it.
    SPECIVO_PG_IMAGE="$TARGET" dc run --rm --no-deps -T -u root --entrypoint touch db -c "$BASE/$NEW/docker/global/pg_control"
    switched=1
    finish
    print_after "$OLD" "$SOURCE_IMAGE"
    exit 0
fi
if db_root test -d "$BASE/$NEW/docker" && [ -n "$(db_root ls -A "$BASE/$NEW/docker")" ]; then
    die "$HOSTDIR/$NEW/docker is not empty but holds no cluster; move it away first."
fi

# --------------------------------------------------------------------------
# Room on the disk: a dump plus a second copy of the database.
# --------------------------------------------------------------------------
# Files of a failed earlier run are ours to replace; they must not count against the free space.
db_root rm -rf "$BASE/$NEW/upgrade-staging"
# du may complain about files the running server removes meanwhile.
used_kb="$({ db_root du -sk "$BASE/$OLD/docker" 2>/dev/null || true; } | awk '{print $1}')"
free_kb="$({ db_root df -Pk "$BASE" || true; } | awk 'NR == 2 {print $4}')"
case "$used_kb$free_kb" in "" | *[!0-9]*) die "could not measure the disk space (du: '$used_kb', df: '$free_kb')" ;; esac
[ -n "$used_kb" ] && [ -n "$free_kb" ] || die "could not measure the disk space"
need_kb=$((used_kb * 2 + 512 * 1024))
say "PostgreSQL $OLD -> $NEW. Database files: $((used_kb / 1024)) MB, free: $((free_kb / 1024)) MB, needed: $((need_kb / 1024)) MB"
[ "$free_kb" -ge "$need_kb" ] || die "not enough free disk space in the data directory: $((need_kb / 1024)) MB needed, $((free_kb / 1024)) MB free."

others="$(db_sql "SELECT string_agg(datname, ', ') FROM pg_database WHERE NOT datistemplate AND datname NOT IN ('postgres', '$PGD')" postgres)"
[ -z "$others" ] || warn "the cluster also holds the database(s) $others; only $PGD is moved."
custom="$(db_sql "SELECT count(*) FROM pg_file_settings WHERE sourcefile LIKE '%postgresql.auto.conf'")"
[ "$custom" = 0 ] || warn "the old server has settings from ALTER SYSTEM (postgresql.auto.conf). The new server starts with the image's defaults: set them again after the upgrade. The same goes for hand edits to postgresql.conf or pg_hba.conf."

if [ "$ASSUME_YES" != 1 ]; then
    printf 'Specivo will be offline until the script ends (your old data stays as it is). Continue? [y/N] '
    read -r answer || answer=""
    case "$answer" in y | Y | yes | YES) ;; *) die "stopped; nothing was changed." ;; esac
fi

started_at="$(date +%s)"

# --------------------------------------------------------------------------
# Stop the app, dump the old database.
# --------------------------------------------------------------------------
stop_app
cp -p .env .env.before-pg-upgrade

say "Dumping PostgreSQL $OLD into $HOSTDIR/pg-upgrade"
db_root sh -c 'mkdir -p "$1" && chown postgres:postgres "$1" && chmod 700 "$1" && rm -f "$1/switched" "$1/done" "$1/db.dump.partial"' sh "$WORK"
db_sql "$COUNT_SQL" >"$tmpdir/old-counts"
db_sql "$SEQ_SQL" >"$tmpdir/old-seqs"
db_sql "$REV_SQL" >"$tmpdir/old-rev"
[ -s "$tmpdir/old-rev" ] || die "the old database has no Alembic revision; is it a Specivo database?"
for f in counts seqs rev; do
    db_root sh -c 'cat >"$1" && chmod 600 "$1"' sh "$WORK/old-$f" <"$tmpdir/old-$f"
done
locale="$(db_sql "SELECT pg_encoding_to_char(encoding) || '|' || datcollate || '|' || datctype || '|' || datlocprovider::text || '|' || coalesce(datlocale, '') FROM pg_database WHERE datname = current_database()")"
dc exec -T -u postgres db pg_dumpall -U "$PGU" --roles-only -f "$WORK/roles.sql"
dc exec -T -u postgres db pg_dump -U "$PGU" -d "$PGD" -Fc -f "$WORK/db.dump.partial"
db_root sh -c 'mv "$1/db.dump.partial" "$1/db.dump" && printf "%s\n" "$2" >"$1/from-major" && printf "%s\n" "$3" >"$1/from-image"' sh "$WORK" "$OLD" "$SOURCE_IMAGE"

# --------------------------------------------------------------------------
# Build the new cluster beside the old one and restore into it.
# --------------------------------------------------------------------------
encoding="$(printf '%s' "$locale" | cut -d'|' -f1)"
collate="$(printf '%s' "$locale" | cut -d'|' -f2)"
ctype="$(printf '%s' "$locale" | cut -d'|' -f3)"
provider="$(printf '%s' "$locale" | cut -d'|' -f4)"
loc="$(printf '%s' "$locale" | cut -d'|' -f5)"
initdb_args="--encoding=$encoding --lc-collate=$collate --lc-ctype=$ctype"
case "$provider" in
    i) initdb_args="$initdb_args --locale-provider=icu --icu-locale=$loc" ;;
    b) initdb_args="$initdb_args --locale-provider=builtin --builtin-locale=$loc" ;;
esac

say "Starting PostgreSQL $NEW in $HOSTDIR/$NEW/upgrade-staging"
docker rm -f "$STAGE" >/dev/null 2>&1 || true
db_root rm -rf "$BASE/$NEW/upgrade-staging"
SPECIVO_PG_IMAGE="$TARGET" dc run -d --no-deps --name "$STAGE" \
    -e PGDATA="$BASE/$NEW/upgrade-staging" -e POSTGRES_INITDB_ARGS="$initdb_args" db postgres >/dev/null
# Not the service's restart policy: after a reboot it must not come back.
docker update --restart=no "$STAGE" >/dev/null
# The image's first start runs a temporary server on the socket only; the real
# one listens on TCP, so wait for that.
for _ in $(seq 1 120); do
    [ "$(docker inspect -f '{{.State.Running}}' "$STAGE" 2>/dev/null)" = true ] || {
        docker logs --tail 30 "$STAGE" >&2 || true
        die "PostgreSQL $NEW stopped during its first start (log above). Nothing was switched."
    }
    # grep without -q reads the whole log: with pipefail, -q could fail the pipe early.
    if docker logs "$STAGE" 2>&1 | grep 'PostgreSQL init process complete' >/dev/null &&
        docker exec "$STAGE" pg_isready -q -h 127.0.0.1 -U "$PGU" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
docker exec "$STAGE" pg_isready -q -h 127.0.0.1 -U "$PGU" >/dev/null 2>&1 || die "PostgreSQL $NEW did not start within 2 minutes. Nothing was switched."

say "Restoring the roles and the database"
# Without ON_ERROR_STOP psql goes on after an SQL error (the bootstrap role
# exists already) and exits non-zero only when it cannot run at all.
rc=0
docker exec -u postgres "$STAGE" psql -X -U "$PGU" -d postgres -f "$WORK/roles.sql" >"$tmpdir/roles.log" 2>&1 || rc=$?
if [ "$rc" != 0 ] || grep -E 'ERROR|FATAL|error:' "$tmpdir/roles.log" | grep -v 'already exists' >&2; then
    cat "$tmpdir/roles.log" >&2
    die "restoring the roles failed (above). Nothing was switched."
fi
stage_sql "DROP DATABASE IF EXISTS \"$PGD\"" postgres
docker exec -u postgres "$STAGE" pg_restore -U "$PGU" -d postgres --create --exit-on-error "$WORK/db.dump" ||
    die "the restore failed (above). Nothing was switched."
say "Running ANALYZE"
stage_sql "ANALYZE"

# --------------------------------------------------------------------------
# Compare before switching.
# --------------------------------------------------------------------------
say "Comparing row counts and the Alembic revision"
stage_sql "$COUNT_SQL" >"$tmpdir/new-counts"
stage_sql "$SEQ_SQL" >"$tmpdir/new-seqs"
stage_sql "$REV_SQL" >"$tmpdir/new-rev"
if ! diff "$tmpdir/old-counts" "$tmpdir/new-counts" >&2; then
    die "row counts differ between PostgreSQL $OLD and $NEW (above, < old, > new). Nothing was switched."
fi
if ! diff "$tmpdir/old-seqs" "$tmpdir/new-seqs" >&2; then
    die "sequence values differ between PostgreSQL $OLD and $NEW (above). Nothing was switched."
fi
if ! diff "$tmpdir/old-rev" "$tmpdir/new-rev" >&2; then
    die "the Alembic revision differs between PostgreSQL $OLD and $NEW. Nothing was switched."
fi
say "$(wc -l <"$tmpdir/old-counts" | tr -d ' ') tables match; Alembic revision $(cat "$tmpdir/old-rev")"

if has_service api; then
    say "Running Specivo's database check against PostgreSQL $NEW"
    # The app's own DATABASE_URL, pointed at the staging server.
    rc=0
    dc run --rm --no-deps -T --entrypoint sh api -c '
        u="$(printf "%s" "$DATABASE_URL" | sed "s#@db:5432/#@$1:5432/#")"
        case "$u" in *"@$1:5432/"*) ;; *) exit 3 ;; esac
        exec python -m specivo.cli.db_check --database-url "$u"' sh "$STAGE" || rc=$?
    case "$rc" in
        0) ;;
        3) warn "DATABASE_URL does not name the bundled db; skipped the database check." ;;
        *) die "the database check refused PostgreSQL $NEW (above). Nothing was switched." ;;
    esac
fi

# --------------------------------------------------------------------------
# Switch: the new cluster takes its final place. The old one stays as it is.
# --------------------------------------------------------------------------
say "Switching to PostgreSQL $NEW"
# The old server stops first: the db service refuses to start a newer major
# when an older one was used after it (see docker-compose.yml).
dc stop db >/dev/null
docker stop -t 120 "$STAGE" >/dev/null
docker rm "$STAGE" >/dev/null
# The marker comes first: a run that stops between the two finds the staging
# directory still there and starts over, which removes the marker.
SPECIVO_PG_IMAGE="$TARGET" dc run --rm --no-deps -T -u root --entrypoint sh db -c '
    set -e
    touch "$2/switched"
    if [ -d "$1/docker" ]; then rmdir "$1/docker"; fi
    mv "$1/upgrade-staging" "$1/docker"' sh "$BASE/$NEW" "$WORK"
switched=1
# Only for tests/compose/pg_upgrade_smoke.sh: stop here to exercise a rerun.
[ "${SPECIVO_PG_UPGRADE_TEST_STOP_AFTER_SWITCH:-}" != 1 ] || die "stopped after the switch (test hook)"

finish
ended_at="$(date +%s)"
say "Specivo was offline for $((ended_at - started_at)) s"
print_after "$OLD" "$SOURCE_IMAGE"
