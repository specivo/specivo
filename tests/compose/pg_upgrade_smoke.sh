#!/usr/bin/env bash
# Compose smoke test for scripts/pg-upgrade.sh.
#
# Installs the default stack in a scratch directory (like a user's install:
# docker-compose.yml, nginx/, scripts/pg-upgrade.sh, .env) on the old
# PostgreSQL major, seeds data, then checks that:
#   1. changing SPECIVO_PG_IMAGE by hand is refused and creates no new cluster;
#   2. pg-upgrade.sh moves the data to the new major: same row counts and
#      Alembic revision, the search index rebuilt with the new stems, the old
#      cluster left in place, .env pointing at the new image;
#   3. running it again does nothing;
#   4. setting the old image back starts the old data (the rollback);
#   5. after the rollback, neither a hand change nor the script brings back the
#      now out-of-date new cluster.
#
#   SPECIVO_VERSION=<tag of the built specivo/specivo images (with a matching -media tag)> tests/compose/pg_upgrade_smoke.sh
#
# Optional: SPECIVO_IMAGE, OLD_PG_IMAGE (pgvector/pgvector:pg18),
# NEW_PG_IMAGE (pgvector/pgvector:pg19), SMOKE_PROJECT, SMOKE_PORT (9947),
# SMOKE_SUBNET_PREFIX (10.213.49), KEEP=1 to leave the stack up.
set -euo pipefail

: "${SPECIVO_VERSION:?set SPECIVO_VERSION to the tag of the image to test}"
SPECIVO_IMAGE="${SPECIVO_IMAGE:-specivo/specivo}"
OLD_PG="${OLD_PG_IMAGE:-pgvector/pgvector:pg18}"
NEW_PG="${NEW_PG_IMAGE:-pgvector/pgvector:pg19}"
PROJECT="${SMOKE_PROJECT:-specivo-pgup-smoke}"
PORT="${SMOKE_PORT:-9947}"
NET="${SMOKE_SUBNET_PREFIX:-10.213.49}"

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/specivo-pgup.XXXXXX")"

say() { printf '\n### %s\n' "$*"; }
fail() {
    printf 'SMOKE FAILED: %s\n' "$*" >&2
    exit 1
}

# nginx serves /health/ only to internal addresses, so ask it from inside the nginx
# container (on Docker Desktop host requests do not come from one), and check that
# the published port answers too.
healthy() {
    for _ in $(seq 1 20); do
        if docker compose exec -T nginx wget -qO- http://127.0.0.1/health/ >/dev/null 2>&1 &&
            curl --fail --silent --show-error -o /dev/null "http://localhost:$PORT/"; then
            return 0
        fi
        sleep 3
    done
    return 1
}

cleanup() {
    rc=$?
    cd "$WORKDIR"
    if [ "$rc" != 0 ]; then
        docker compose ps -a || true
        docker compose logs --tail 80 db api || true
    fi
    if [ "${KEEP:-0}" = 1 ]; then
        echo "Left running in $WORKDIR"
        return
    fi
    docker compose down -v --remove-orphans >/dev/null 2>&1 || true
    # The database files belong to the container's postgres user.
    docker run --rm --entrypoint rm -v "$WORKDIR:/w" "$OLD_PG" -rf /w/data >/dev/null 2>&1 || true
    rm -rf "$WORKDIR"
}
trap cleanup EXIT

mkdir -p "$WORKDIR/scripts"
cp "$ROOT/docker-compose.yml" "$WORKDIR/"
cp -R "$ROOT/nginx" "$WORKDIR/"
cp "$ROOT/scripts/pg-upgrade.sh" "$WORKDIR/scripts/"
cd "$WORKDIR"
cat >.env <<EOF
COMPOSE_PROJECT_NAME=$PROJECT
SPECIVO_IMAGE=$SPECIVO_IMAGE
SPECIVO_VERSION=$SPECIVO_VERSION
SPECIVO_PORT=$PORT
SPECIVO_DATA_DIR=$WORKDIR/data
SPECIVO_PROXY_SUBNET=$NET.0/29
SPECIVO_PROXY_IP_RANGE=$NET.4/30
SPECIVO_NGINX_IP=$NET.2
SECRET_KEY=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 24)
VALKEY_PASSWORD=$(openssl rand -hex 24)
MEDIA_VALKEY_PASSWORD=$(openssl rand -hex 24)
SPECIVO_PG_IMAGE=$OLD_PG
EOF

set_pg_image() {
    grep -v '^SPECIVO_PG_IMAGE=' .env >.env.tmp
    echo "SPECIVO_PG_IMAGE=$1" >>.env.tmp
    mv .env.tmp .env
}
sql() { docker compose exec -T -u postgres db psql -X -q -v ON_ERROR_STOP=1 -tA -U specivo -d specivo -c "$1"; }
major() { sql "SELECT current_setting('server_version_num')::int / 10000"; }
# The issue's stored search vector: 18 stems "organization" to 'organ', 19 to 'organiz'.
vector() { sql "SELECT search_vector::text FROM issues WHERE subject LIKE 'Organization chart%'"; }
APP="api celery-worker celery-embeddings celery-media celery-beat nginx"

say "Starting the stack on $OLD_PG"
docker compose up -d --wait --wait-timeout 300
old_major="$(major)"
docker compose exec -T api python - <"$ROOT/tests/compose/seed_pg_upgrade.py"
old_issues="$(sql "SELECT count(*) FROM issues")"
old_users="$(sql "SELECT count(*) FROM users")"
old_rev="$(sql "SELECT version_num FROM alembic_version")"
old_vector="$(vector)"
echo "PostgreSQL $old_major: issues=$old_issues users=$old_users alembic=$old_rev vector=$old_vector"
[ "$old_issues" -ge 1 ] || fail "seeding made no issue"
case "$old_vector" in *"'organ'"*) ;; *) fail "unexpected stems on $old_major: $old_vector" ;; esac

