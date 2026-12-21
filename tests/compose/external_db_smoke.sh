#!/usr/bin/env bash
# Compose smoke test: Specivo on a PostgreSQL that is not the stack's own `db`.
#
# Starts a PostgreSQL server as a compose project of its own (the "external"
# database), with TLS required by pg_hba.conf and a certificate from a private
# CA. A superuser creates a role that is not a superuser, a database it owns,
# and the vector extension (pgvector is not a trusted extension). Then it
# installs the default stack in a scratch directory the way the guide says:
# DATABASE_URL in .env (a postgresql:// URL with libpq's sslmode=verify-full),
# PGSSLROOTCERT naming the CA file, and docker-compose.override.yml turning the
# bundled db off. It checks that:
#   1. the bundled db is neither defined nor started, and the stack comes up;
#   2. the database check passed for that role, which is not a superuser, and
#      the migrations created the trusted extensions as that role;
#   3. the api and both Celery workers connect over TLS with the CA;
#   4. the search index rebuild (the step after a major upgrade) runs;
#   5. the guide's backup and restore commands for an external database work
#      with that role;
#   6. a URL with a libpq TLS file option is refused with the variable to set;
#   7. scripts/pg-upgrade.sh refuses, since there is no bundled db.
#
#   SPECIVO_VERSION=<tag of the built specivo/specivo images (with a matching -media tag)> tests/compose/external_db_smoke.sh
#
# Optional: SPECIVO_IMAGE, EXT_PG_IMAGE (pgvector/pgvector:pg18), SMOKE_PROJECT,
# SMOKE_PORT (9948), SMOKE_SUBNET_PREFIX (10.213.50), KEEP=1 to leave it up.
set -euo pipefail

: "${SPECIVO_VERSION:?set SPECIVO_VERSION to the tag of the image to test}"
SPECIVO_IMAGE="${SPECIVO_IMAGE:-specivo/specivo}"
EXT_PG="${EXT_PG_IMAGE:-pgvector/pgvector:pg18}"
PROJECT="${SMOKE_PROJECT:-specivo-extdb-smoke}"
PORT="${SMOKE_PORT:-9948}"
NET="${SMOKE_SUBNET_PREFIX:-10.213.50}"
EXT_PROJECT="$PROJECT-pg"
EXT_NET="$PROJECT-extdb"

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/specivo-extdb.XXXXXX")"
APP_PW="$(openssl rand -hex 24)"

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
    if [ "$rc" != 0 ]; then
        (cd "$WORKDIR" && docker compose ps -a && docker compose logs --tail 80 api celery-worker) || true
        (cd "$WORKDIR/extdb" && docker compose logs --tail 40) || true
    fi
    if [ "${KEEP:-0}" = 1 ]; then
        echo "Left running in $WORKDIR"
        return
    fi
    (cd "$WORKDIR" && docker compose down -v --remove-orphans) >/dev/null 2>&1 || true
    (cd "$WORKDIR/extdb" && docker compose down -v --remove-orphans) >/dev/null 2>&1 || true
    # init-data gives the app's directories to uid 10001; remove them as root.
    docker run --rm --entrypoint rm -v "$WORKDIR:/w" "$EXT_PG" -rf /w/data >/dev/null 2>&1 || true
    rm -rf "$WORKDIR"
}
trap cleanup EXIT

# --------------------------------------------------------------------------
# The external database: its own compose project and network, TLS only.
# --------------------------------------------------------------------------
mkdir -p "$WORKDIR/certs" "$WORKDIR/extdb"
cd "$WORKDIR/certs"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=Specivo smoke CA" -keyout ca.key -out ca.crt 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=extdb" -keyout server.key -out server.csr 2>/dev/null
printf 'subjectAltName=DNS:extdb\n' >san.cnf
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 -extfile san.cnf -out server.crt 2>/dev/null
chmod 644 ca.crt server.crt server.key
rm -f ca.key server.csr
# No password-only connections without TLS: a client that skips TLS is rejected.
printf 'local all all trust\nhostssl all all all scram-sha-256\n' >pg_hba.conf

