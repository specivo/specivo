---
description: Back up and restore Specivo — dump the PostgreSQL database, back up the data directory, restore both, and schedule regular backups.
---

# Backup & restore

A complete Specivo backup is two parts: a **database dump** (all your issues, wiki pages, comments,
and history) and the **data directory** (attachments and the bundled database files). Back up both
together so they stay consistent. With your own database instead of the bundled one, see
[With your own database](#with-your-own-database) for the dump and restore.

## Back up

### 1. Dump the database

```bash
docker compose exec db pg_dump -U specivo specivo > backup.sql
```

This writes a plain-SQL dump of the whole database to `backup.sql` on the host. If you changed
`POSTGRES_USER` or `POSTGRES_DB` in your `.env`, use those values instead of `specivo`. The command needs no password: `psql` and `pg_dump` inside the `db` container sign in over its local socket.

### 2. Back up the data directory

`SPECIVO_DATA_DIR` (default `./specivo-data`) holds attachments, logs, themes, and the bundled
Postgres files. Archive it:

```bash
tar czf specivo-data-backup.tar.gz specivo-data
```

Store `backup.sql` and `specivo-data-backup.tar.gz` together, off the host, with a timestamp in the
name so you can tell snapshots apart.

### 3. Keep `SECRET_KEY` with the backup

Keep a copy of `.env`, where `SECRET_KEY` and the database and cache passwords live, with the dump,
in a place as protected as the dump itself. Specivo encrypts some secrets in the database with a key derived from `SECRET_KEY`: the
client secrets of [single sign-on](single-sign-on/index.md#the-client-secret) providers, and the ID
tokens kept on single sign-on sessions. Signed-in sessions and tokens depend on it too.

!!! tip "Quiesce for a fully consistent snapshot"
    For the most consistent backup, take the database dump and the data-directory archive close
    together. For a strict point-in-time snapshot, stop the stack first (`docker compose stop`),
    archive, then start it again.

## Restore

Restoring means loading the dump into the database and putting the data directory back.

### 1. Restore the data directory

With the stack stopped, replace the data directory from your archive:

```bash
docker compose down
tar xzf specivo-data-backup.tar.gz      # restores ./specivo-data
```

### 2. Restore the database

Bring the database service up and load the dump into it:

```bash
docker compose up -d db
docker compose exec -T db psql -U specivo specivo < backup.sql
```

The `-T` flag is required so the dump streams in over stdin. Once the import finishes, start the
rest of the stack:

```bash
docker compose up -d
```

Sign in and confirm your issues, wiki pages, and attachments are all present.

### 3. After a data-only restore, rebuild the AI usage summary {#ai-usage-summary-after-restore}

A full dump, as above, restores the AI usage summary together with the entries, and nothing more
is needed. If you loaded **data only** into an existing schema instead (`pg_dump --data-only`,
`pg_restore --data-only`, or a copy of selected tables), rebuild the summary once the stack is up:

```bash
make ai-usage-rollup ARGS='--rebuild'
```

The budget check and the AI spend reports read a daily summary of the usage
(`ai_usage_daily` and its pending changes, `ai_usage_daily_delta`), which triggers on the usage
entries keep in step as entries are written. A data-only load writes the entries without those
triggers (`--disable-triggers`) or loads the summary tables from another moment than the
entries, so the summary would no longer match them, and budgets and reports would show the wrong
amounts. The rebuild recomputes the summary from the entries in one transaction; usage writes wait
until it finishes. Run `make ai-usage-rollup` without arguments to check the summary without
changing it.

!!! warning "Restore onto a matching version"
    Restore a dump into the **same Specivo version** it came from (the same `SPECIVO_VERSION`). The
    database schema must match the running image. If you need to move data to a newer version,
    restore on the original version first, confirm it works, then [upgrade](upgrading.md) — that
    runs the migrations in the right order.

## With your own database {#with-your-own-database}

The commands above use the bundled `db` container. With your
[own database](configuration.md#external-database-and-redis), run `pg_dump` and `pg_restore` from a
PostgreSQL client of the server's major (or newer), for example the database image of that major.
Read the password into a variable first, so it stays out of your shell history:

```bash
read -rs PGPASSWORD; export PGPASSWORD
docker run --rm -e PGPASSWORD -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/ca.crt \
  -v "$PWD/certs/db-ca.crt:/ca.crt:ro" pgvector/pgvector:pg19 \
  pg_dump -h db.example.com -U specivo -d specivo -Fc --exclude-extension=vector > specivo.dump
```

Use the TLS mode and CA file your database needs (see [TLS](configuration.md#database-tls)), or
leave out the three TLS options for a database on a network you trust. `-Fc` writes pg_dump's
custom format, which `pg_restore` reads. `--exclude-extension=vector` (pg_dump 17 and later) leaves
pgvector out of the dump: a superuser created it, so a role that is not a superuser could not
restore it.

To restore, start from an empty database prepared as under
[The database role and its privileges](configuration.md#database-role), with `vector` created by a
superuser, and with Specivo's app containers stopped
(`docker compose stop nginx api celery-worker celery-embeddings celery-beat`):

```bash
docker run --rm -i -e PGPASSWORD -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/ca.crt \
  -v "$PWD/certs/db-ca.crt:/ca.crt:ro" pgvector/pgvector:pg19 \
  pg_restore -h db.example.com -U specivo -d specivo --no-owner --no-acl --exit-on-error \
  --single-transaction < specivo.dump
docker compose up -d
```

With PostgreSQL 15 or 16, use the matching client and omit `--exclude-extension=vector` when you dump.
Generate an archive list, remove the two vector extension entries, and pass the list to
`pg_restore` with `--use-list`. With a client container, mount `restore.list` into that container and
pass its container path. Keep the other restore flags from the command above.

```bash
docker run --rm -i pgvector/pgvector:pg15 pg_restore --list < specivo.dump > archive.list &&
  sed -E '/ EXTENSION - vector[[:space:]]*$/d; / COMMENT - EXTENSION vector([[:space:]]|$)/d' archive.list > restore.list &&
  test -s restore.list
```

`--no-owner --no-acl` gives every restored object to the role that restores it. The restore
creates `pg_trgm`, `ltree` and `btree_gist` as that role. When you restore onto another PostgreSQL
major, rebuild the search index afterwards (`docker compose exec api python -m specivo.cli.reindex_fts`).
A managed service's own snapshots work as well; restoring one keeps the extensions as they were.

## What depends on `SECRET_KEY`

The database dump includes the single sign-on tables (`sso_providers`, `user_identities` and
`sso_group_mappings`) and the sessions, so a restore brings the provider list, the connected accounts
and the group mappings back with it.

If you restore onto an instance with a different `SECRET_KEY`, the stored client secrets cannot be
read: the provider list shows **Unreadable, re-enter it**, and you open each provider and enter its
secret again. Nothing else is lost. Secrets that a provider reads from a `SPECIVO_SSO_SECRET_*`
variable are not in the database and need no re-entering, but the variable must be set on the new
instance. People who were signed in may have to sign in again.

## Erasing purged text from the database and backups {#erasing-purged-text}

When an administrator [purges a transcript redaction](../projects/meeting-review.md#purging-redacted-text-permanently),
Specivo deletes the text in the database at once, and no page, API or agent can read it again.
PostgreSQL and your backups can still hold copies for a while:

- **Old row versions.** PostgreSQL does not overwrite a changed row in place: the old version stays
  in the table's files until `VACUUM` clears it, and even then its bytes may stay on disk until the
  space is reused. Autovacuum gets there on its own, but not at a time you choose.
- **The write-ahead log (WAL).** Every change, the text included, passes through the WAL. Its
  segment files in `pg_wal` are recycled after checkpoints, but a recycled file is renamed, not
  wiped: its old bytes stay until new WAL overwrites them. `wal_keep_size` and replication slots
  hold segments back longer. If you archive WAL (point-in-time recovery) or run replicas, the
  archive and the replicas keep it until your archive retention removes it.
- **Backups.** Every dump taken before the purge holds the text until you delete it. A copy of the
  data directory (it holds the bundled database's files, old row versions and WAL included) holds
  it if it was taken before you ran steps 1 and 2 below.

`VACUUM` only removes row versions that no open transaction or replica still needs: a long-running
transaction, a replication slot or `hot_standby_feedback` can keep them.

To erase it as soon as possible, at a quiet time:

1. Rewrite the tables that held the text, so no old row version is left in their files.
   `VACUUM FULL` locks each table while it runs (transcript pages and edits wait for it), so run it
   off hours:

    ```bash
    docker compose exec db psql -U specivo specivo -c \
      "VACUUM (FULL, VERBOSE) conv.passage_redactions, conv.passage_revision_originals, conv.passage_revisions, conv.passages, public.concept_mentions;"
    ```

    A plain `VACUUM` (drop `FULL`) does not lock the tables and marks the old versions as free
    space, but their bytes stay on disk until PostgreSQL writes over them:

    ```bash
    docker compose exec db psql -U specivo specivo -c \
      "VACUUM (VERBOSE) conv.passage_redactions, conv.passage_revision_originals, conv.passage_revisions, conv.passages, public.concept_mentions;"
    ```

2. Close the current WAL segment and force a checkpoint, so the segments that hold the purge can
   be recycled:

    ```bash
    docker compose exec db psql -U specivo specivo -c "SELECT pg_switch_wal();" -c "CHECKPOINT;"
    ```

    A `CHECKPOINT` alone leaves the current segment, which holds the purge, in use. Recycled
    segment files keep their old bytes until PostgreSQL writes new WAL into them. With
    `archive_mode` on, the switch sends that segment to your archive: delete the archived segments
    older than the purge once you no longer need them for recovery, or let your archive retention
    do it.

3. Delete the backups taken before the purge, or let them expire. For example, with dumps and
   data-directory archives saved under dated names (`backup-2026-12-10.sql`,
   `specivo-data-backup-2026-12-10.tar.gz`) in one folder and a 30-day retention:

    ```bash
    find /var/backups/specivo -name 'backup-*.sql' -mtime +30 -delete
    find /var/backups/specivo -name 'specivo-data-backup-*.tar.gz' -mtime +30 -delete
    ```

    The text is gone from your backups only when the last backup taken before the purge is gone.
    Tell the person who asked for the erasure how long that is (your retention period).

With your own database, run the same `VACUUM` and `CHECKPOINT` with `psql` against it (a managed
service may not allow `CHECKPOINT`; its own snapshots and point-in-time recovery keep the text for
their retention period). If you changed `POSTGRES_USER` or `POSTGRES_DB`, use those values instead of
`specivo`.

## Schedule regular backups

Run the database dump on a schedule (for example a nightly cron job) and keep several days of
history off the host. A backup you have never tested is not a backup — periodically practice a
restore on a throwaway instance so you know the process works before you need it.