say "A plain image change is refused"
# shellcheck disable=SC2086 # a list of service names
docker compose stop $APP
set_pg_image "$NEW_PG"
if docker compose up -d --wait --wait-timeout 60 db; then
    fail "the database started on $NEW_PG without the upgrade script"
fi
docker compose logs db >db.log 2>&1
grep -q 'scripts/pg-upgrade.sh' db.log || fail "the refusal does not name the upgrade script"
new_major="$(docker run --rm --entrypoint postgres "$NEW_PG" -V | sed -n 's/^[^0-9]*\([0-9][0-9]*\).*/\1/p')"
if docker run --rm --entrypoint sh -v "$WORKDIR/data/postgresql:/p:ro" "$OLD_PG" -c "test -e /p/$new_major/docker/PG_VERSION"; then
    fail "a PostgreSQL $new_major cluster was created"
fi
set_pg_image "$OLD_PG"
docker compose up -d --wait --wait-timeout 300
[ "$(sql "SELECT count(*) FROM issues")" = "$old_issues" ] || fail "data changed after going back"

say "Upgrading with scripts/pg-upgrade.sh, stopping right after the switch"
t0="$(date +%s)"
if SPECIVO_PG_UPGRADE_TEST_STOP_AFTER_SWITCH=1 scripts/pg-upgrade.sh --yes "$NEW_PG" 2>&1 | tee run1.log; then
    fail "the test hook did not stop the script"
fi
grep -q 'stopped after the switch' run1.log || fail "the script stopped before the switch"
t1="$(date +%s)"
grep -qx "SPECIVO_PG_IMAGE=$OLD_PG" .env || fail ".env changed before the end"

say "Running it again finishes the upgrade"
scripts/pg-upgrade.sh --yes "$NEW_PG" | tee run1b.log
grep -q 'finishing the earlier run' run1b.log || fail "the second run did not resume"

[ "$(major)" = "$new_major" ] || fail "the database does not run PostgreSQL $new_major"
[ "$(sql "SELECT count(*) FROM issues")" = "$old_issues" ] || fail "issue count differs"
[ "$(sql "SELECT count(*) FROM users")" = "$old_users" ] || fail "user count differs"
[ "$(sql "SELECT version_num FROM alembic_version")" = "$old_rev" ] || fail "Alembic revision differs"
new_vector="$(vector)"
case "$new_vector" in *"'organiz'"*) ;; *) fail "the search index was not rebuilt: $new_vector" ;; esac
hits="$(sql "SELECT count(*) FROM issues WHERE search_vector @@ plainto_tsquery('english', 'organization')")"
[ "$hits" = 1 ] || fail "a search for 'organization' finds $hits issues"
grep -qx "SPECIVO_PG_IMAGE=$NEW_PG" .env || fail ".env does not name $NEW_PG"
docker run --rm --entrypoint sh -v "$WORKDIR/data/postgresql:/p:ro" "$OLD_PG" -c "test -s /p/$old_major/docker/PG_VERSION" ||
    fail "the old cluster is gone"
healthy || fail "Specivo did not answer /health/ (inside nginx) and / (published port)"
echo "PostgreSQL $new_major: vector=$new_vector"
docker run --rm --entrypoint du -v "$WORKDIR/data/postgresql:/p:ro" "$OLD_PG" -sh "/p/$old_major" "/p/$new_major" /p/pg-upgrade
echo "Upgrade up to the switch took $((t1 - t0)) s"

say "Running the script again does nothing"
scripts/pg-upgrade.sh --yes "$NEW_PG" | tee run2.log
grep -q 'Nothing to do' run2.log || fail "the second run did not stop"

say "Rolling back to $OLD_PG"
# shellcheck disable=SC2086 # a list of service names
docker compose stop $APP
set_pg_image "$OLD_PG"
docker compose up -d --wait --wait-timeout 300
[ "$(major)" = "$old_major" ] || fail "rollback does not run PostgreSQL $old_major"
[ "$(sql "SELECT count(*) FROM issues")" = "$old_issues" ] || fail "rollback lost issues"

say "After the rollback the out-of-date $NEW_PG cluster is not used"
sql "UPDATE issues SET subject = subject || ' (after rollback)' WHERE subject LIKE 'Organization chart%'" >/dev/null
# shellcheck disable=SC2086 # a list of service names
docker compose stop $APP db
set_pg_image "$NEW_PG"
if docker compose up -d --wait --wait-timeout 60 db; then
    fail "the out-of-date $NEW_PG cluster started after a rollback"
fi
docker compose logs db >db2.log 2>&1
grep -q 'was used after this' db2.log || fail "the refusal after a rollback does not explain itself"
set_pg_image "$OLD_PG"
docker compose up -d --wait --wait-timeout 300
if scripts/pg-upgrade.sh --yes "$NEW_PG" >run3.log 2>&1; then
    fail "the script reused the out-of-date cluster"
fi
grep -q 'earlier upgrade' run3.log || { cat run3.log; fail "the script did not explain the refusal"; }
grep -qx "SPECIVO_PG_IMAGE=$OLD_PG" .env || fail ".env was changed by the refused run"
[ "$(major)" = "$old_major" ] || fail "the refused run left the database on another major"

say "PostgreSQL upgrade smoke test passed"