cd "$WORKDIR/extdb"
cat >docker-compose.yml <<EOF
name: $EXT_PROJECT
services:
  postgres:
    image: $EXT_PG
    environment:
      POSTGRES_PASSWORD: $(openssl rand -hex 24)
    volumes:
      - ../certs:/tls:ro
    entrypoint:
      - sh
      - -c
      - |
        install -o postgres -m 600 /tls/server.key /tmp/server.key
        install -o postgres -m 644 /tls/server.crt /tmp/server.crt
        install -o postgres -m 644 /tls/pg_hba.conf /tmp/pg_hba.conf
        exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/server.crt \\
          -c ssl_key_file=/tmp/server.key -c hba_file=/tmp/pg_hba.conf
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres -h 127.0.0.1"]
      interval: 2s
      retries: 30
    networks:
      extdb:
        aliases: [extdb]
networks:
  extdb:
    name: $EXT_NET
EOF
superuser_sql() { (cd "$WORKDIR/extdb" && docker compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -tA -U postgres "$@"); }
as_superuser() { superuser_sql -d specivo -c "$1"; }

say "Starting the external database ($EXT_PG)"
docker compose up -d --wait --wait-timeout 120
superuser_sql -d postgres <<SQL
CREATE ROLE specivo_app LOGIN PASSWORD '$APP_PW' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE DATABASE specivo OWNER specivo_app;
\c specivo
CREATE EXTENSION vector;
SQL
ext_major="$(as_superuser "SELECT current_setting('server_version_num')::int / 10000")"

# --------------------------------------------------------------------------
# The Specivo stack, set up as the guide says.
# --------------------------------------------------------------------------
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
VALKEY_PASSWORD=$(openssl rand -hex 24)
MEDIA_VALKEY_PASSWORD=$(openssl rand -hex 24)
DATABASE_URL=postgresql://specivo_app:$APP_PW@extdb:5432/specivo?sslmode=verify-full
PGSSLROOTCERT=/run/specivo/db-ca.crt
EOF
# The guide's override: the bundled db off, the CA file in the app containers.
# Joining the database's network stands in for a host name the containers resolve.
cat >docker-compose.override.yml <<EOF
services:
  db:
    profiles: [bundled-db]
  api:
    networks: [default, proxy, extdb]
    volumes: ["./certs/ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-worker:
    networks: [default, extdb]
    volumes: ["./certs/ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-embeddings:
    networks: [default, extdb]
    volumes: ["./certs/ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-beat:
    networks: [default, extdb]
    volumes: ["./certs/ca.crt:/run/specivo/db-ca.crt:ro"]
networks:
  extdb:
    name: $EXT_NET
    external: true
EOF

say "The bundled db is not part of the stack"
if docker compose config --services | grep -qx db; then
    fail "docker compose still lists the db service"
fi

say "Starting Specivo on the external database (PostgreSQL $ext_major)"
docker compose up -d --wait --wait-timeout 300
if docker compose ps -a --format '{{.Service}}' | grep -qx db; then
    fail "a bundled db container was created"
fi
docker compose logs api >api.log 2>&1
grep -q "Database check passed" api.log || fail "the api log does not show the database check passing"
grep -q "(role specivo_app)" api.log || fail "the database check did not run as specivo_app"
healthy || fail "Specivo did not answer /health/ (inside nginx) and / (published port)"

say "The role is not a superuser, and owns the extensions the migrations created"
[ "$(as_superuser "SELECT rolsuper FROM pg_roles WHERE rolname = 'specivo_app'")" = f ] || fail "specivo_app is a superuser"
owners="$(as_superuser "SELECT string_agg(extname || '=' || pg_get_userbyid(extowner), ',' ORDER BY extname) FROM pg_extension WHERE extname <> 'plpgsql'")"
echo "extensions: $owners"
[ "$owners" = "btree_gist=specivo_app,ltree=specivo_app,pg_trgm=specivo_app,vector=postgres" ] ||
    fail "unexpected extensions or owners: $owners"
[ -n "$(as_superuser "SELECT version_num FROM alembic_version")" ] || fail "no Alembic revision"

say "Every app container connects over TLS, verifying the server with the CA"
for svc in api celery-worker celery-embeddings; do
    docker compose exec -T "$svc" python - <<'PY' || fail "$svc cannot use the database"
import asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from specivo.core.config import get_settings

async def main():
    url = get_settings().database_url
    assert "ssl=verify-full" in url and "sslmode" not in url, "the URL was not normalized"
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        ssl = await conn.scalar(text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"))
        superuser = await conn.scalar(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"))
    await engine.dispose()
    assert ssl is True and superuser is False, (ssl, superuser)
    print("tls ok")

asyncio.run(main())
PY
done

say "Seeding and rebuilding the search index"
docker compose exec -T api python - <"$ROOT/tests/compose/seed_pg_upgrade.py"
docker compose exec -T api python -m specivo.cli.reindex_fts
issues="$(as_superuser "SELECT count(*) FROM issues")"
hits="$(as_superuser "SELECT count(*) FROM issues WHERE search_vector @@ plainto_tsquery('english', 'organization')")"
if [ "$issues" -lt 1 ] || [ "$hits" != 1 ]; then
    fail "issues=$issues, search hits=$hits"
fi

say "Backup and restore with the guide's commands"
# The client tools of the server's major, from the same image; on a real host the
# --network option is not needed.
mkdir backup
pg_client() {
    docker run --rm -i --network "$EXT_NET" -e PGPASSWORD="$APP_PW" -e PGSSLMODE=verify-full \
        -e PGSSLROOTCERT=/ca.crt -v "$WORKDIR/certs/ca.crt:/ca.crt:ro" \
        -v "$WORKDIR/backup:/backup:ro" "$EXT_PG" "$@"
}
dump_options=()
restore_options=()
if [ "$ext_major" -ge 17 ]; then
    dump_options=(--exclude-extension=vector)
fi
pg_client pg_dump -h extdb -U specivo_app -d specivo -Fc ${dump_options[@]+"${dump_options[@]}"} >backup/specivo.dump
[ -s backup/specivo.dump ] || fail "the dump is empty"
if [ "$ext_major" -lt 17 ]; then
    # The server's matching pg_dump lacks --exclude-extension. The restore's
    # preinstalled extension belongs to the administrator, including its comment.
    pg_client pg_restore -l /backup/specivo.dump |
        sed -E '/ EXTENSION - vector[[:space:]]*$/d; / COMMENT - EXTENSION vector([[:space:]]|$)/d' >backup/restore.list
    restore_options=(--use-list=/backup/restore.list)
fi
superuser_sql -d postgres <<SQL
CREATE DATABASE specivo_restore OWNER specivo_app;
\c specivo_restore
CREATE EXTENSION vector;
SQL
pg_client pg_restore -h extdb -U specivo_app -d specivo_restore --no-owner --no-acl --exit-on-error \
    --single-transaction ${restore_options[@]+"${restore_options[@]}"} /backup/specivo.dump
restored="$(superuser_sql -d specivo_restore -c "SELECT count(*) FROM issues")"
[ "$restored" = "$issues" ] || fail "the restore holds $restored issues, the database $issues"
[ "$(superuser_sql -d specivo_restore -c "SELECT version_num FROM alembic_version")" = \
    "$(as_superuser "SELECT version_num FROM alembic_version")" ] || fail "the restored Alembic revision differs"

say "A libpq TLS file option in the URL is refused with the variable to set"
rc=0
docker compose run --rm --no-deps -T --entrypoint python \
    -e DATABASE_URL="postgresql://specivo_app:$APP_PW@extdb:5432/specivo?sslmode=verify-full&sslrootcert=/run/specivo/db-ca.crt" \
    api -m specivo.cli.db_check >refused.log 2>&1 || rc=$?
[ "$rc" != 0 ] || fail "a URL with sslrootcert= was accepted"
grep -q PGSSLROOTCERT refused.log || { cat refused.log; fail "the refusal does not name PGSSLROOTCERT"; }
if grep -qF "$APP_PW" refused.log; then
    fail "the refusal shows the password"
fi

say "scripts/pg-upgrade.sh leaves an external database alone"
if scripts/pg-upgrade.sh --yes pgvector/pgvector:pg19 >pgup.log 2>&1; then
    fail "pg-upgrade.sh ran without a bundled db"
fi
grep -q "no bundled db service" pgup.log || { cat pgup.log; fail "pg-upgrade.sh did not explain the refusal"; }
# With the db service still defined (no override), DATABASE_URL is what tells.
mv docker-compose.override.yml override.yml.off
if scripts/pg-upgrade.sh --yes pgvector/pgvector:pg19 >pgup2.log 2>&1; then
    fail "pg-upgrade.sh ran on the bundled db while DATABASE_URL names another database"
fi
mv override.yml.off docker-compose.override.yml
grep -q "names your own database" pgup2.log || { cat pgup2.log; fail "pg-upgrade.sh did not see DATABASE_URL"; }

say "External database smoke test passed on PostgreSQL $ext_major"
