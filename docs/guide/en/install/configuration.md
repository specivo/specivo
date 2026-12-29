---
description: Configure Specivo — the .env file, the key environment variables, external database and Redis, the data directory, SMTP, reverse proxies and live updates (WebSockets), and the embedding model.
---

# Configuration

Specivo is configured with environment variables. The Docker stack reads one file from the repo
root, `.env`. Three secrets are required, `SECRET_KEY`, `POSTGRES_PASSWORD` and `VALKEY_PASSWORD`;
sensible defaults apply to everything else until you override them.

## The `.env` file

`.env` holds every setting and secret: ports, the image version, the data directory, registration
mode, the database and cache passwords, and `SECRET_KEY`. There is one file for a reason: Docker Compose
reads `.env` for the `${...}` values in `docker-compose.yml` and passes the same file to the
containers, and it reads no other file. A value in any other file, such as the `.env.local` of
earlier releases, never reaches the containers. Treat `.env` as a secret: keep it out of version
control (the repo's `.gitignore` already does) and back it up with the database.

Start from the example file and fill in `SECRET_KEY`, `POSTGRES_PASSWORD` and `VALKEY_PASSWORD`:

```bash
cp .env.example .env
```

Or let the helper write the whole file, with strong generated secrets:

```bash
make configure          # or: python scripts/configure.py
```

If `.env` already has a `SECRET_KEY`, running `make configure` again keeps it. The same holds for the
passwords, with the one exception described under [Secrets](#secrets-secret_key).

!!! note "Run `configure.py` and Docker Compose as the same user"
    `configure.py` creates `.env` readable and writable by its owner only (mode `0600`). Docker
    Compose reads it as the user who runs it, so run `configure.py` and `docker compose`
    as the same user, or both with `sudo`. If you created the file as one user and
    start the stack as another, `docker compose` cannot read it; change its owner with
    `sudo chown <user> .env` rather than widening the mode.

After changing either file, apply it with:

```bash
docker compose up -d
```

## Key variables

| Variable | Purpose / default |
|---|---|
| `COMPOSE_PROJECT_NAME` | Isolates an instance (containers, networks, volumes) so you can run several on one host. Default `specivo`. |
| `SPECIVO_PORT` | External nginx port. Default `9933`. |
| `SPECIVO_DATA_DIR` | Persistent data directory: database files, logs, attachments, themes. Default `./specivo-data`. |
| `SPECIVO_VERSION` | Image tag — `latest`, or a pinned release like `0.12.0`. |
| `SPECIVO_IMAGE` | Where the image is pulled from. Default `specivo/specivo` (Docker Hub). Set `ghcr.io/specivo/specivo` to pull the same image from the GitHub Container Registry, for example where Docker Hub is blocked. |
| `SPECIVO_MEDIA_IMAGE` | Full image reference for `celery-media`. Defaults to the application repository and version with `-media` appended to the tag. |
| `POSTGRES_PASSWORD` | **Required** while the bundled `db` service is in use. The password of the bundled PostgreSQL, random, with letters, digits and `-._~` only. Compose builds `DATABASE_URL` from it and stops with a message when it is missing. See [Secrets](#secrets-secret_key). |
| `POSTGRES_DB` / `POSTGRES_USER` | Database name and user of the bundled Postgres. Default `specivo`. |
| `SPECIVO_PG_IMAGE` | Image of the bundled PostgreSQL, which sets its major version. Default `pgvector/pgvector:pg19`; `pgvector/pgvector:pg18` is also supported. Choose it before the first start, see [PostgreSQL version](#postgresql-version). |
| `DATABASE_URL` | Not set by default: Compose builds `postgresql+asyncpg://<user>:<POSTGRES_PASSWORD>@db:5432/<db>`. Set it to use your own database; it then wins, and no `POSTGRES_PASSWORD` is needed. |
| `VALKEY_PASSWORD` | **Required.** The password of the bundled Valkey: the server starts with it and refuses clients without it. Same character rules as `POSTGRES_PASSWORD`. |
| `REDIS_URL` | Not set by default: Compose builds `redis://:<VALKEY_PASSWORD>@valkey:6379/0`, the bundled Valkey. Set it to use an external Redis-compatible server; it then wins. Where this guide says Valkey, it means the server in `REDIS_URL`. |
| `APP_URL` | The public address of Specivo, for example `https://specivo.example.com`. Links in emails, repository webhook URLs and [single sign-on](single-sign-on/index.md) addresses are built from it. See [Public address (`APP_URL`)](#public-address-app_url). |
| `STEALTH_PREFIX` | A secret path the whole instance is served under, for example `/x7k2-tracker`. Unset by default. See [Path prefix (`STEALTH_PREFIX`)](#path-prefix-stealth_prefix). |
| `SECRET_KEY` | **Required.** Signs sessions and tokens and derives the key that encrypts stored secrets. A unique random value of at least 32 bytes, in `.env`. Docker Compose stops with a message when it is missing, and Specivo refuses placeholder and published keys. See [Secrets](#secrets-secret_key). |
| `DEBUG` | `false` in production. |
| `REGISTRATION_MODE` | `open` lets anyone self-register. Use a closed mode to require invites. |
| `CAPTCHA_ENABLED` | Captcha on the registration form. |
| `SEARCH_ENGINE_INDEXING` | Let search engines index the pages anyone can read without an account. Default `false`. The **Administration → Settings → Anonymous access** checkbox overrides it. See [Search engines](#search-engines). |
| `ROBOTS_TXT` | A fixed `robots.txt`, replacing the one Specivo serves. Unset by default. The admin setting `robots_txt` overrides it. See [Search engines](#search-engines). |
| `CORS_ORIGINS` | Other browser origins allowed to call the API with a signed-in user's cookies, e.g. `["https://tools.example.com"]`. Empty by default: Specivo's own pages need no entry. List only origins you trust. |
| `AUDIT_LOG_RETENTION_MONTHS` | Whole months of the [security audit log](audit-log.md) kept before the current month; older months are dropped daily. Default `12`. `0` keeps everything. |
| `MEETING_MEDIA_MAX_SIZE_MB` | Largest audio or video recording one meeting holds, in MB. Default `500`, at most `2000`. A larger upload is refused with `413` and leaves nothing on disk. Other attachments keep their own 50 MB limit. A proxy of your own in front of Specivo needs a body limit at least this large for the media route, see [Meeting recordings](#meeting-recordings). How long recordings are kept is a project setting, `meeting_media_retention_days`. |
| `MEETING_MEDIA_PROJECT_QUOTA_GB` | Total size of the recordings of all meetings of one project, in GB. Default `20`; `0` means no quota. An upload that would pass it is refused with `413` (`media_quota_exceeded`). See [Meeting recordings](#meeting-recordings). |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS` | Recording uploads one user may run at the same time. Default `2`; `0` means no cap. One more is refused with `429` (`media_uploads_busy`). An agent acting for a person counts against that person. |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL` | Recording uploads the whole instance may run at the same time, counted only once the uploader is signed in and allowed to upload. Default `20`; `0` means no cap. One more is refused with `429` (`media_uploads_busy`) and `Retry-After: 30`. See [Meeting recordings](#meeting-recordings). |
| `MEETING_MEDIA_MAX_STREAMS_PER_USER` | Recording playback and download responses one user may have open at the same time. Default `10`; `0` means no cap. One more is refused with `429` (`media_streams_busy`) and `Retry-After: 5`. An agent acting for a person counts against that person. See [Meeting recordings](#meeting-recordings). |
| `MEETING_MEDIA_MIN_FREE_GB` | Free space, in GB, the attachments volume keeps after a recording upload. Default `2`; `0` turns the check off. An upload that would leave less is refused with `507` (`insufficient_storage`). |
| `FFPROBE_PATH` | The ffprobe binary that reads [recording metadata](#recording-metadata). Default: `ffprobe` on `PATH` (bundled in the media image). A path that does not exist turns the metadata off. |
| `FFPROBE_TIMEOUT_SECONDS` | Seconds one probe may run before it is killed. Default `30`. |
| `MEDIA_TOOL_MEMORY_MB` | Address space one ffprobe run may use, in MiB. Default `1024`. |
| `MEDIA_VALKEY_PASSWORD` | Password of `specivo-media`, the Valkey user of the isolated media worker. Required; `make configure` generates it. See [Recording metadata](#recording-metadata). |
| `MEDIA_QUEUE` | Celery queue of the media tool tasks. Default `media`, read by `celery-media`. For a self-managed worker with ffprobe installed, `celery` routes probes to `celery-worker` when `MEDIA_ALLOW_UNISOLATED=true`. |
| `MEDIA_ALLOW_UNISOLATED` | Let a worker that is not the isolated media worker run ffprobe. Default `false`. |
| `MEDIA_ALLOW_UNSANDBOXED` | Let ffprobe run without its sandbox (Landlock, seccomp, prlimit) on a host that cannot apply it. Default `false`; development machines only. See [Recording metadata](#recording-metadata). |
| `EXTERNAL_IMAGE_COPY_QUOTA_MB` | Total size of all images from other sites that Specivo copies (the **Copied into Specivo** mode of [External images](external-images.md#copy-images-into-specivo)). Default `1024`. An image that would pass it is not stored and is tried again a day later. Each image is also held to `ATTACHMENT_MAX_SIZE_MB`. |
| `EXTERNAL_IMAGE_COPY_BATCH` | Images from other sites (copy mode) handed to the worker for download each minute, 1 to 100. Default `10`. New image addresses are taken more slowly than this, so the copies never crowd out mail and notifications. |
| `ATTACHMENT_FILE_SWEEP` | What the nightly attachment sweep (02:40 UTC) does with files in the attachments directory that no attachment row points at and that are over a day old: `delete` moves them to `.sweep-trash/<YYYY-MM-DD>/` inside the attachments directory, `dry_run` only logs each one (path, size, modification time) and touches nothing, `off` leaves them. Default `delete`. Rows whose issue, page, comment or meeting is gone are removed in every mode; their files are then left without a row and go through this sweep like any other. The attachments directory must belong to one Specivo instance: never let two instances share it. See [Attachment sweep trash](#attachment-sweep-trash). |
| `ATTACHMENT_SWEEP_TRASH_DAYS` | Days a day folder of the sweep trash is kept before the sweep deletes it for good. Default `14`. `0` deletes the files in the same run, with no way back. Old folders are purged only in `delete` mode and only on a night the brake did not stop the sweep. |
| `ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT` / `ATTACHMENT_FILE_SWEEP_MIN_FILES` / `ATTACHMENT_FILE_SWEEP_MAX_FILES` | The brake on that sweep. It moves nothing and logs an `ERROR` with the counts when the database holds no attachment rows, when no file on disk matches any row, when more than `MAX_FILES` files would go (default `1000`), or when more than `MIN_FILES` would go (default `25`) and they are over `MAX_SHARE_PERCENT` of the attachment files (default `10`; thumbnails are not counted). It catches an empty or wrong database and a large mismatch. It cannot catch a small one, such as a database restored from a dump a few days old: what protects you there is the trash. In `dry_run` the log lists the files (at most 2000 lines) and then says whether the brake would have stopped the run. |
| `WIKI_TRASH_RETENTION_DAYS` | Days a deleted wiki page stays in the [wiki trash](../wiki/history-linking.md#delete-and-restore) before the worker deletes it for good, once a day, with its history, comments and attachments. Default `90`. `0` keeps the trash forever. |
| `NOTIFICATION_RETENTION_DAYS` | Days after their last event that read or done [notifications](../notifications/index.md#how-long-notifications-are-kept) are deleted, once a day. Unread ones are kept twice as long. Default `90`. `0` keeps everything. |
| `AGENT_ACTIVITY_RETENTION_DAYS` | Days the [work activity](../ai-agents/reporting-ai-usage.md#work-activity) that the ai-usage reporter sends is kept, counted by its UTC day; older records are deleted once a day, and the ingest refuses records that old (`expired`). Usage entries, costs, measured time and agent sessions are kept: an older session no longer shows files, lines, tests or the timeline of its work, and loses its subagent rows when it is next rebuilt. Each run that deletes rows is audited as `agent_activity_purged`. Default `400`, the oldest day the ingest accepts anyway. `0` keeps everything; otherwise at least `30` (Specivo does not start with 1 to 29). |
| `CONVERSATION_RETENTION_CHAT_MONTHS` / `CONVERSATION_RETENTION_EMAIL_MONTHS` / `CONVERSATION_RETENTION_MEETING_MONTHS` | Whole months the text of chats, e-mail conversations and meeting transcripts is kept before the current month; older months are deleted for good, once a day. Defaults `24`, `36` and `0` (`0` keeps everything). See [How long conversations are kept](#conversation-retention). |
| `CREDENTIAL_AUDIT_RETENTION_MONTHS` | Whole months of the credential audit trail to keep before the current one: the record of every short-lived credential the credential broker issued to an agent for an external system (GitHub, GitLab) and of every revocation. Older rows are deleted once a day; the credentials themselves are not touched. Counted like `AUDIT_LOG_RETENTION_MONTHS` (in UTC): with `24`, on 18 December 2026 the oldest kept day is 1 December 2024. Each run that deletes rows is audited as `credential_audit_purged`. Default `24`. `0` keeps everything; the shortest other value, `1`, still keeps the current month and the whole month before it. |
| `SEARCH_IMPRESSIONS_ENABLED` | Whether searches store their impressions: for each search by a signed-in person or agent (web page, REST, MCP), the refs, ranks and scores of the page it returned and the embedding model that ranked it, under the id of the search's `search_query` audit row (which alone holds the query text). No titles, snippets or query text are stored. A private project stores none unless its `search_impressions` project setting is `true`; a public one stores unless it is `false`. Only the offline replay (`make eval-search`) and an agent's [evidence trail](../ai-agents/capabilities.md#how-this-was-written-the-evidence-trail) (which issues a search returned and the agent then read) read them. Default `true`; `false` stores none. |
| `SEARCH_IMPRESSION_RETENTION_DAYS` | Days search impressions are kept; older rows are deleted once a day, and each run that deletes rows is audited as `search_impressions_purged`. The query texts stay in the audit log under `AUDIT_LOG_RETENTION_MONTHS`. Default `90`, from `1` to `730`: there is no "keep everything", since impressions say what each person searched for. The shorter of this and `AUDIT_LOG_RETENTION_MONTHS` is also how far back an agent's evidence trail reaches. |
| `TRUSTED_PROXIES` | Address of the reverse proxy allowed to name the client in `X-Forwarded-For`, as a JSON list of addresses or networks. Default `[]` (the connection's address is the client); the bundled stack sets the bundled nginx, `["10.213.47.2/32"]`. See [Client addresses behind a proxy](#client-addresses-behind-a-proxy). |
| `TRUSTED_PROXY_HOPS` | How many proxies in a row stand in front of Specivo. Default `1`. |
| `REALTIME_ENABLED` | Live updates in the browser over a WebSocket at `/ws/`. Default `true`. A reverse proxy of your own must let it through. See [Live updates (WebSockets)](#live-updates-websockets). |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_TLS` / `SMTP_USER` / `SMTP_PASSWORD` | Outbound email (optional). |
| `SMTP_MESSAGE_ID_DOMAIN` | Domain in the `Message-ID` and `List-Id` of outgoing mail: a plain host name such as `mail.example.com`; any other value stops Specivo from starting. Default: the domain of `SMTP_FROM`. |
| `MARKDOWN_RENDER_DEADLINE_SECONDS` | CPU seconds one Markdown field (a description, a comment, a wiki page) may use to render before it is shown as plain text instead. It also may not take more than 4 times this in elapsed time. A backstop: text that would render slowly is caught before rendering. Counts CPU time, so a busy host does not trigger it. Default `2`, scaled by `MARKDOWN_RENDER_SPEED_FACTOR`; the largest realistic pages need under half a second on a fast machine. See [Size and complexity limits](../reference/markdown.md#size-and-complexity-limits). |
| `MARKDOWN_RENDER_REQUEST_BUDGET_SECONDS` | CPU seconds all the Markdown fields on one page or API response may use together (a description, its comments and its history). Once spent, the remaining fields are shown as plain text. Default `5`, scaled by `MARKDOWN_RENDER_SPEED_FACTOR`. |
| `MARKDOWN_RENDER_SPEED_FACTOR` | The two settings above are for a fast current machine. Specivo measures how much slower this host renders Markdown, once per process at first use (logged at INFO as "Markdown render speed factor"), and multiplies both limits by that factor, between 1 and 20, so large pages still render on slow or low-power hardware. Set a fixed value to override the measurement, e.g. `1` to turn scaling off. Default: measured. |

## Secrets (`SECRET_KEY` and the service passwords) {#secrets-secret_key}

`SECRET_KEY` is the one value Specivo cannot start without. There is no default: `docker compose`
stops with "SECRET_KEY is not set" until `.env` has one, and the application itself refuses to start
with a key shorter than 32 bytes or with a placeholder or a key published in the source code. Generate
one and put it in `.env`:

```bash
# .env
SECRET_KEY=<the output of the command below>
```

```bash
python3 -c "import secrets; print(secrets.token_hex(64))"
```

!!! warning "Keep the key, and never change it on a running install"
    The key signs sign-in tokens, and the secrets Specivo stores encrypted (single sign-on client
    secrets and the ID tokens kept on single sign-on sessions) are encrypted with a key derived from
    it. A different key signs everyone out. It also makes those stored secrets unreadable: Specivo
    does not fail, but the provider list shows **Unreadable, re-enter it**, and you open each
    provider and enter its client secret again. People whose data was erased with a block are recorded
    again if they write in a connected chat. Back the key up with the database; see
    [Backup & restore](backup-restore.md#what-depends-on-secret_key).

### Database and cache passwords

The bundled PostgreSQL and Valkey have no built-in password either. Compose stops with "POSTGRES_PASSWORD
is not set" or "VALKEY_PASSWORD is not set" until `.env` has them, and Specivo refuses to start when
`DATABASE_URL` or `REDIS_URL` names the bundled `db` or `valkey` service with no password, a published
one such as `specivo`, or one shorter than 16 characters. `make configure` generates both. By hand:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Use letters, digits and `-._~` only: the passwords go into URLs unencoded. Compose then builds
`DATABASE_URL` and `REDIS_URL` from them. A URL you set yourself wins over the built one, so with your
own database or cache server see [External database and Redis](#external-database-and-redis).

- **Valkey** reads its password at every start. The password is on no command line: the container
  writes it to a config file that only the `valkey` user can read, inside the container and never on a
  mounted volume, and hands that file to the server, so `ps` and the command shown by `docker inspect` hold only the variable name. The
  value is in the container's environment, which anyone with Docker access can read, as they can
  read `SECRET_KEY`. The health check passes it through the environment. Changing `VALKEY_PASSWORD` needs
  only `docker compose up -d`. Valkey holds only temporary data.
- **PostgreSQL** applies `POSTGRES_PASSWORD` only when it first creates its data directory
  (`<SPECIVO_DATA_DIR>/postgresql`). Editing it in `.env` later does not change the database, and the
  application then fails with "password authentication failed". `make configure` therefore generates
  a new password only while that directory is empty or missing, and keeps the one in `.env` after
  that. To change it on a running install, set it inside the database first:

    ```bash
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    Run it after you put the new value in `.env` and recreated the database container with
    `docker compose up -d --wait db`, then `docker compose up -d` again. `psql` signs in over the
    container's local socket, so the old password is not needed.
- **Existing data directory, unknown password.** When `make configure` finds a database in the data
  directory and no strong `POSTGRES_PASSWORD` in `.env`, it writes none (a new one would not match)
  and tells you to set it. A weak or published one, such as the `specivo` of earlier releases, is kept
  only after you confirm (and Specivo will not start with it until you rotate it), and a run without a
  terminal stops with an error.

!!! warning "Review registration"
    Also review `REGISTRATION_MODE`. With `open`, anyone who can reach the URL can create an
    account. For a private deployment, switch to a closed mode and invite people instead.

### External system credentials

When registering a system with the credential broker, keep each public text
value in `config` at 2,048 characters or fewer. Use structured data for larger
public settings. Send credentials in the write-only `secrets` field, which
accepts up to 8 KiB per value.

## External database and Redis

The bundled `db` and `valkey` services are convenient but optional. To use your own servers or
managed services instead, point the URLs at them. A URL you set wins over the one Compose builds from
`POSTGRES_PASSWORD` and `VALKEY_PASSWORD`, so for your own database you need no `POSTGRES_PASSWORD`:

```bash
# .env
DATABASE_URL=postgresql://specivo:pass@db.example.com:5432/specivo?sslmode=verify-full
PGSSLROOTCERT=/run/specivo/db-ca.crt
REDIS_URL=redis://:pass@cache.example.com:6379/0
```

Specivo connects through asyncpg, so a plain `postgresql://` or `postgres://` URL, as managed services
hand them out, is used as `postgresql+asyncpg://`. Put a password with characters other than letters,
digits and `-._~` into the URL percent-encoded (`@` is `%40`, `/` is `%2F`). Specivo checks the
password's strength only when the URL names the bundled `db` or `valkey` host.

Before you switch, run the [database check](#database-check) against the new database: it says
whether Specivo can use it and, if not, what to change.

### Valkey memory {#valkey-memory}

Valkey holds the task queue, the rate-limit counters and the audit throttle's counts, so it runs with no
memory limit and no eviction policy: evicting keys would drop queued tasks and counters. Keep it that way
on your own server too (`maxmemory-policy noeviction`). Specivo watches the memory instead:

| Variable | Description |
|---|---|
| `VALKEY_MEMORY_WARN_MB` | Valkey memory in MiB past which the health check (`/health/`) reports `redis_memory: high` and `status: degraded`, and the worker logs a warning every 5 minutes. When the server has a `maxmemory` of its own, 80 % of it counts if that is lower. Default `512`; `0` leaves only the server's `maxmemory`. |

The health check still answers HTTP 200 while the memory is high, so nothing restarts. For an alert, poll
`/health/` from the host (the bundled nginx answers it only to private networks) and alert when
`redis_memory` stays `high`, or watch the worker log for `past the warning threshold`.

### Turning the bundled services off {#turning-the-bundled-services-off}

With your own database, keep the bundled `db` from starting. Otherwise it starts beside yours with
no password, refuses to create a database, and restarts in a loop (and `docker compose up --wait`
reports it as unhealthy). Do not edit `docker-compose.yml`, which every upgrade replaces. Put this in
`docker-compose.override.yml` next to it instead; Compose reads that file on its own:

```yaml
# docker-compose.override.yml
services:
  db:
    profiles: [bundled-db]
  # valkey:                      # also with your own Redis or Valkey server
  #   profiles: [bundled-valkey]
```

A service with a profile that is not turned on is not started, and the `api` container lists `db`
and `valkey` as optional dependencies, so the stack starts without them. `make configure` writes this
file for you when you answer that you use your own database or cache server (an override file you
wrote yourself is left alone; it prints the lines to add). Keep a `VALKEY_PASSWORD` in `.env` (any
generated value) even with the `valkey` service off: Compose still asks for it.

`scripts/pg-upgrade.sh` and the `docker compose exec db ...` commands in this guide are for the
bundled database only. For backups of your own database, see
[Backup & restore](backup-restore.md#with-your-own-database).

### Versions and extensions

External PostgreSQL is supported from **15**. The external database smoke test runs on **15**,
**18**, and **19**. Specivo refuses to start on older majors. See
[PostgreSQL version](#postgresql-version).

The database needs four extensions:

| Extension | Used for | Trusted |
|---|---|---|
| `vector` (pgvector **0.8** or later) | Semantic search and similar issues | No: a superuser creates it |
| `pg_trgm` | Similar issue suggestions | Yes |
| `ltree` | The project hierarchy | Yes |
| `btree_gist` | Keeps the periods of an [AI model price](ai-model-prices.md) from overlapping | Yes |

`pg_trgm`, `ltree` and `btree_gist` ship with PostgreSQL. pgvector does not: the server must have
it installed. Use pgvector 0.8 or later: semantic search only uses its vector index with 0.8's
iterative index scans, and compares every embedding on older releases (the bundled images ship 0.8).

### The database role and its privileges {#database-role}

Specivo does not need a superuser. The migrations run as the role in `DATABASE_URL`, and the app
uses the same role. Choose one of the following privilege setups.

**The role owns the database (simplest).** A superuser (or your cloud's admin role) runs, once:

```sql
CREATE ROLE specivo LOGIN PASSWORD '...';
CREATE DATABASE specivo OWNER specivo;
\c specivo
CREATE EXTENSION vector;
```

The migrations then create `pg_trgm`, `ltree` and `btree_gist` themselves: they are trusted
extensions, which the owner of a database may create. pgvector needs a superuser to create it.
As the owner, the role also has `CREATE` on the `public` schema, where Specivo keeps its tables.

**Someone else owns the database.** Then the role needs `USAGE` and `CREATE` on the `public` schema
(PostgreSQL 15 and later no longer grant `CREATE` there to everyone), and either `CREATE` on the
database, so that it can create the three trusted extensions, or all four extensions created for it:

```sql
\c specivo
GRANT USAGE, CREATE ON SCHEMA public TO specivo;
CREATE EXTENSION vector;
CREATE EXTENSION pg_trgm;   -- or: GRANT CREATE ON DATABASE specivo TO specivo;
CREATE EXTENSION ltree;
CREATE EXTENSION btree_gist;
```

No other privilege is needed: not `CREATEDB`, `CREATEROLE`, `TEMPORARY`, nor a membership in a
superuser-like role. When pgvector or one of the others is missing and the role cannot create it,
the [database check](#database-check) stops the start and names the extension and the server's
reason.

### TLS {#database-tls}

Set the TLS mode in the URL with libpq's `sslmode`, or asyncpg's `ssl`: Specivo accepts both and
passes it as `ssl`. The modes are libpq's: `disable`, `allow`, `prefer` (the default),
`require`, `verify-ca` and `verify-full`. Use `verify-full` for a database across a network you do
not control: it checks the server's certificate and its host name.

Other libpq-only options (`sslnegotiation`, `sslpassword`, `channel_binding`, `gssencmode` and
the like) are refused too: asyncpg has no equivalent for them in the URL.

asyncpg does not read certificate files from the URL. Specivo refuses a URL with `sslrootcert`,
`sslcert`, `sslkey` or `sslcrl` and names the variable to set instead:

| In a libpq URL | Set instead, in `.env` |
|---|---|
| `sslrootcert=` (the CA that signed the server's certificate) | `PGSSLROOTCERT=` |
| `sslcert=`, `sslkey=` (a client certificate) | `PGSSLCERT=`, `PGSSLKEY=` |
| `sslcrl=` | `PGSSLCRL=` |

`.env` reaches the app containers, so these variables do too. The file itself must be inside the
containers: mount it in `docker-compose.override.yml` into every service that connects to the
database:

```yaml
# docker-compose.override.yml
services:
  db:
    profiles: [bundled-db]
  api:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-worker:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-embeddings:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-beat:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
```

The file must be readable by the app's user (uid 10001): `chmod 644` on a CA file is fine. With
`verify-ca` or `verify-full` and no `PGSSLROOTCERT`, the connection fails: the system's CA store is
not used on its own. When the server's certificate comes from a public CA, point `PGSSLROOTCERT` at
the image's store, `/etc/ssl/certs/ca-certificates.crt`. `require` encrypts but checks nothing,
unless a CA file is given; then it checks the certificate as `verify-ca` does, as in libpq.

### Connection poolers {#connection-poolers}

A pooler such as PgBouncer works in **session mode** only. **Transaction mode and statement mode
are not supported.** Several background jobs (among them the search index rebuild, rebuilding the
issue link graph and filling in agent sessions) hold a PostgreSQL session-level advisory lock across
several transactions, so that only one of them runs at a time. In transaction mode the pooler hands each transaction to any server
connection, so the lock is released on the wrong connection and stays held: those jobs then skip
every later run until the pooler closes that server connection. (asyncpg's prepared statements
themselves work through PgBouncer 1.21 and later with `max_prepared_statements` set; the advisory
locks are what rule transaction mode out.)

The session-level advisory locks are taken by the search index rebuild, the link graph rebuild,
the embedding backfill, the agent session backfill, the creation and removal of vector index
partitions, and the daily partition and retention jobs. The request
[time limits](#statement-timeouts) would work in either mode (they are `SET LOCAL`, which ends with
the transaction), and so would asyncpg with its statement cache turned off
(`prepared_statement_cache_size=0` in the URL); the advisory locks are what rule transaction mode
out.

In session mode, size the pool for the app: the `api` container keeps up to
`DB_POOL_SIZE` + `DB_MAX_OVERFLOW` connections (10 + 20 by default), and each Celery worker
process uses one or two while it runs a task. `celery-worker` runs one process per CPU, and
`celery-embeddings` runs `EMBEDDING_WORKER_CONCURRENCY` (1 by default). A pool smaller than the
total makes requests wait for a free connection; see [Connection pool](#connection-pool).

### Managed services

What we know about the common ones. Check your provider's current extension list and pgvector
version before you migrate:

- **AWS RDS and Aurora PostgreSQL** list `vector`, `pg_trgm`, `ltree` and `btree_gist` among their
  supported extensions. A user with the `rds_superuser` role creates `vector`; a master user has it.
  For `verify-full`, download the RDS CA bundle and set `PGSSLROOTCERT` to it, as above.
- **Google Cloud SQL for PostgreSQL**: the role that creates the extensions needs
  `cloudsqlsuperuser` (the default `postgres` user has it).
- **Azure Database for PostgreSQL flexible server**: an extension must first be allowed in the
  `azure.extensions` server parameter; add `vector`, `pg_trgm`, `btree_gist` and `ltree` there
  before you migrate.

### Upgrading an external database {#upgrading-an-external-database}

You upgrade your own database with your provider's or your own tools (`pg_upgrade`, a dump and
restore, or a managed service's major version upgrade); `scripts/pg-upgrade.sh` is for the bundled
database only. Specivo needs only two things:

1. **A supported major.** Check the new server first:

    ```bash
    docker compose stop nginx api celery-worker celery-embeddings celery-beat
    # ... upgrade the database ...
    docker compose run --rm --no-deps --entrypoint python api -m specivo.cli.db_check
    ```

    `--entrypoint python` runs the check alone: the container's usual start would also migrate.

    `pg_upgrade` keeps every extension at the version the old server had, even when the new
    server ships a newer one. It writes the updates into `update_extensions.sql` in the directory
    it ran from (with Debian's and Ubuntu's `pg_upgradecluster`, under
    `/var/log/postgresql/pg_upgradecluster-<old>-<new>-<cluster>.*/`). Run that file as a
    superuser against each database, for example `psql -d specivo -f update_extensions.sql`.
    Without the file, or if the check says pgvector is older than 0.8, update the extension by
    hand: `ALTER EXTENSION vector UPDATE;`.

    Check the server settings too. `pg_upgrade` copies no configuration, and `pg_upgradecluster`
    copies `postgresql.conf` but not the files in its `conf.d/` directory, so tuning kept there
    (`shared_buffers`, `max_connections` and the like) is back at the defaults until you copy it
    over and restart the server. Compare `SHOW max_connections;` on the new server with the old
    value: Specivo's processes need their connections.

2. **One search index rebuild** after the upgrade, once the stack is up again:

    ```bash
    docker compose up -d
    docker compose exec api python -m specivo.cli.reindex_fts
    ```

    (or **Reindex now** under **Administration → Settings**). PostgreSQL 19 stems some words
    differently from 18 (for example *organization*). The stored search vectors keep the old
    stems after `pg_upgrade` and after a restore alike, since a restore loads the rows before the
    triggers that fill the vectors exist, so searches miss those words until the rebuild.

No Specivo setting changes, and `SPECIVO_PG_IMAGE` does not apply to your own database.

## Read replica {#read-replica}

Configure a PostgreSQL hot standby streaming from the database used by `DATABASE_URL`.
Use your provider's read-replica setup or the [PostgreSQL streaming replication guide][streaming].
Point the application at one standby, not at an endpoint that spreads reads over several, using the same database, role, extensions and session settings,
including the search path and any server-side timeouts and pgvector defaults. Keep the primary and
standby on the same PostgreSQL major and their clocks synchronized. Set the standby URL with the
same [TLS options](#database-tls) as the primary. Keep it private like any database credential.
The database role needs execute access to `pg_control_system()`, `pg_control_checkpoint()` and
`pg_control_recovery()`, which PostgreSQL grants by default. The probe checks the cluster system
identifier and WAL timeline before using replay positions. Unset `DATABASE_REPLICA_URL` and
restart the API before a failover or restore. Re-enable replica reads after the standby has
been rebuilt from the new primary.

Set the standby's `max_connections` at least as high as the primary's. Budget the primary
request pool plus one primary probe connection for each API process. On the standby,
budget `REPLICA_POOL_SIZE + REPLICA_MAX_OVERFLOW` plus one probe connection for every
API process, with room for maintenance and other clients.

| Setting | Default | Behaviour |
| --- | --- | --- |
| `DATABASE_REPLICA_URL` | Unset | URL of the hot standby. Leaving it unset keeps every read on the primary. |
| `REPLICA_STICKY_SECONDS` | 5 | Minimum time a writer reads from the primary after a commit. Uses the larger of this value and the lag limit, rounded up to whole seconds. |
| `REPLICA_MAX_LAG_SECONDS` | 10 | Maximum replay lag for admitting a read to the standby. |
| `REPLICA_POOL_SIZE` | 5 | Standby pool size per web process. |
| `REPLICA_MAX_OVERFLOW` | 10 | Extra standby connections allowed per web process. |

Put these settings in `.env` and recreate the `api` container. The standby uses the same
application statement timeouts as the primary. If a standby connection cannot be checked out
within two seconds, or the standby refuses it, the request uses the primary. A full replica pool
or a standby out of connections affects only the waiting request. A lost connection or PostgreSQL recovery conflict during a read sends the next
requests to the primary. The affected request returns an error and can be retried by the
client. Migrations and workers use the primary.

On the standby, use `max_standby_streaming_delay` to cap how long a conflicting read can
delay WAL replay. A shorter delay protects freshness at the cost of more read cancellations.
`hot_standby_feedback` can prevent cleanup conflicts by retaining old rows longer on the
primary, which can increase table bloat. PostgreSQL can still cancel reads for other
recovery conflicts.

Signed-in callers can use a healthy standby for eligible issue and wiki lists, graph and
context pack reads, conversation and passage reads, reports and the read stage of MCP search.
Authentication, database session and API key checks, and the active person an agent works
for are resolved on the primary. While MCP search holds that primary connection, it waits at most
one second for the embeddings worker, not the full `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS`. REST and web search record search activity, the web issue
list can save a preference, issue detail can mark notifications read, and a wiki page can
create Home on demand. These requests and anonymous requests use the primary. Background task
status reads also use the primary, including chat detail during a history import and meeting
speech job status and previews.

Role and visibility changes can take up to the configured replay lag limit to reach new
standby reads. This includes membership revocations, redaction and erasure, hidden or
deleted messages, and deleted projects. A read already in flight can finish against the
state it could see when it started. An API key write pins the key and, for personal keys or
keys acting for someone, that person. Reads by the key check both markers. Browser and
token reads check the person's marker. Workers set no markers.

Each application process samples replay every five seconds. The application uses the
primary when Valkey cannot answer, or the standby is unavailable, has unknown replay
progress or exceeds the lag limit. It needs two good samples before routing reads to
the standby. **Administration** shows the last observed replica state. `/health/`
reports `replica` when configured and continues to return HTTP 200 on replica failure. Its
overall status is `degraded` while the first two samples run after startup, and whenever
the configured standby is unavailable for reads.

[streaming]: https://www.postgresql.org/docs/19/warm-standby.html#STREAMING-REPLICATION

## The data directory

Everything that must survive a container restart lives under `SPECIVO_DATA_DIR` (default
`./specivo-data`):

- `postgresql/` — the bundled database files
- attachments uploaded to issues, wiki pages, and comments
- `mail_in/` — raw incoming mail, kept for 30 days (see [Incoming mail](#incoming-mail))
- `logs/` — application and nginx logs
- themes and the embedding model, if you fetch it

Back this directory up alongside a database dump. See [Backup & restore](backup-restore.md).

## Attachment sweep trash {#attachment-sweep-trash}

Each night the worker moves attachment files that no row points at, and that are over a day old,
into `attachments/.sweep-trash/<YYYY-MM-DD>/` in the data directory, keeping their subfolder
(`meeting-media/`, `thumbnails/`). The worker log names each file with its size and modification
time. A day folder is deleted for good after `ATTACHMENT_SWEEP_TRASH_DAYS` (default 14). The
trash is purged only in `delete` mode: with `dry_run` or `off` it is never purged, and neither on a
night the brake stops the sweep.

To bring files back, first make sure the database is the right one (or set
`ATTACHMENT_FILE_SWEEP=off` and restart `celery-worker`), or the next night takes them again. Then
link the day folder's files back into the attachments directory and remove the folder. Hard links
(`-l`) take no extra space, and `-n` never overwrites a file that is already there:

```bash
docker compose exec celery-worker sh -c \
  'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'
```

If you changed `ATTACHMENT_UPLOAD_DIR`, `cd` there instead of `data/attachments`.

The trash sits on the same disk as the attachments, so it uses space until it is purged. The
attachments directory must belong to one Specivo instance: two instances sharing it would each see
the other's files as left over.

## PostgreSQL version

Specivo supports an [external PostgreSQL server](#external-database-and-redis) from **15**.
The full test suite runs on 19. CI runs external database smoke tests on 15, 18, and 19,
and tests the bundled upgrade from 18 to 19. [Database check](#database-check) warns on 15–17
because they are outside the primary test range. PostgreSQL 15 is required for `NULLS NOT DISTINCT` unique constraints.

The bundled database is PostgreSQL 19 unless you choose otherwise with `SPECIVO_PG_IMAGE`:

```bash
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
```

Set it **before the first start**. The image keeps each major's files in its own subdirectory
(`<SPECIVO_DATA_DIR>/postgresql/18`, `.../19`), so on an install that already has data, changing
`SPECIVO_PG_IMAGE` by hand is not enough: when the new major has no data of its own, the database
refuses to start and says so. To move an
existing database to a newer major, run `scripts/pg-upgrade.sh`, as described in
[Upgrading PostgreSQL](upgrading.md#upgrading-postgresql).

Use your provider's major version upgrade process to move an external server to a newer major.
See [Upgrading an external database](#upgrading-an-external-database).

## PostgreSQL settings profiles {#postgresql-profiles}

The bundled PostgreSQL starts with settings sized for the host's memory, chosen with `DB_PROFILE` in
`.env`:

```bash
# .env
DB_PROFILE=medium
DB_SHM_SIZE=1g
```

| Profile | For a host with | `shared_buffers` | `effective_cache_size` | `work_mem` | `maintenance_work_mem` | `max_connections` | Parallel workers (all / per query / per index build) | WAL size (min / max) | `DB_SHM_SIZE` |
|---|---|---|---|---|---|---|---|---|---|
| `small` (default) | 2 to 4 GB | 256MB | 1GB | 8MB | 128MB | 100 | 2 / 1 / 1 | 256MB / 1GB | `1g` |
| `medium` | 8 to 16 GB | 2GB | 6GB | 16MB | 512MB | 200 | 4 / 2 / 2 | 1GB / 4GB | `1g` |
| `large` | 32 GB and more | 8GB | 24GB | 32MB | 2GB | 300 | 8 / 4 / 4 | 2GB / 16GB | `4g` |
| `none` | | the image's own settings | | | | | | | |

The memory is the whole host's: the profiles leave room for the `api`, the workers, the embedding
model (several hundred MB per `celery-embeddings` process) and Valkey. Every profile also assumes SSD
storage (`random_page_cost = 1.1`, `effective_io_concurrency = 200`), compresses the write-ahead
log, and vacuums and analyzes busy tables sooner than PostgreSQL's defaults do. The full list of
each profile is below, as `postgresql.conf` lines.

After you change `DB_PROFILE`, recreate the database container: `docker compose up -d db`. The
database log names the profile it started with (`docker compose logs db | grep profile`). A value
other than the four above stops the database with a message.

**Shared memory.** Parallel queries and parallel index builds keep their working memory in the
container's `/dev/shm`, which is `DB_SHM_SIZE` (default `1g`). It is only used while something
runs. `small` and `medium` fit in the default; with `large`, set `DB_SHM_SIZE=4g`. When `/dev/shm`
is smaller than the profile wants, the database still starts and logs a warning that says so.

**Your own settings on top.** Do not edit `docker-compose.yml`, which every upgrade replaces. Give
single settings in `docker-compose.override.yml`; they win over the profile's:

```yaml
# docker-compose.override.yml
services:
  db:
    command: postgres -c work_mem=24MB -c max_connections=250
```

Raising `max_connections` costs memory for each connection the processes open, not for the limit
itself; see [Connection pool](#connection-pool) for how many Specivo opens.

**`ALTER SYSTEM` and a mounted `postgresql.conf`.** A profile passes its settings on the server's
command line (`-c`), and PostgreSQL ranks those above `postgresql.conf` and above
`postgresql.auto.conf`, where `ALTER SYSTEM` writes. A setting the profile names therefore ignores
both: `ALTER SYSTEM SET work_mem = '64MB'` is stored and reported as pending, but the profile's
value stays in force. To manage the settings in a file or with `ALTER SYSTEM`, set
`DB_PROFILE=none`; to change only a few, give them in `command:` as above. When
`postgresql.auto.conf` holds settings and a profile is on, the database logs a warning at start
(`docker compose logs db | grep auto.conf`).

### With your own database {#postgresql-profiles-external}

`DB_PROFILE` applies to the bundled `db` service only. For your [own database](#external-database-and-redis),
put the lines of the profile that fits the database host's memory into its `postgresql.conf` (or a
file in its `conf.d/` directory), then restart PostgreSQL: `shared_buffers`, `max_connections`,
`max_worker_processes` and `autovacuum_max_workers` take effect only at a restart. On a managed
service, set the same values as server parameters. The sizes assume the database shares the host
with Specivo; on a host of its own, `shared_buffers` can go up to a quarter of the memory and
`effective_cache_size` to three quarters.

Every profile:

```ini
random_page_cost = 1.1
effective_io_concurrency = 200
wal_compression = on
checkpoint_completion_target = 0.9
autovacuum_vacuum_scale_factor = 0.05
autovacuum_analyze_scale_factor = 0.025
```

`small` (2 to 4 GB):

```ini
shared_buffers = 256MB
effective_cache_size = 1GB
work_mem = 8MB
maintenance_work_mem = 128MB
max_connections = 100
max_worker_processes = 8
max_parallel_workers = 2
max_parallel_workers_per_gather = 1
max_parallel_maintenance_workers = 1
min_wal_size = 256MB
max_wal_size = 1GB
autovacuum_vacuum_cost_limit = 400
```

`medium` (8 to 16 GB):

```ini
shared_buffers = 2GB
effective_cache_size = 6GB
work_mem = 16MB
maintenance_work_mem = 512MB
max_connections = 200
max_worker_processes = 8
max_parallel_workers = 4
max_parallel_workers_per_gather = 2
max_parallel_maintenance_workers = 2
min_wal_size = 1GB
max_wal_size = 4GB
autovacuum_max_workers = 4
autovacuum_vacuum_cost_limit = 1000
```

`large` (32 GB and more):

```ini
shared_buffers = 8GB
effective_cache_size = 24GB
work_mem = 32MB
maintenance_work_mem = 2GB
max_connections = 300
max_worker_processes = 16
max_parallel_workers = 8
max_parallel_workers_per_gather = 4
max_parallel_maintenance_workers = 4
min_wal_size = 2GB
max_wal_size = 16GB
autovacuum_max_workers = 6
autovacuum_vacuum_cost_limit = 2000
```

Check what the server runs with: `SHOW shared_buffers;`, `SHOW max_connections;` and so on in
`psql`. On a server where these parameters were tuned before, keep the larger of the two values.

## Request time limits {#statement-timeouts}

Every database statement a request runs has a time limit (PostgreSQL's `statement_timeout`), so one
slow query cannot hold a database connection, and with it everyone else's requests, for minutes.
The limit depends on what the request does:

| Request class | Which requests | Variable | Default |
|---|---|---|---|
| Read | Pages and API calls with `GET` or `HEAD`, live updates (the WebSocket), MCP tools that only read (`readOnlyHint`) | `DB_STATEMENT_TIMEOUT_READ_SECONDS` | `10` |
| Write | Every other method (`POST`, `PATCH`, `PUT`, `DELETE`), MCP tools that change data | `DB_STATEMENT_TIMEOUT_WRITE_SECONDS` | `30` |
| Report | AI spend reports, the audit log, sprint analytics, reimbursement claim exports, the admin recomputations and imports, deleting a project or issues in bulk, and the MCP tools `specivo_ai_usage_report`, `specivo_knowledge_report` and `specivo_ai_reimbursement_claims` | `DB_STATEMENT_TIMEOUT_REPORT_SECONDS` | `120` |
| Health | `/health/` | `DB_STATEMENT_TIMEOUT_HEALTH_SECONDS` | `3` |
| Anonymous | Reads by a visitor without an account | `DB_STATEMENT_TIMEOUT_ANONYMOUS_SECONDS` | `2` |

The values are seconds, fractions allowed (`2.5`). With `0` Specivo sets no limit for that class
(not possible for anonymous reads), so the database's own `statement_timeout` applies: none by
default, or one you set with `ALTER ROLE` or `ALTER DATABASE`. The limit applies to each statement,
not to the whole request: a page that runs fifty fast queries is not affected. Time a statement
spends waiting for a row that another change has locked counts toward it. A write is all or nothing: when one of its statements is cut
off, the whole request is rolled back and nothing of it is saved. A search stops at the lower of its own
limit (15 seconds) and the request's.

When a statement runs past the limit, PostgreSQL stops it and Specivo answers:

- **in the browser**, a page that says the request took too long, with status `503` (a part of a
  page loaded in place shows the same message where it would have appeared);
- **over the REST API**, status `503` with the error code `statement_timeout` and
  `details.timeout_seconds`, and the header `X-Specivo-Error: statement_timeout`;
- **over MCP**, a tool error that says the query took too long and how to narrow it (a filter,
  one project, a smaller `limit`, paging).

The limit named in the message is the one that stopped the statement (for an anonymous visitor,
the anonymous one). Each one is logged by the `api` as a warning with the route, the request class and the limit:
`docker compose logs api | grep "Statement timeout"`. If people hit it on a normal page, the
database is usually short of memory or busy with something else: check the
[settings profile](#postgresql-profiles) first. To raise a limit, set its variable in `.env` and run
`docker compose up -d`.

Background tasks, migrations and the command-line tools have no statement limit of their own; they
have [task time limits](#task-time-limits) instead.

## Background task time limits {#task-time-limits}

Every background task has a soft and a hard time limit. Past the soft limit the task is asked to
stop: the long [maintenance jobs](#maintenance-jobs) finish the batch in hand, record where they
are and stop, so the next run resumes there; other tasks stop at once and are retried or run again
on their schedule. Past the hard limit the worker process is ended. The hard limit is the soft
limit plus a tenth of it (at least a minute).

The soft limits are set per family of tasks, in seconds:

| Variable | Tasks | Default |
|---|---|---|
| `CELERY_SOFT_TIME_LIMIT_INDEXING` | Search index and embeddings of changed content, links and glossary matches of one project, concept extraction | `1800` (30 min) |
| `CELERY_SOFT_TIME_LIMIT_MAINTENANCE` | Embedding backfills, search index and link graph rebuilds, model deletion, agent session rebuilds, AI cost recomputation, the nightly link suggestions and vector statistics | `21600` (6 h) |
| `CELERY_SOFT_TIME_LIMIT_REPORTS` | AI spend budget checks, the AI usage summary, agent session refresh | `600` |
| `CELERY_SOFT_TIME_LIMIT_EMAIL` | Notification mail, outgoing webhooks, repository events | `300` |
| `CELERY_SOFT_TIME_LIMIT_RETENTION` | Partitions of the audit log and conversations, purges of old notifications, the wiki trash and expired recordings | `3600` |
| `CELERY_SOFT_TIME_LIMIT_CLEANUP` | Expired tokens, orphaned attachments and conversations | `1800` |
| `CELERY_SOFT_TIME_LIMIT_DEFAULT` | Recurring issues, exchange rates, AI model prices, and tasks added by plugins | `900` |

A few tasks keep shorter limits of their own (recording metadata, the media worker's report, the
Valkey memory check, the audit throttle). An embedding backfill that reaches its limit on a large
instance is retried once and resumes; after that, start it again and it goes on from where it
stopped. Set the variables in `.env`, which every Specivo container reads (the workers apply
them), and run `docker compose up -d`.

## Connection pool {#connection-pool}

The `api` keeps a pool of database connections shared by its pages, REST calls and MCP tool calls:

| Variable | Description |
|---|---|
| `DB_POOL_SIZE` | Connections kept open. Default `10`. |
| `DB_MAX_OVERFLOW` | Extra connections opened under load and closed again afterwards. Default `20`. |
| `DB_POOL_TIMEOUT_SECONDS` | How long a request waits for a free connection before it fails. Default `30`. |

The Celery workers keep no pool: a running task opens its own connection, and one more while it
holds a job's lock, so count two per worker process. Add it up and keep the sum below the server's
`max_connections`, with room for administration and backups:

```text
api processes × (DB_POOL_SIZE + DB_MAX_OVERFLOW)
+ 2 × (celery-worker processes + celery-embeddings processes + 1 for celery-beat)
+ about 10 in reserve (superuser connections, psql, pg_dump)
< max_connections
```

With the bundled stack on a 4-core host: 1 × 30 + 2 × (4 + 1 + 1) + 10 = 52, well under the
`small` profile's 100. `celery-worker` runs one process per CPU, `celery-embeddings` runs
`EMBEDDING_WORKER_CONCURRENCY`. Several `api` containers behind a load balancer each have their own
pool. A larger pool does not make a busy database faster: when requests wait for connections, look
for slow statements first (they are logged, see [Request time limits](#statement-timeouts)).

## Database check {#database-check}

Before it runs the database migrations, the `api` container checks the database it connects to and
writes the result to its log (`docker compose logs api`):

```text
Checking the database at postgresql+asyncpg://specivo:***@db:5432/specivo...
PostgreSQL 19.0, pgvector 0.8.1 (role specivo)
Database check passed.
```

It **stops the start** when Specivo cannot use the database: the container exits, the log says why
and how to fix it, and Docker restarts the container until the database is fixed. That happens when:

- the server is older than PostgreSQL 15;
- one of the extensions Specivo needs, `vector` (pgvector **0.8** or later), `pg_trgm`,
  `btree_gist` and `ltree`, is not installed and the database role cannot create it: the server
  does not provide it, provides a pgvector older than 0.8, or refuses the role. The check tries
  each missing extension in a transaction that it rolls back, so the answer is the server's own.
  pgvector is not a trusted extension: on your own database, unless it is already installed, a
  superuser (or your cloud's admin role) creates it once with `CREATE EXTENSION vector;`;
- pgvector is installed but older than 0.8. Install a newer pgvector on the server and run
  `ALTER EXTENSION vector UPDATE;` as a superuser or the extension's owner.

It **warns and starts** on PostgreSQL 15–17 or on a major newer than 19.

**Administration → Admin Dashboard** shows the PostgreSQL and pgvector versions in its
**Database** card, with the same warnings. The card shows the installed pgvector only.

To check a database before you switch to it, for example a new external one, run the check
against its URL. The exit code is 0 when Specivo can use the database (warnings included), 1 when
it cannot, and 2 when the check cannot run (an invalid URL, or no connection). To keep the
password out of your shell history and the process list, read the URL into a variable first:

```bash
read -rs NEW_DATABASE_URL     # paste postgresql://user:pass@db.example.com:5432/specivo
docker compose exec -e NEW_DATABASE_URL="$NEW_DATABASE_URL" api \
  sh -c 'python -m specivo.cli.db_check --database-url "$NEW_DATABASE_URL"'
```

Without `--database-url` it checks `DATABASE_URL`.

## Long-running maintenance jobs {#maintenance-jobs}

Three jobs go through a whole table, or a project's share of it:

- the **search index rebuild** (**Reindex now** under **Administration → Settings** or in a
  project's search settings, `make reindex-fts`);
- the **link graph rebuild** (**Rebuild link graph** on the project or instance settings,
  `make rebuild-links`, and the hourly backfill of projects never indexed);
- the **embedding backfill of a model** (`POST /api/v1/admin/embedding-models/{id}/backfill/`).

A fourth, `audit_issue_ids`, runs once after the upgrade to 0.19.0 and starts by itself: it fills
the issues each older security audit row names, newest month first, 1,000 rows a batch, and resumes
after a restart until every row has them.

Each works in small batches in id order and commits every batch on its own: about 1,000 rows of the
search index, 100 changed link sources, or 256 chunks to embed. No batch keeps a transaction open
for more than a few seconds, so vacuum keeps up and the database does not pile up write-ahead log
while a job runs on a large instance.

**Resuming.** Each batch also records where the job stands. If a job stops part-way (a failure, a
restarted worker or container, Ctrl-C on the command), starting the same job again for the same
scope continues after the last batch it committed instead of starting over. A new run starts from the
beginning when:

- the previous run finished;
- you ask for it: `?restart=true` on the REST call that starts the job, or `--restart` on the
  command (`make reindex-fts ARGS=--restart`, `make rebuild-links ARGS=--restart`);
- it was asked differently: a link rebuild with
  another `force`, or a search index rebuild after a search language changed.

Only one run of a job per scope can be active at a time. Asking for a second one answers `409`, and the
command line says another run holds the scope.

**Unchanged link sources are skipped.** The link graph rebuild remembers what each issue
description, comment and wiki page looked like when its links were last built, and skips the ones
whose text has not changed since. A text is rebuilt anyway when:

- it holds a link to something missing, or names a project key or a `[[Word:Page]]` page that did
  not exist when it was built: the target may exist by now;
- something it links to changed after its links were built (a page moved to the trash, renamed or
  moved, an issue moved or renumbered), it reaches a page through a redirect left by a rename, or a
  newer file with the name it links to was uploaded;
- a project was created or a project key changed since it was built: a key may name another
  project now. The first rebuild after such a change therefore rebuilds every text once.

Changes up to 10 minutes before a text's last build count as after it, so a change that was still
being saved while the rebuild read the text is never missed. A second rebuild with nothing changed
otherwise only reads. To rebuild everything anyway, for example when links look wrong, add
`?force=true` or `--force` (`make rebuild-links ARGS=--force`).

**Progress.** The settings cards show the running count, and a job that stopped part-way shows
*Stopped after N of about M; the next run resumes there.* Administrators can read the same
records over the REST API:

```bash
curl -H "Authorization: Bearer $TOKEN" https://specivo.example.com/api/v1/admin/maintenance-jobs/
```

Each entry names the job (`embedding_backfill`, `embedding_model_drop`, `fts_reindex`, `link_rebuild`) and its scope
(`instance`, `project:<id>`, `model:<id>`), with `state` (`running`, `done` or `failed`, with the
`error`: the error's type only, the full error is in the worker log), `processed` out of `total` (an estimate from the database statistics for an instance-wide
run, flagged by `total_is_estimate`), `percent`, `started_at`, `last_batch_at` and `attempts`
(1 plus one per resume). `requested_by_id` and `requested_by_login` name who started the current
run, a resume included, and `run_options` how (`restart`, and `force` for a link rebuild); both
are empty for a run the instance started itself (the hourly link backfill, the backfill after an
upgrade, a command-line run). Asking for a run also writes `maintenance_run_requested` to the
[audit log](audit-log.md#embedding-models). A job that still says `running` but whose `last_batch_at` is old lost its
worker; start it again to resume. The status endpoints of each job carry the same record as `job`:
`.../search/reindex/status/`, `.../links/rebuild/status/`,
`/api/v1/admin/embedding-models/{id}/backfill/status/` and, for a model being dropped,
`/api/v1/admin/embedding-models/{id}/drop/status/`. A model's drop is a background task that
tries again with growing pauses; its status says `stale: true` when its task was lost, and another
`DELETE` of the model starts it again (see [Changing the model](semantic-search.md#changing-the-model)).

A project manager who is not an administrator sees a project's search index and link rebuild
progress (`state`, `processed`, `total`, `resumable`) and source count, but not the job's `cursor`,
`params`, `task_id` or who started it, nor how many link sources were rebuilt or skipped and the per-source errors:
those depend on links into projects the manager may not see.

A failed embedding backfill is retried once after a minute. Until then it keeps the model's run
lock, so no other backfill of the model starts in between, and the retry resumes only if the job is
still the one that failed. A backfill whose model produces no vectors (its files were removed) stops
with `EmbeddingUnavailableError` rather than finishing with nothing embedded.

## Email (SMTP)

Specivo can send e-mail for [notifications](../notifications/index.md) (mentions, assignments,
comments and, if a person turns them on, status and field changes) and for password resets if you
configure SMTP. It works fine without email: notifications simply stay in the app.

```bash
# .env
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_TLS=true
SMTP_USER=notifications@example.com
SMTP_PASSWORD=...
```

All mail about one issue has the same subject, `[KEY-123] issue subject`, and refers to the same
thread, so mail clients group it into one conversation; the first line of each mail says what
happened ("Assigned to you by …", "… commented"). Every mail carries a `Message-ID`, a `Date` and
`Auto-Submitted: auto-generated`, so out-of-office replies are not sent back. Mail about an issue
also carries `X-Specivo-Issue`, `X-Specivo-Project` and `X-Specivo-Event` (`assignment`,
`updated`, `comment` or `mention`), and a `List-Id` per project, for filtering rules.

Each person's mail is written in their own language, the one under **Preferences**, or the
instance's default language if theirs is not available, and its time is shown in their timezone.
It ends with a link to the issue, or to the comment, built from [`APP_URL`](#public-address-app_url).
If `APP_URL` is empty, the link is left out. If it still points at `localhost`, so does the link,
and Specivo logs a warning at start-up.

Notification mail follows the notification in the app. Mentions, assignments and replies are sent
within seconds. Comments and other events wait for each person's delay (10 minutes by default, set in
their [notification settings](../notifications/settings.md)) and go out as one combined mail per
issue, and nothing is sent for a notification the person already read. A job that runs every minute
sends the delayed mail. The bundled `celery-beat` and `celery-worker` containers run it without any
change. If you run your own beat scheduler, or a worker that does not read the default `celery` queue,
make sure the task `specivo.tasks.notifications.sweep_notification_emails` is scheduled every minute and consumed; otherwise only the
immediate mail is sent. Reminders of [client requests](../integrations/client-requests.md#reminders)
need `specivo.tasks.conversations.sweep_request_gaps` every five minutes.

Mail goes only to people who can open the issue, so the subject of a private issue never reaches
anyone else. Someone mentioned with `@username` gets a mail saying so; if they also watch the issue
or are assigned to it, that is the only mail they get about the comment.

`Message-ID`s end in the domain of `SMTP_FROM`. To use another one, for example when the from
address is on a shared mail provider's domain, set it:

```bash
# .env
SMTP_MESSAGE_ID_DOMAIN=specivo.example.com
```

The value must be a plain host name (letters, digits, hyphens and dots); Specivo refuses to start
with anything else. If it is not set and the domain of `SMTP_FROM` is not a plain host name, the
host of `APP_URL` is used.

## Incoming mail {#incoming-mail}

Specivo can receive mail, so people can answer issue notifications by e-mail. It is off until an
administrator turns it on under **Admin → Incoming mail**, and nothing is stored or processed before
that. Setting it up, the sources and the settings page are described in
[Incoming mail](incoming-mail/index.md). The limits and paths are set in `.env`:

```bash
# .env
MAIL_IN_STORAGE_DIR=data/mail_in
MAIL_IN_MAX_MESSAGE_MB=25
MAIL_IN_RAW_RETENTION_DAYS=30
MAIL_IN_LOG_RETENTION_DAYS=400
```

**Storage and retention**

| Variable | Default | Meaning |
|---|---|---|
| `MAIL_IN_STORAGE_DIR` | `data/mail_in` | Where each received message is kept as it arrived, one file per message, readable only by the app. Keep it on the data volume (the default is). |
| `MAIL_IN_MAX_MESSAGE_MB` | `25` | The largest message accepted, `1` to `100`. A larger one is logged from its headers only and refused. |
| `MAIL_IN_STORAGE_QUOTA_MB` | `10240` | Raw mail kept on disk at once, shared by all sources (each gets an equal share unless an administrator sets one). At least `MAIL_IN_MAX_MESSAGE_MB`. When it is full, sources are told to try again later. |
| `MAIL_IN_RAW_RETENTION_DAYS` | `30` | Days a received message is kept, `1` to `365`. It holds quoted text and personal data, so a daily job deletes it after that. |
| `MAIL_IN_LOG_RETENTION_DAYS` | `400` | Days the log line of a message is kept, `30` to `3650`, and at least `MAIL_IN_RAW_RETENTION_DAYS` (Specivo refuses to start otherwise). Once the raw message is deleted, the line keeps only metadata (no subject or addresses); it lets Specivo recognise a reply that is sent again, so the reply address lifetime cannot exceed it. |

**Sources**

| Variable | Default | Meaning |
|---|---|---|
| `MAIL_IN_HTTP_RATE_LIMIT_PER_MINUTE` | `120` | Requests per minute to HTTP sources from one client address. More get `429`. Kept in Valkey, so it applies only with `RATE_LIMIT_ENABLED` on. |
| `MAIL_IN_SOURCE_MESSAGES_PER_HOUR` | `600` | Messages per source per hour. Kept in Valkey, so it applies only with `RATE_LIMIT_ENABLED` on. |
| `MAIL_IN_HTTP_READ_SECONDS` | `120` | How long an HTTP source waits for the whole message, up to `3600`. |
| `MAIL_IN_DELIVERY_CONCURRENCY` | `4` | Messages stored at once per process, `1` to `64`. |
| `MAIL_IN_POLL_INTERVAL_SECONDS` | `60` | Time between IMAP polls, `10` to `3600`. |
| `MAIL_IN_POLL_BATCH` | `50` | Most messages fetched per mailbox per poll, up to `1000`. |
| `MAIL_IN_POLL_SOURCE_SECONDS` | `60` | Time budget per mailbox per poll, `5` to `600`. |
| `MAIL_IN_IMAP_TIMEOUT_SECONDS` | `30` | Timeout of each IMAP network step, up to `300`. |
| `MAIL_IN_IMAP_COMMAND_SECONDS` | `300` | Longest time one IMAP command may take, up to `3600`. |
| `MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS` | `false` | Let IMAP sources reach mail servers on private or loopback addresses (and plain-text IMAP). See [Mail servers on your own network](incoming-mail/imap-source.md#mail-servers-on-your-own-network). |

**Replies**

| Variable | Default | Meaning |
|---|---|---|
| `MAIL_IN_REPLY_USER_PER_HOUR` | `30` | Replies one person can add by e-mail in an hour, across all issues. |
| `MAIL_IN_REPLY_ISSUE_PER_HOUR` | `60` | Replies one issue can receive by e-mail in an hour. |
| `MAIL_IN_NOTICE_PER_HOUR` | `3` | Refusal notices one person can receive in an hour. |
| `MAIL_IN_NOTICE_PER_DAY` | `10` | Refusal notices one person can receive in a day. |

The reply limits count replies that became comments. The attachment size limit of mailed attachments
is `ATTACHMENT_MAX_SIZE_MB`, as for uploads.

A message delivered again with the same bytes, through one source or two, is stored and processed
once. Jobs the bundled `celery-beat` runs keep it moving: `specivo.tasks.inbound_mail.sweep_inbound_messages`
(every minute: messages whose processing was lost or is due for a retry), `specivo.tasks.inbound_mail.poll_mail_sources` (every
`MAIL_IN_POLL_INTERVAL_SECONDS`) and `specivo.tasks.inbound_mail.purge_inbound_mail` (daily, 02:45 UTC:
raw files and log lines past their retention). If you run your own beat scheduler, schedule all three.

## Public address (APP_URL)

Specivo builds every address that leaves the instance from `APP_URL`: the links in emails, the
webhook URL of a [repository integration](../integrations/repositories.md), the redirect and
back-channel logout URIs of a [single sign-on](single-sign-on/index.md) provider and its
[SCIM](single-sign-on/scim.md) base URL. It never takes them from the address the browser used,
which a client can forge. Set it to the scheme, host and port (if not the default) that people and
other systems use to reach Specivo, without the `STEALTH_PREFIX`, and restart:

```bash
# .env
APP_URL=https://specivo.example.com
```

The default, `http://localhost:8030`, only works on the machine Specivo runs on. While `APP_URL`
is empty or names this machine (`localhost` or a `*.localhost` name, `127.0.0.1` or another
loopback address, `::1`, `0.0.0.0`):

- the pages that show these URLs for copying (project **Settings → Repositories**, and the
  **Connection** and **Provisioning (SCIM)** sections of a single sign-on provider) show a
  warning with the current value;
- with `DEBUG=false`, the web app and the background worker each log one warning when they start.

When `APP_URL` is a real address but you opened the page under another host name, the same pages
say so: the URLs you copy carry the `APP_URL` host, which may not be the one that reaches this
instance.

## Path prefix (STEALTH_PREFIX)

`STEALTH_PREFIX` serves the whole instance under a path of your choosing, so a scanner probing
known addresses (`/login/`, `/api/v1/`, `/static/`) finds nothing:

```bash
# .env
STEALTH_PREFIX=/x7k2-tracker
```

It covers everything: the web pages, their stylesheets, scripts, fonts and images, the API, the
[MCP](../ai-agents/connecting.md) endpoint, repository webhooks, single sign-on and SCIM, the
health check, the [live updates socket](#live-updates-websockets), the installable app (its start
page and scope) and the API docs. With the setting above, people sign in at
`https://specivo.example.com/x7k2-tracker/` and agents connect to
`https://specivo.example.com/x7k2-tracker/mcp/`. Every link, form, redirect and request the
pages make stays under the prefix, and so do the links in rendered Markdown (issue references,
`[[wiki links]]` and attachments). Links you write in Markdown with a path of their own
(`[spec](/issue/ACME-12/)`) get the prefix too, and a link copied from the address bar, which
already has it, is left as it is.

A request outside the prefix gets a bare `404 Not Found` that names neither Specivo nor the
prefix. Only `robots.txt` and the sitemap stay at the root, and an instance with a prefix is never
indexed (see [Search engines](#search-engines)).

- **Format.** One or more path segments of letters, digits, `.`, `_`, `~` and `-`. The leading
  slash is added and a trailing one dropped. It may not start with a path Specivo serves itself
  (`/api`, `/static`, `/projects`, `/login` and the like); Specivo does not start with such a
  value. Keep `APP_URL` without the prefix: Specivo adds it.
- **Reverse proxy.** Pass the path through unchanged. The proxy forwards
  `https://specivo.example.com/x7k2-tracker/...` to Specivo as `/x7k2-tracker/...`; it must not
  strip the prefix or rewrite it. The bundled nginx already does this, and reads the same
  `STEALTH_PREFIX` from `.env` for its cache, health check, MCP streaming and WebSocket rules.
  Write it there without a trailing slash.
- **Changing it.** Restart after a change. Bookmarks, an installed app, MCP client settings,
  repository webhooks and the addresses registered at an identity provider all hold the old
  path and must be updated. Links stored in Markdown keep working: Specivo adds the prefix when
  it renders them.

## Search engines

Search engines index nothing by default. Every response carries
`X-Robots-Tag: noindex, nofollow, noarchive`, `/robots.txt` is `Disallow: /`, and
`/sitemap.xml` answers 404.

Indexing is opt-in, and it only ever covers pages a visitor without an account can already read.
A page becomes indexable when all of these hold:

1. **Search engine indexing is on**: the checkbox **Let search engines index public pages** in
   **Administration → Settings → Anonymous access**, or `SEARCH_ENGINE_INDEXING=true`. The
   checkbox wins over the variable.
2. **Anonymous access is on** (the switch in the same card).
3. **The project is public, active and opted in** to anonymous access for issues, wiki or both.
4. **The page is served without an account**: the project list, the project page, its issue list,
   issue pages and wiki pages.

What stays `noindex` whatever the setting: private projects, projects not opted in, archived
projects, private issues and comments, anything a signed-in visitor sees, sign-in and password
pages, error pages and redirects, administration, the JSON API and MCP. Search result pages, and
any public page opened with a query string (filters, sorting, paging), are sent with
`noindex, follow`: crawlers may follow their links but do not index them. Indexable pages keep
`noarchive` and `Cache-Control: no-store`, and carry a `<link rel="canonical">` built from
[`APP_URL`](#public-address-app_url); issue and wiki pages also get a short
`<meta name="description">` from their text.

While indexing applies and at least one project is readable:

- **`/robots.txt`** allows `/projects/`, the readable projects' pages (`/projects/KEY/`) and
  issues (`/issue/KEY-`), disallows everything else and names the sitemap.
- **`/sitemap.xml`** is a sitemap index. It points at `/sitemaps/projects.xml` (the project list,
  project pages and issue lists) and at per-project sitemaps of issues and wiki pages, at most 5,000
  URLs each (`/sitemaps/KEY/issues-N.xml`, `/sitemaps/KEY/wiki-N.xml`). They list only the issues and
  wiki pages a visitor without an account can open, with their last change. Links are built from
  `APP_URL`, so set it to the public address first.

Changes apply on the next request: turning anonymous access or indexing off, or opting a project
out, removes it from `robots.txt` and the sitemap and restores `noindex` at once. Search engines
drop pages they already indexed on their own schedule.

An instance with a `STEALTH_PREFIX` is never indexed: `robots.txt` and the sitemap are served at
the root and would reveal the prefix.

**Keeping one public project out of search engines.** Indexing is instance-wide. To exclude a
project while leaving it readable without an account, write your own `robots.txt` in the admin
setting `robots_txt` (or `ROBOTS_TXT`), which replaces the generated one, for example:

```text
User-agent: *
Allow: /projects/$
Allow: /projects/ACME/
Allow: /issue/ACME-
Disallow: /

Sitemap: https://specivo.example.com/sitemap.xml
```

The sitemap still lists every readable project; leave the `Sitemap:` line out if that matters.

**Repository activity.** Issue pages of a public project can show repository activity: commit
messages, branch names and pull request titles. Once the project is indexable, search engines can
pick that text up too. Decide before making a project public and turning indexing on.

## Search rate limits

Every search runs the query through the database, and a hybrid or semantic search also runs the
[embedding model](#semantic-search-model) on the server's CPU (in the `celery-embeddings` worker,
see [Where search queries are embedded](#query-embedding)). So searches are limited per client
address, on the search page and on the REST search endpoint (`GET /api/v1/search/`), in every mode,
for people with and without an account. People without an account get the same search as everyone
else, hybrid by default, but only over what they may read without signing in.

| Variable | Purpose / default |
|---|---|
| `SEARCH_RATE_LIMIT_ANONYMOUS_PER_MINUTE` | Searches per minute one client address may run without signing in. Default `10`. |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | Searches per minute one client address may run while signed in. Default `60`. It is higher because a whole office behind one address shares it. |
| `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` | Seconds a query's embedding is kept in Valkey, so a repeated query, or the next page of results, does not run the model again. Default `300`; `0` turns the cache off. |

The two budgets are separate, and the search page and the REST endpoint share them: moving from one
to the other does not start a new count. An IPv6 client is counted by its /64, like the other
per-address limits. Opening the search page without searching does not count.

Over a limit, the search page shows a short page saying that searching is paused and when the
visitor can try again, with status `429` and a `Retry-After` header (in seconds). The REST API
answers `429` with its usual JSON error, code `rate_limit_exceeded`, and the same header. Every
other rate-limited web page answers the same way, with general wording.

Behind a reverse proxy, set [`TRUSTED_PROXIES`](#client-addresses-behind-a-proxy), or every visitor
shares the proxy's budget. If Valkey is unavailable, searches are not limited, as with every other
rate limit, and `RATE_LIMIT_ENABLED=false` turns all rate limits off.

## AI report rate limits

AI usage charts and spend reports group a person's or a project's whole AI usage and convert its
amounts, so each person has a budget per minute for them. It is shared by My AI usage (its charts),
the project and instance AI spend report pages, the report API (`GET /api/v1/projects/{key}/ai-usage/report/`
and `GET /api/v1/ai-usage/report/`, JSON and CSV) and the MCP report tool.

| Variable | Purpose / default |
|---|---|
| `AI_REPORT_RATE_LIMIT_PER_MINUTE` | Charts and reports per minute one person may load. Default `30`. |
| `AI_REPORT_RATE_LIMIT_ADMIN_PER_MINUTE` | The same for administrators, who also read the instance report. Default `120`. |
| `AI_USAGE_CHART_CACHE_SECONDS` | Seconds the My AI usage chart data is kept in Valkey for the same person and filters. A new, edited or deleted entry shows at once; exchange rates, prices and plans changed meanwhile show within this time. Default `60`; `0` turns the cache off. |

Over the limit, a page shows the rate-limit page and the API answers `429` with code
`rate_limit_exceeded`, both with `Retry-After`. Whatever is asked for, a chart has at most 120
points (days, weeks, months, quarters or years, by the range of the entries shown), and a spend
report grouped by day or week over a long range is grouped by week or month instead.

## Client addresses behind a proxy

Specivo uses the client's IP address for the per-address rate limits (sign-in, single sign-on,
anonymous reads, [search](#search-rate-limits)), for the address shown on each session, for API key IP allowlists and for the
security audit log. Behind a reverse proxy, the connection comes from the proxy. Each proxy appends
the address it received the request from to the `X-Forwarded-For` header, so the client's address
is in that header. Two settings decide what Specivo believes:

- **`TRUSTED_PROXIES`**: the address of the proxy that connects to Specivo. Only a connection from
  one of these addresses may name the client. A connection from anywhere else is the client,
  whatever header it sends. Default `[]`: nothing is trusted.
- **`TRUSTED_PROXY_HOPS`**: how many proxies in a row stand in front of Specivo. The client is the
  entry that many places from the right of `X-Forwarded-For`. Everything to the left of it was
  written by the client and is ignored, so nobody can choose their own address by sending the
  header. Default `1`.

List the proxy's exact address, not a whole private range: anything in a trusted range could name
any client.

**Both settings are security-relevant.** With `TRUSTED_PROXY_HOPS` higher than the real number of
proxies, or a trusted range wider than your proxies, a client writes its own address into
`X-Forwarded-For` and Specivo believes it. It can then step around the per-address rate limits and
API key IP allowlists, and put any address it likes into the audit log. Per-address audit rows
(for example a recording played from a second address) are capped per person and hour, so
choosing addresses cannot flood the audit log, but the addresses in it are only as reliable as
these two settings.

### The bundled stack

The bundled nginx reads the same two settings at start (its entrypoint script writes them into its
configuration, and an invalid value stops nginx with a message). It then takes the client's address
from `X-Forwarded-For` for its own access log and for the connection limits on recordings and MCP
(see [Meeting recordings](#meeting-recordings)). Its handling of `TRUSTED_PROXY_HOPS` is not a
count: nginx skips the addresses in `TRUSTED_PROXIES` from the right and takes the first one it
does not trust. This matches the app when every proxy between the client and Specivo is listed in
`TRUSTED_PROXIES`. So list an outer proxy there too (see [Another proxy in front of nginx](#another-proxy-in-front-of-nginx)).
Only the connection limits and the nginx log depend on that; the app's own rules are above.

`docker-compose.yml` puts nginx and the api on their own network, `proxy`
(`10.213.47.0/29`), with nginx at the fixed address `10.213.47.2`, and sets
`TRUSTED_PROXIES=["10.213.47.2/32"]`. Docker hands out automatic addresses, such as the api's,
only from `10.213.47.4/30`, so they never collide with nginx's. Nothing else is on that network,
the api publishes no port, and nginx appends the address it saw, so it works without changes. If
that range is already used on your host (`docker compose up` fails with "Pool overlaps"), pick
another one in `.env`. Change all three together, and keep the nginx address inside the subnet
but outside the range:

```bash
# .env
SPECIVO_PROXY_SUBNET=10.99.0.0/29
SPECIVO_PROXY_IP_RANGE=10.99.0.4/30
SPECIVO_NGINX_IP=10.99.0.2
```

`TRUSTED_PROXIES` follows `SPECIVO_NGINX_IP` unless you set it yourself. Set these in `.env`: the compose file reads no other file.

### Another proxy in front of nginx

When an HTTPS terminator or a CDN forwards to the bundled nginx, there are two proxies in a row.
The outer one writes the client's address and nginx appends the outer proxy's address, so set:

```bash
# .env
TRUSTED_PROXY_HOPS=2
# The outer proxy's address as the bundled nginx sees it. On the same host that is the
# gateway of the proxy network, 10.213.47.4 with the default subnet.
TRUSTED_PROXIES=["10.213.47.2/32","10.213.47.4/32"]
```

Trusting the gateway is safe only when nothing else can reach the published port directly: bind it
to loopback (see below) or firewall it. Otherwise a direct client can choose its own address for
the connection limits.

- **nginx on the host** (for example the one that holds your certificates and forwards to
  `127.0.0.1:9933`): `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` appends the
  client's address. The bundled nginx then appends the address Docker connects it from, the
  gateway of the `proxy` network (`10.213.47.4` with the default subnet). Use `$remote_addr`
  instead of `$proxy_add_x_forwarded_for` if you want the outer proxy to drop a header the client
  sent.
- **Caddy**: `reverse_proxy` sets `X-Forwarded-For` to the client's address and does not pass on
  a header the client sent, unless you configure Caddy's own `trusted_proxies`.
- **Traefik**: appends the client's address. Leave `forwardedHeaders.insecure` off on the
  entry point, so a header the client sent is not passed through as if Traefik had written it.
- **Cloudflare**: appends the visitor's address. Nginx must then only accept connections from
  Cloudflare (firewall the published port to Cloudflare's address ranges), because a request that
  goes around Cloudflare can put anything in the extra entry.

**Docker's userland proxy.** When Docker relays a published port through its userland proxy, the
connection reaches nginx from the gateway of the `proxy` network (`10.213.47.4` with the default
subnet), not from the client. Then every client has one address for nginx and for the app: the
per-address limits and the audit log cannot tell clients apart. Check with the audit log as below.
On Linux, turn the userland proxy off in `/etc/docker/daemon.json` (`{"userland-proxy": false}`,
then restart Docker), so the connection keeps the client's address. If your Docker host cannot do
that, keep an outer proxy in front and set the settings above.

With `TRUSTED_PROXY_HOPS=1` and an outer proxy, every client appears as the outer proxy's
address. When the outer proxy runs on the same host, that is the gateway of the `proxy` network,
`10.213.47.4` with the default subnet. **If the audit log, the sessions list or the "Last login"
addresses show only that one address, you need `TRUSTED_PROXY_HOPS=2`.** It is safe, but everyone
shares one rate limit bucket, API key IP allowlists can't tell clients apart, and the audit log
can't show where a request came from. With a hop count higher than the real number of proxies,
clients can choose their address. Count exactly.

When the outer proxy is the only way in, publish the bundled nginx on the loopback address only.
Otherwise a client that connects to the published port directly skips the outer proxy and can put
any address in the entry the outer proxy would have written:

```bash
# .env
SPECIVO_PORT=127.0.0.1:9933
```

The outer proxy then forwards to `127.0.0.1:9933`. A firewall rule that allows the port only from
the outer proxy works too.

To check the setting, sign in from another device or send a request with a wrong API key, then
open **Admin → Audit log**: the newest row must show that device's address, not
`10.213.47.4`.

### Without the bundled nginx

If your own proxy (nginx, Caddy, Traefik) connects straight to the api, set `TRUSTED_PROXIES` to
that proxy's address and keep `TRUSTED_PROXY_HOPS=1`. For nginx, the usual
`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` is right: it appends the client's
address.

```bash
TRUSTED_PROXIES=["192.0.2.10/32"]
```

## Calendar feeds {#calendar-feeds}

People can subscribe to their Specivo dates from a calendar application through a secret feed
address (see [Calendar feeds](../getting-started/calendar-feeds.md)). Feeds are on by default.

### Turn feeds off or on

To turn feeds off for the whole instance, open **Administration**, **Settings**, and select
**Turn off** in the **Calendar feeds** card, then confirm. Or call the API as an administrator:

```bash
curl -X PATCH https://specivo.example.com/api/v1/admin/settings/calendar-feeds/ \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

While feeds are off, every feed address answers 404 and nobody can create a feed or give one a new
address; people can still list and revoke theirs. Turn them on again (**Turn on**, or
`{"enabled": true}`) and the existing addresses work again. `GET` on the same address says whether
feeds are on.

Every change is recorded in the [audit log](audit-log.md) as `calendar_feeds_switch_changed`, with
the old and new state and the number of active feeds. Turning feeds off works with an
administrator's API key too, for incident automation; turning them on needs an administrator
signed in, because it brings every existing address back. The generic
`PATCH /api/v1/admin/settings/` no longer changes `calendar_feeds_enabled`: it answers 422
`setting_managed_elsewhere` and names this endpoint.

### Revoke a person's feeds

To end every feed address of one person without deactivating the account (a lost phone, a feed
address pasted somewhere it should not be), open **Administration**, **Users**, the person, and
select **Revoke all calendar feeds** in the **Calendar feeds** card, then confirm. Or, from a
signed-in session:

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/calendar-feeds/revoke/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

The answer says how many feeds were revoked (`{"revoked": 2}`). An API key gets 403
`api_key_not_allowed`, and there is no MCP tool for it. The revoke is recorded in the audit log as
`calendar_feeds_revoked`, with the count and never an address. Other people's feeds are not
touched; the person can create new feeds afterwards. The person's sessions stay.

### Sign a person out everywhere

Which button to use: **Revoke all calendar feeds** when only a feed address got out; **Sign out
everywhere** when you suspect someone else is using the account. The second ends every session of
the person on every device and revokes all of their calendar feeds in one step. Open
**Administration**, **Users**, the person, select **Sign out everywhere** in its card, then
confirm. Or, from a signed-in session:

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/sign-out-everywhere/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

The answer gives both counts (`{"sessions_revoked": 3, "calendar_feeds_revoked": 2}`). A pending
email address change and unused password reset links of the person stop working too. API keys, the
password and the account status are not changed: reset the password or deactivate the account as
well if you need to. To sign yourself out everywhere, use your own sessions page instead. An API key gets 403 `api_key_not_allowed`, and there is no MCP tool for it.
It is recorded in the audit log as `member_change` with the action `signed_out_everywhere` and both
counts.

Specivo also revokes a person's feeds on its own wherever it ends their other credentials: an
administrator's password reset (in the admin pages, the API or `make reset-password`),
expiring legacy passwords, the person's forced password change, a reset through the "forgot
password" email link, a change of the person's email address (confirmed by the person, or set by an
administrator), "sign out everywhere" (the person's own, `POST /api/v1/auth/logout-all/`, or an
administrator's), deactivating the account, and an identity provider removing the person (SCIM, or
back-channel logout set to deprovision). Each of these records the number of revoked feeds as
`calendar_feeds_revoked` in its own audit entry. Reactivating an account does not bring its feeds
back: any it still had are revoked then. A person's own password change keeps their feeds.

### Feed addresses in proxy logs

The feed's secret is part of its URL path (`/calendar/feeds/<token>.ics`, after `STEALTH_PREFIX`).
The bundled nginx and Specivo's own logs cut it to its first 8 characters. A proxy you put in front of
Specivo logs the whole path unless you tell it otherwise. For nginx, cut the token in the access log
and keep error logging for that path to critical errors:

```nginx
# In the http block: the feed token cut to its first 8 characters
map $request_uri $specivo_log_uri {
    "~^(?<feed>[^?]*/calendar/feeds/[A-Za-z0-9_-]{0,8})" "${feed}...";
    default $request_uri;
}
log_format specivo '$remote_addr - [$time_local] "$request_method $specivo_log_uri" $status';

# In the server block
access_log /var/log/nginx/specivo.log specivo;
location /calendar/feeds/ {
    error_log /var/log/nginx/error.log crit;
    proxy_pass http://localhost:9933;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

In Caddy (2.8 or later), leave those requests out of the access log with `log_skip /calendar/feeds/*`
in the site block.

## MCP sessions

An AI agent connected over MCP (Streamable HTTP, at `/mcp/`) holds a session that it names in the
`Mcp-Session-Id` header of every request. Specivo keeps each session in Valkey, so it survives the
agent's computer going to sleep, a dropped network connection and a restart of Specivo: when the
agent comes back with its session id, the session works as before.

| Variable | Purpose |
|---|---|
| `MCP_SESSION_TTL_SECONDS` | How long a session may go unused before it expires. Every request starts the period again, so a session in use never expires. Default `604800` (7 days). After it, the agent's next request is answered with HTTP 404, and an MCP client then opens a new session by itself. |
| `MCP_SESSION_IDLE_TIMEOUT_SECONDS` | How long an unused session is kept in memory. Only frees memory: the next request rebuilds the session from Valkey. Default `3600` (1 hour). |

Sessions survive a restart of the cache server only when it saves its data to disk. The bundled Valkey
does (append-only file); Specivo logs a warning at startup when an external Redis server does not.
Without it, agents connected when the cache server restarts start new sessions.

The legacy SSE transport (`/mcp/sse/`) keeps no sessions: an agent whose event stream drops
reconnects and carries on, but a request it sends while the stream is down fails once. Configure
agents for Streamable HTTP (`"type": "http"`, URL ending in `/mcp/`) where they support it.

### Proxies in front of Specivo

MCP responses are streamed. The bundled nginx is already set up for this. If another proxy (Caddy,
Traefik, a load balancer, Cloudflare) stands in front of Specivo, make sure that for `/mcp/` it:

- **does not buffer responses.** nginx: `proxy_buffering off;`. Specivo also sends
  `X-Accel-Buffering: no`, which nginx-based proxies obey.
- **allows long-lived responses.** An agent keeps a stream open for as long as it is connected,
  and Specivo sends a keep-alive on it every 15 seconds. A read timeout of at least a minute is
  enough; the bundled nginx uses `proxy_read_timeout 24h;`.
- **uses HTTP/1.1 or later to Specivo** with keep-alive. nginx: `proxy_http_version 1.1;` and
  `proxy_set_header Connection "";`.
- **accepts request bodies of up to 4 MB.** Specivo refuses a larger MCP request with HTTP 413
  before reading it, reads no body before the API key is checked, and answers 408 to a body that
  takes more than 60 seconds to arrive (the largest tool call, a 1 MB transcript import, fits with
  room to spare). The
  bundled nginx sets `client_max_body_size 4m;` on `/mcp/` and, like most proxies, takes in a whole
  body before it passes the request on, so the key check runs after the proxy has the body; a proxy
  in front may refuse larger bodies earlier, but should not refuse smaller ones.
- **allows enough open connections per client.** The bundled nginx allows 64 open `/mcp/`
  connections per client address and answers HTTP 429 past that (`limit_conn specivo_mcp 64;`).
  An agent holds one event stream plus one connection per tool call running, and Specivo runs at
  most 64 tool calls at once, so this only stops one address from holding many bodies open. Behind
  a proxy that does not pass the client's address on to nginx, every client shares the proxy's
  address and this one limit: raise it there, or apply a per-client limit at that proxy instead.

An agent's event stream stays open only while its API key is usable: a stream opens only for a key
that is valid right now, and an open one is closed within a minute of its key being revoked or
expiring (or its owner being deactivated). Every tool call checks the key as well.

A proxy that cuts a stream does not end the session: the agent reconnects and carries on.

## Meeting recordings {#meeting-recordings}

A meeting can hold one audio or video recording (MP3, M4A/MP4, Ogg, WAV or WebM), up to
`MEETING_MEDIA_MAX_SIZE_MB` (default 500 MB). Other attachments stay limited to 50 MB.

- **The bundled nginx** raises its 50 MB body limit for the upload route only,
  `/api/v1/projects/<key>/meetings/<n>/media/` (after the `STEALTH_PREFIX` if you set one), to a
  fixed ceiling of 2 GB. It passes that body to Specivo as it arrives, without buffering it to
  disk. Specivo checks the caller before it reads the body and enforces `MEETING_MEDIA_MAX_SIZE_MB`
  itself (at most `2000`), so you change the limit in `.env` only.
- **A proxy of your own in front of Specivo** (nginx on the host, Caddy, Traefik, a load
  balancer or a CDN) must accept a request body as large as `MEETING_MEDIA_MAX_SIZE_MB` plus
  1 MB on that route. nginx: `client_max_body_size 501m;` in a `location` for it (or for the
  whole server). Caddy and Traefik have no body limit by default. Many CDNs cap uploads at
  100 MB; set a lower `MEETING_MEDIA_MAX_SIZE_MB` behind one. An upload over the proxy's limit is
  refused by the proxy with its own `413` page.
- **Playback and download connections** (`.../media/stream/` and `.../media/download/`) are limited
  per client address: 20 open at once, then `429`. The address is the client's, as the proxy
  settings above decide it; IPv6 clients count per /64 network, so one host with many addresses
  gets one allowance. The whole instance may hold 200 playback or download connections at once.
  The bundled nginx gives up on a client that does not read for 60 seconds (its default, set
  explicitly on these routes; the timeout restarts on each write, so a slow read that keeps going is
  not cut off).
- **Upload connections** (`.../media/`) are limited in the bundled nginx too: 4 open at once per
  client address (counted like playback, IPv6 per /64), which leaves room for a second person
  behind one address, and 200 on the whole instance; one more gets `429`. Only uploads count;
  deleting a recording does not. nginx counts a connection before Specivo has checked who sends
  it, so the 200 are only a backstop: the instance-wide bound that matters is
  `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL` below (default 20), which Specivo counts after
  authentication. The per-user upload cap below applies as well. As with playback,
  behind a proxy of your own that nginx does not trust (see
  [Client addresses behind a proxy](#client-addresses-behind-a-proxy)), every client shares one
  address, and the whole instance gets 4 uploads at once. When Specivo refuses an upload before
  its body has arrived, nginx stops passing the body on, closes the connection after the answer
  and throws away what the client still sends for at most 10 seconds (`lingering_time`, set on
  this route); the connection counts against the limits until then.
  Without the bundled nginx, Specivo's refusal carries `Connection: close` and Specivo closes the
  connection once the answer is sent instead of reading the rest of the body. A proxy of your own
  that streams request bodies to Specivo then stops there too; one that buffers the whole body
  first (nginx's default, `proxy_request_buffering on`) has already taken it in.
- **Playback and download per user:** `MEETING_MEDIA_MAX_STREAMS_PER_USER` (default 10, `0` turns
  it off) bounds the playback and download responses one user has open at the same time, whatever
  their addresses, so one account cannot take the instance's 200 connections alone. A request
  counts from when it is accepted until its last byte is sent, it fails, or the client goes away;
  each range request of a player counts only while it is open, and a `HEAD` request does not
  count. One more gets `429` with the code `media_streams_busy` and a `Retry-After: 5` header,
  and is not written to the audit log. API clients should wait that long and retry. The players
  on the meeting page and the speakers page try again by themselves: after 5 seconds, up to three
  times, with a short note under the player; after the last try the note says that too many
  recordings are open in other tabs or apps, and a **Try again** button starts over. Requests
  through an API key count against the person the key acts for: a person's own key, or an
  agent working for that person, shares the person's allowance, so a person's browser tabs,
  API keys and agents together hold at most this many; an agent that works for nobody has its
  own. The count lives in Valkey; if Valkey cannot be reached, playback is allowed and a
  warning is logged.
  A response cannot keep its place by reading slowly. A download is ended once its first 60
  seconds have passed if it sent less than 8 KiB per second over the last 60 seconds. Playback
  counts only the time Specivo waits for the player to read, because a browser reads ahead and
  then stops reading until it has played what it holds, and a paused player reads nothing: a
  playback response is ended when one wait lasts 2 minutes (the player stopped reading), or
  when the player reads less than 8 KiB per second over 60 seconds of such waiting (a wait of
  30 seconds or more counts as a pause, not as slow reading, once the player has read at least
  480 KiB since its last pause). Both end after 6 hours, however
  fast. Specivo resets the connection, dropping what it still had queued for the reader. The
  bundled nginx closes its side once it has passed on what it had already received from
  Specivo (a few MB at most): a reader that has stopped is dropped by nginx's 60-second send
  timeout, and one that trickles keeps its connection only that much longer. Specivo frees the
  place at once and logs two lines at `INFO`: `Ended a file response`, with the reason
  (`too_slow`, `stalled` or `too_long`), and `Reset the connection of an answer cut on purpose`.
  Neither needs an alert. Any other answer left unfinished is reset the same way and still
  logged by uvicorn at `ERROR` (`ASGI callable returned without completing response.`). Nothing is written to the audit log. A browser player whose
  connection was ended this way asks again with a range request when it needs more and goes on
  from where it stopped, without a pause in playback; so does a download manager. A short
  range request is never affected. The bundled nginx also closes a connection whose reader has
  paused for 60 seconds. The reset needs the image's uvicorn option
  `--http specivo.core.http_protocol:AbortingHttpToolsProtocol`; if you run uvicorn yourself
  without it, the connection is closed only after the reader has taken what was queued.
- **Limits beyond one file**, each turned off with `0`, and each refused before the recording
  is stored, leaving nothing on disk:
  - `MEETING_MEDIA_PROJECT_QUOTA_GB` (default 20) bounds the recordings of all meetings of a
    project together, including meetings the uploader cannot open. An upload that would pass it
    gets `413` with the code `media_quota_exceeded` (a single file over
    `MEETING_MEDIA_MAX_SIZE_MB` stays `media_too_large`). Replacing a meeting's recording counts
    the old file as freed. Lowering the quota deletes nothing; it only refuses new uploads.
  - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS` (default 2) bounds the recording uploads one user
    runs at the same time: one more gets `429` `media_uploads_busy` with a `Retry-After` header.
    An agent acting for a person counts against that person, so a person's own keys, browser and
    agents share the two uploads.
    The count lives in Valkey; if Valkey cannot be reached, uploads are allowed and a warning is
    logged.
  - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL` (default 20) bounds the recording uploads the
    whole instance runs at the same time. An upload takes a slot only after it is authenticated,
    allowed on the meeting and within its user's own cap, so requests without valid credentials
    never use one. One more gets the same `429` `media_uploads_busy` with `Retry-After: 30`, and
    Valkey being unreachable allows the upload, as above. The bundled nginx also caps uploads at 4
    open connections per client address and 200 on the whole instance; those 200 are a backstop
    counted before sign-in, so keep this setting below 200. A proxy of your own in front of
    Specivo may add a cap of its own, also above this one.
  - `MEETING_MEDIA_MIN_FREE_GB` (default 2) keeps that much free on the volume of the
    attachments directory. Specivo checks it before the upload, counting the size the client
    declares (or, when it declares none, the largest upload allowed: `MEETING_MEDIA_MAX_SIZE_MB`),
    again after each megabyte written, and once the file has arrived: an upload that would leave
    less gets `507` `insufficient_storage` and its partial file is removed. Keep it well above zero when the attachments share a volume with
    PostgreSQL, so a full disk never stops the database. Sizes here are binary: 1 GB is
    1024³ bytes.
- **Upload speed:** an upload must keep bringing at least 8 KiB/s over every 60 seconds (after its
  first minute), may pause for at most 60 seconds, and must end within the time its size takes
  at 256 KiB/s (the declared size, or `MEETING_MEDIA_MAX_SIZE_MB` without one), but is always
  given at least 10 minutes: about 33 minutes at the default 500 MB. A slower one gets `408`
  `request_timeout`, its partial file is removed and its upload slot freed. Partial files a
  crashed worker leaves behind are removed by an hourly job once untouched for about 2 hours
  45 minutes. The job compares a file's modification time with its own clock: when the API and
  the media worker run on different hosts and share the attachments volume, keep their clocks in
  sync (NTP).
- **Playback and download** have routes of their own:
  `/api/v1/projects/<key>/meetings/<n>/media/stream/` plays the recording with HTTP range
  requests, so people can jump to any point, and `.../media/download/` downloads it. Both are for
  everyone who may open the meeting and are recorded in the
  [audit log](audit-log.md#meeting-recordings). The general attachment routes
  (`/api/v1/attachments/<id>/...`) never serve a recording. The bundled nginx passes `Range`
  through without buffering or caching, and allows at most 20 open connections per client address
  on these two routes (`429` past that). Proxies pass the `Range` header on by default; do not
  strip it or cache these responses. nginx counts connections by the address that connects to it:
  behind a proxy of your own, or Docker's userland proxy when it publishes nginx's port, every
  client shares one address, so raise `limit_conn` in `nginx/default.conf` if many people play
  recordings at once.
- **Retention:** a project manager can set `meeting_media_retention_days` (project settings,
  `PATCH /api/v1/projects/<key>/`). Once a day the worker deletes the recordings of the project's
  meetings that were held (ended, else started) longer ago than that. Transcripts stay. `0` (the
  default) keeps recordings. A recording uploaded to a meeting already older than that is deleted
  at the next run.
- **Clients:** a browser session uploading a recording sends the `X-CSRF-Token` header, as
  Specivo's own pages do; without it the upload is refused with `403` at once, and its body is
  never searched for a `csrf_token` form field. API keys need neither.

### Recording metadata (ffprobe) {#recording-metadata}

After each upload, Specivo reads the recording's real duration, container and codecs with
`ffprobe` (part of FFmpeg), in the background. The meeting then shows how long the recording is,
whether current browsers can play it, and whether the transcript runs past its end. Until the probe
has run, the metadata is **pending**.

- **Bundled:** `celery-media` uses the image whose tag ends in `-media`. It includes
  Debian's `ffmpeg` package for `ffprobe`.
- **Isolated:** ffprobe parses files people uploaded, so it runs only in the `celery-media`
  container:
    - no `.env`, no database URL and no `SECRET_KEY`;
    - its only network is `media`, which reaches Valkey and nothing else (no database, no
      internet);
    - in Valkey it logs in as its own user, `specivo-media` (password `MEDIA_VALKEY_PASSWORD`),
      which may use only the `media` queue and `media:*` keys. It cannot read sessions, tokens
      or caches, cannot change where messages go, and cannot queue work for the other workers:
      it leaves each result under `media:result:<task>`, and the main worker reads at most
      64 KiB of it and checks it before storing anything. Results expire after an hour. The
      remaining risk: a compromised media worker could still fill Valkey's memory through its own
      keys until they expire; the Valkey memory warning (`redis_memory` in `/health/`,
      `VALKEY_MEMORY_WARN_MB`) shows that;
    - it sees only the recordings (`attachments/meeting-media`), read-only, and no other file
      of the data directory;
    - a read-only root file system, no Linux capabilities, uid 10001, and CPU, memory and process
      limits (`MEDIA_WORKER_CPUS`, `MEDIA_WORKER_MEMORY`);
    - the worker process is not dumpable, so ffprobe, though it runs as the same user, cannot
      read its environment (the Valkey password) or memory through `/proc`. Where that cannot be
      set, the worker does not start, and no tool runs;
    - one task at a time in the worker process itself (`--pool=solo`), which is PID 1 of the
      container: a taken-over ffprobe can neither kill nor stop it, and anything it leaves
      behind, even outside its process group, is killed after the run.

    Each ffprobe run also gets its own limits, set with `prlimit` before it starts:
    `FFPROBE_TIMEOUT_SECONDS` of wall time (then its process group is killed), CPU seconds,
    `MEDIA_TOOL_MEMORY_MB` of memory, 1 MiB of output, 64 open files and no core dumps. It reads
    only the demuxers of the allowed media types (no playlists or concat lists that would open
    other files), with a clean environment. Only fixed failure codes leave the worker, never
    ffprobe's own messages, and the metadata it returns holds no free text: stream types,
    containers, codec and profile names come from fixed lists, the version matches a short
    pattern, and the rest are bounded numbers. The main worker refuses any other result.

    **Sandbox:** ffprobe runs in a sandbox the kernel enforces, which a decoder bug cannot
    switch off:

    - the worker opens the recording and hands ffprobe the open file; ffprobe takes no file name;
    - **Landlock** lets ffprobe open by path only its system libraries (`/usr` and the like) and
      its own binary: not the other recordings, not `/proc`, not `/tmp`. It can open no file for
      writing and create, rename or remove none; the only output it writes is to the standard
      output and error the worker gave it;
    - **seccomp** refuses sockets, `ptrace`, reading or writing another process's memory,
      `io_uring`, opening any file for writing, changing a file's size, mode, owner, times or
      extended attributes, signals to any process but ffprobe itself, watching directories
      (`inotify`, `fanotify`), and kernel interfaces ffprobe never needs (anonymous memory files,
      keyrings, BPF, `userfaultfd`, performance counters, namespaces and mounts).

    This needs Linux 5.13 or later with Landlock enabled (most distributions since 2022; check
    `cat /sys/kernel/security/lsm` for `landlock`), a container runtime whose seccomp profile
    allows the Landlock calls (current Docker releases do; the worker's start line says so if
    not), and ffprobe 6.0 or later, which reads an open file (the `-media` image has FFmpeg 7.1,
    `prlimit` and libseccomp). The start line in `docker compose logs celery-media` also names the
    kernel's Landlock version: from version 3 (Linux 6.2) Landlock refuses truncation itself, from
    4 (6.7) TCP, from 6 (6.12) signals outside the sandbox; seccomp covers all three on older
    kernels. Where any part is missing, nothing runs: the worker logs "ffprobe cannot be
    sandboxed here (…)" at start, and the metadata shows as **unavailable** with
    `sandbox_unavailable`; like other failures that may pass, it is retried (see **Retries** below).
    `MEDIA_ALLOW_UNSANDBOXED=true` lets ffprobe run without the sandbox on a host that cannot
    apply it; it is meant for development machines (macOS), never for a server, and the
    `celery-media` worker on Linux ignores it.

    **Remaining risk:** ffprobe sees only the recording it probes, through the open file, but
    the `celery-media` worker process itself still has every recording mounted read-only. A
    decoder bug inside the sandbox cannot reach them. What the probed file's own metadata can
    carry out stays as before: the numbers (durations, bit rates, sizes, times), about a kilobit
    per probe, are visible to the readers of the meeting the file belongs to, who can already
    download that recording.
- **`MEDIA_VALKEY_PASSWORD`:** `make configure` generates it. The bundled Valkey creates the
  `specivo-media` user with it at every start; Compose stops with "MEDIA_VALKEY_PASSWORD is not
  set" until `.env` has one.
- **Your own Valkey:** with `REDIS_URL` pointing at a server outside the stack, create the user
  there with the rules in `docker-compose.yml` (the `user specivo-media` line), set
  `MEDIA_REDIS_URL=redis://specivo-media:<password>@<host>:6379/0`, and attach `celery-media` to a
  network that reaches the server, in `docker-compose.override.yml`.
- **Without Docker:** install FFmpeg from your distribution (`apt install ffmpeg`, `dnf install
  ffmpeg`, `brew install ffmpeg`) or set `FFPROBE_PATH`. The best setup is a separate worker for
  the media queue, as an unprivileged user that cannot reach your database or the internet, with
  only `REDIS_URL` (for a Valkey user like `specivo-media`), `SPECIVO_MEDIA_WORKER=1` and the
  variables above in its environment, read access to the recordings directory
  (`MEDIA_INPUT_DIR`, default `data/attachments/meeting-media`), and
  `celery -A specivo.tasks worker --queues=media --pool=solo --without-gossip --without-mingle --without-heartbeat`.
  For a small install you may instead run probes in your main worker: set `MEDIA_QUEUE=celery`
  and `MEDIA_ALLOW_UNISOLATED=true`, and run `celery-worker` from the `-media` image (with Docker,
  only that image contains ffprobe). No ACL user is needed then, but ffprobe runs next to your
  database credentials and secret key; without `MEDIA_ALLOW_UNISOLATED` that worker refuses and
  the metadata shows as **unavailable**.
- **Without ffprobe** (not installed, or `FFPROBE_PATH` pointing nowhere): recordings still upload
  and play as before; their metadata is **unavailable**, and nothing is deleted.
- **Checking it:** the admin dashboard has a **Media metadata** card with the ffprobe version the
  media worker reported (it reports at start and every hour; the report expires after three
  hours), or a note when it found none or none has reported. `docker compose logs celery-media`
  shows the same line ("Media tools: ffprobe ..."). Probes are queued only while a media worker
  has reported, so they do not pile up in a queue that nothing reads: until then recordings stay
  pending.
- **Retries:** an hourly job queues again the probes that were lost (a broker or worker that was
  down) and those that failed for a reason that may pass (a missing file, a timeout, no ffprobe),
  six hours later, up to five attempts; then the recording shows `failed` with `gave_up`.
  Recordings stored before the upgrade are probed by the same job.
- **Probe again:** once you have fixed the cause (installed ffprobe, fixed a mount, started the
  media worker), the recordings that gave up or found ffprobe unavailable are not probed again on
  their own. The **Media metadata** card on the admin dashboard then shows how many there are and a
  **Probe again** button; from the host, run `make reprobe-media` (inside the running `api`
  container: `docker compose exec api python -m specivo.cli.reprobe_media`; `--count` only counts).
  Both take every `failed: gave_up` and every `unavailable` recording, never another failure (nor
  one that once crashed ffprobe), reset its attempts and queue the probe: 100 now, then the hourly
  job queues up to 100 an hour with its own retries, so a large backlog takes a few hours. A
  recording already pending is left alone. For one meeting, an administrator sees the recording's
  metadata state in the meeting's details (**Metadata**) with **Probe again** when it is failed or
  unavailable for any reason, including `unreadable` and `ffprobe_crashed`. If ffprobe again finds
  the file unreadable, the upload is deleted, as on upload. A recording whose probe crashed ffprobe
  stays download only until a probe succeeds; when one does, it plays inline again and the audit
  log records `meeting_media_download_only_lifted`. The admin API has the same actions
  (`POST /api/v1/admin/meeting-media/reprobe/`, `POST /api/v1/admin/meeting-media/{meeting_id}/reprobe/`).
  Each request is audited as `meeting_media_reprobe_requested`.

### Unreadable uploads are deleted {#rejected-recordings}

When ffprobe reads an upload and says it is not a recording with sound, Specivo deletes the file at
once. The meeting shows `media_rejected` with the reason, and the transcript stays:

- `unreadable`: ffprobe reports invalid data: corrupt, cut off, or not a media file at all (a text
  file named `.mp3` that passed the type check, say);
- `no_media_streams`: a container with neither audio nor video;
- `no_audio_stream`: a video without sound. Meetings are kept for what was said, and transcripts
  need audio, so a silent video is not kept.

The deletion is audited as `meeting_media_rejected`, with the meeting, the file's id, the reason and
Specivo's own check of the file's first bytes (`main_side`: `agree` when they do not look like an
accepted media type either, `disagree` when they do). The check is recorded; it does not overrule
the verdict. File names are never logged. Upload the file again (converted, if need be) to replace
it.

Nothing else deletes an upload: without ffprobe or a media worker, after a timeout, when ffprobe was
killed by a limit or crashed, could not open the file (permissions), or failed in any other way
without saying the data is invalid, the file stays and plays. Failures that may pass are retried; a
crash is not retried, so a file built to crash the parser is not parsed again and again. A file that
crashed ffprobe stays but is never played, for anyone, administrators included: it can only be
downloaded (as `application/octet-stream`), and the meeting says why. The same bytes uploaded again
(compared by SHA-256), to any meeting of any project, are download only from the upload on, before
their own probe runs. The uploader sees the usual notice and no detail of the other file (its
project, meeting or uploader), though a recording that is download only before its probe has run
does show that the same bytes crashed ffprobe somewhere on the instance. The audit log records
`meeting_media_download_only_inherited`. The check needs the original to be there: once it is
deleted or replaced, the same bytes are again played while their own probe is pending. Like any download-only recording, the
copy plays inline again only after a probe of it succeeds.

**The risk accepted:** the verdict comes from the media worker, which parses untrusted files. A media
worker taken over through a decoder bug could get the recordings it is given (new uploads and the
retries of failed probes) deleted by calling them unreadable. **Unusual numbers** make that
visible: more than 10 rejections across the instance in an hour log a warning, and the admin
dashboard's **Media metadata** card says "Unusual number of rejected recordings". Keep backups of
the data directory.

### Playing uploads as they are {#playing-uploads}

Specivo plays a recording as it was uploaded. Its download is served with the content type sniffed
at upload (only allowed media types play; anything else is a download), `nosniff`, a sandbox
Content-Security-Policy and `Cross-Origin-Resource-Policy: same-origin`. What that means:

- A crafted file can target bugs in the browser's media decoder on the computer of anyone who
  plays it.
- Recordings can carry personal metadata, such as a location, a device or an owner's name, and
  every reader can download it.
- Specivo's file headers stop a file from running as a web page on this site, but they do not
  protect the decoder.

Only let people you trust upload recordings to projects whose readers you cannot vouch for, or
convert recordings before you upload them. Admin, Settings, **Meeting recordings** says the same.

## Conversations administration {#conversations-administration}

Administrators run everything around conversations under **Admin → Conversations**. Nobody else can open
these pages.

| Tab | What you do there |
|---|---|
| **Sources** | Connect a bot, get its API key, pause a source, see how many chats it brings and when it last sent something. See [Set up a source](../integrations/chat-sources.md#set-up-a-source) |
| **Recording notice** | Say who records and whom to ask, write the text the bots post, see how many chats still show an older one. See [Recording chats](recording-chats.md#the-notice) |
| **Retention and storage** | See the settings, what the next run deletes, the legal holds and the size of each month. See [below](#conversation-retention) |
| **Erasure requests** | Delete what is stored about one person. See [below](#erasure-requests) |

**Retention and storage** changes nothing: the settings are in the environment. It warns when next month's
storage is missing, when a month cannot be deleted, and when the daily check has not run for two days.
For the first and the last, look at the Celery worker and `celery-beat`. A month that
cannot be deleted stays because rows of another month refer to it; the next run tries again.

Clients have pages of their own, for people who are not administrators too: see
[Clients](../integrations/chat-sources.md#clients).

## How long conversations are kept {#conversation-retention}

Chats are kept for 24 months, e-mail conversations for 36, and meeting transcripts for good. Three
settings change that, each in whole months before the current one, counted in UTC:
`CONVERSATION_RETENTION_CHAT_MONTHS`, `CONVERSATION_RETENTION_EMAIL_MONTHS` and
`CONVERSATION_RETENTION_MEETING_MONTHS`. With `24`, a run on 28 December 2026 deletes everything
before 1 December 2024. `0` keeps everything. Restart the API and the workers after a change.

![The retention page with the settings, the next run and the legal holds](../../assets/img/admin-chat-retention.webp)

`celery-beat` starts the run every day at 03:20 UTC. For good, with no trash, it deletes:

- the messages or the transcript, with their history, hidden text, attachments' text, reactions,
  search index and embeddings;
- [requests of clients](../integrations/client-requests.md) that ended before then;
- links from those messages to issues and wiki pages.

Issues, wiki pages and meetings stay. So do the chat itself with its title, its members and the names
of its senders, words that somebody copied from a conversation into an issue, and a meeting's summary,
decisions and action items. Suggestions made from an expired
transcript that nobody accepted are deleted. Recordings have their own setting, see
[Meeting recordings](#meeting-recordings).

The age of a message is the time it was sent. The age of a transcript is the meeting's time when the
transcript was imported; moving the meeting to another date later does not change it.

An expired message does not come back: when a bot sends it again, also as chat history, it is
answered `dropped` with `too_old_for_retention`. The transcript of a meeting older than transcripts
are kept is refused with the same code. **Raise the chat setting before you import a chat history
that is older than it.** Raising it later brings nothing back, and conversations that already lost
messages still refuse older ones.

### Fewer days for a project or a chat

A project or a single chat can keep its messages for fewer days, never for longer than the instance.
For a project the limit is the shorter of the chat and the e-mail setting:

- **Project:** `PATCH /api/v1/projects/{key}/` with `{"conversation_retention_days": 90}`, by
  somebody who may manage the project. A shorter time than before also needs **Delete
  conversations**, because it deletes messages. It counts for all chats and e-mail conversations of
  the project, also those only their members can open, and not for its meetings.
- **Chat:** `PATCH /api/v1/projects/{key}/conversations/chat/{number}/` with
  `conversation_retention_days` and the chat's `lock_version`, by somebody who may manage
  conversations. A shorter time also needs **Delete conversations**.

`null` removes the limit. If several apply, the shortest wins. The next run deletes what is older.

### Keep a conversation: legal hold {#legal-hold}

A legal hold keeps a conversation whatever the settings say:

```
PUT    /api/v1/projects/{key}/conversations/chat/{number}/legal-hold/
DELETE /api/v1/projects/{key}/conversations/chat/{number}/legal-hold/
```

For a meeting's transcript the path is `/api/v1/projects/{key}/meetings/{number}/legal-hold/`. It
needs the permission **Manage project settings**, and the conversation has to be one you can open. While the
hold is on:

- the chat or the meeting cannot be deleted, a transcript cannot be replaced, and nobody can delete a
  chat message here (409). Only people with **Manage project settings** are told that a hold is the reason
  (`conversation_on_hold`); others are asked to turn to them;
- a message deleted in the chat app is only hidden, also when the source is set to `purge`:
  administrators can still read it. Edits keep the old text in the history;
- the recording of a meeting stays, whatever its [own retention](#meeting-recordings) says, and nobody
  can delete or replace it (409). You can still add a recording to a meeting that has none; one that
  turns out to be unreadable is then kept too, and can only be downloaded;
- the whole project cannot be deleted. The answer (409) names the conversations on hold in
  `details.held` (the first 20) and counts them in `details.total`. A hold is cleared through its chat
  or meeting, so if the project's module for them is off, turn it on first.

A hold also refuses to [erase a person](#erasure-requests) who wrote or spoke in the conversation.

A hold does not stop an administrator from purging hidden text, and it does not stop edits of a
transcript. Other conversations of the same month expire as usual. After you clear the hold, the next
runs delete the text and the recordings that are past their time.

### See what the next run deletes

**Admin → Conversations → Retention and storage** shows the settings, the time of the next run, the months
and conversations that lose messages, and how many. `GET /api/v1/admin/conversations/retention/` answers
the same for administrators. Neither changes anything. Check it after you lower a setting and restart
the API and the workers: what the run deletes can only be restored from a [backup](backup-restore.md).

A month shown as `blocked` stays, because rows of another month refer to it. Each run that deletes
something, or fails to, is in the [audit log](audit-log.md#conversations) as
`conversation_retention_applied`. A month that is busy is tried again for about 50 minutes, then the
next day. A backup with `pg_dump` keeps every table busy while it runs, so do not let it run from
03:20 UTC every day.

## Erasure requests

When somebody asks you to delete what Specivo stores about them, an administrator can erase their
messages and what they said in meetings, in all projects at once. **An erasure cannot be undone.**
Do it under **Admin → Conversations → Erasure requests**, signed in with a browser. An API key cannot erase
anybody: every key is refused with `403 api_key_not_allowed`, an administrator's own too.

1. Choose **New request** and pick everything that is this one person: their accounts in every chat
   source, and their entries as a person without an account in every project. You can search by name, user
   name or the account's id. Tick the box if nothing from these accounts may be stored again.
2. Look at the preview. It names the person and the conversations, never a message, and says what stays and
   why. Nothing is erased yet.
3. Type the phrase it shows, such as `ERASE 12`, and confirm. A preview is valid for 24 hours.
4. Follow the progress on the same page. The work goes on in the background when you leave it. At the end it
   shows the report, which holds numbers and references, and no name or text.

![The preview of an erasure: the person, the conversations and the phrase to type](../../assets/img/admin-chat-erasure.webp)

The rest of this section describes each step as the API gives it. The page shows the same facts in words.

A person with a Specivo account is not erased this way: a chat account that is linked to a user is
refused with `409 account_linked_to_user`. [Remove the link](../integrations/chat-sources.md#link-your-own-chat-account)
first if the messages should go.

### 1. Ask for a preview

The request is `POST /api/v1/admin/conversations/erasure-requests/` with everything that is this one person: their
accounts at the chat sources, the external participants, or both.

```json
{
  "accounts": [{"source_id": 3, "external_user_id": "501"}],
  "external_participant_ids": [41],
  "block": true
}
```

Nothing changes yet. The answer shows the names of what you picked, the conversations with the number of
messages in each, and a `confirm_phrase`. Look at these before you go on:

- `connected_accounts` and `connected_participants` belong to what you picked, because somebody mapped them to
  each other, but **they are not erased**. If they are the same person, ask for a new preview that names them too.
- `kept_speakers` counts speakers that stay, because they are mapped to a user or to somebody you did not pick.
- `unmapped_speakers` counts the speakers of a meeting that nobody mapped, such as "Speaker 2". What they said is
  **not** erased. If one of them is this person, [map the speaker](../projects/meetings.md) first. Meetings that only list the
  person as an attendee are shown too, for this reason.
- `merged_in` counts passages of somebody else that were merged into a passage of this person. Those words are erased
  with it.
- `given_away` counts passages that were this person's until somebody gave them to another speaker. They are **not** erased,
  because that is how a wrong speaker is corrected. If the words are the person's after all, set the speaker back first.
- `replaced_history` counts text-bearing history entries from a replaced transcript that still need
  clearing. Replacing a transcript normally clears those words during import. A legal hold keeps the
  transcript and its history.
- `legal_hold` on a conversation means that the erasure will be refused.

With `block`, Specivo also stores nothing that the accounts send later: such messages are answered
`dropped` with the reason `erased_person`. Without it, the person is recorded like anybody new when they
write again. Somebody who asked [not to be recorded](../integrations/chat-sources.md#people-who-do-not-want-to-be-recorded)
stays blocked either way. Use `block` for a person who writes to the bot directly: when their chat is connected again, a
bot that reads old messages brings in what was erased, because it is a new chat for Specivo.

The block of an erased account depends on this install's `SECRET_KEY` and on the chat source: the account's id is
erased, and only a keyed hash of it stays. After a change of the key, or when the same platform is connected as a new
source, Specivo cannot recognise the account and records it again. Ask for the erasure or set "do not record" again then.

Use `block` also when somebody may later [import an old export](../integrations/chat-sources.md#import-older-history) of
the chat. A deleted message does not come back from a file, but messages Specivo never had would be stored,
also those from a time when the person was not recorded.

### 2. Confirm

`POST /api/v1/admin/conversations/erasure-requests/{id}/confirm/` with
`{"phrase": "ERASE 12", "fingerprint": "..."}`, both from the preview. A preview is valid for 24 hours.

The fingerprint stands for everything the preview found: the conversations, the passages, and the warnings. If any of
it is different now, for example because a speaker was mapped to the person, the answer is `409 preview_changed` and
nothing is erased. `details.preview` is a new preview: read it, then confirm with its fingerprint. The page shows
the new preview by itself. What the person writes meanwhile in a chat of the preview needs no new one: it is
erased too. The same goes for a conversation in which the person first turns up after the confirmation, while the
erasure is running.

While any of the conversations is on [legal hold](#legal-hold), the answer is `409 conversation_on_hold` and
nothing is erased. `details.held` names the conversations in projects you may manage, and `details.total`
counts all of them. Clear the hold, then confirm again.

A Celery worker does the rest in the background. If it is stopped, it goes on within ten minutes. From the
confirmation on, nothing new from the accounts is stored.
[Imports of older history](../integrations/chat-sources.md#import-older-history) in chats of the same sources end, and
their files are deleted. Until the erasure ends, no legal hold can be set on
the conversations it is about, and nobody can map a speaker there, edit the transcript, or redact text. If the person asks not to be recorded meanwhile, they stay blocked afterwards.

### 3. Read the report

`GET /api/v1/admin/conversations/erasure-requests/{id}/` shows the `status` (`running`, `done` or `failed`),
the counts, and for each conversation what a person should still look at. It holds no names and no text.

- `copies` lists issues, decisions and meetings that may repeat the person's words. `replaced` means that the item quoted
  the person, the quote now reads `[erased]`, and nothing like the quoted messages was found in the rest. It is not
  compared with other messages of the person that somebody pasted there by hand. `check` means that
  somebody has to read it: copies may have been replaced there too, but a part can be left, or the message was deleted long
  ago and nobody knows its words any more. A paraphrase or a translation is never found. In an item that quotes the
  person, a line of 20 characters or more that somebody else quoted is replaced too when the person said just the same.
- `title_check` in the counts of a chat means that its title still has the person's name in it. Rename the chat by hand. A
  chat named exactly like the person is renamed for you, and the bot cannot bring the name back.
- `given_away` lists the passages that were given to another speaker, as in the preview. Read them, and what was copied from
  them, and edit them by hand if you have to.
- `merged_into` lists transcript passages of other people that can hold the person's words since a merge. They are not
  changed, so edit them by hand.
- `has_recording` marks a meeting whose recording may hold the person's voice. Specivo cannot cut one voice out, so
  the recording stays. From the confirmation on, only administrators and people who may manage the project can play or
  download it, signed in with a browser, as for a meeting with
  [redacted text](../projects/meeting-review.md#redacted-text), and it is not sent to the speech service any more. Delete it by
  hand if you have to. A **link** to a recording kept elsewhere stays visible to everybody who may open the meeting: remove
  the link, and the recording there.
- In `counts`, `kept_speakers`, `connected_accounts` and `connected_participants` say how much of what the preview showed
  was left alone; `unmapped_speakers` and `merged_in` are as in the preview.

No transcript can be imported any more into a meeting named in a report, by anyone, because the file would bring the words
back. A meeting that has not taken place yet, and never had a transcript or a recording, is the exception. A speech transcript that was waiting to be imported there is deleted.

`failed` keeps the accounts blocked. Find the reason in `error` and in the log of the workers, then
confirm the same request again. The page shows who and what is left to erase. Over the API, the
first try answers `409 preview_changed` with that as a new preview. An administrator can also lift the block with the
[preferences call](../integrations/chat-sources.md#people-who-do-not-want-to-be-recorded).

### What is erased and what is not

| | |
|---|---|
| Messages and transcript passages | The text becomes `[erased]`, also for administrators. Earlier versions, hidden text, attachments' names and texts, reactions, the search index and embeddings go. Number, time, replies and links stay |
| The person | The name in chats and transcripts becomes "Erased person". The account, its name and its id at the platform are deleted. An external participant is deleted, or keeps a row without name, e-mail, organisation and client while a meeting lists them |
| Issues, decisions, a meeting's agenda, notes and summary | Copies of the person's words are replaced, also in comments and in the history, in the search index and in stored webhook deliveries. The history does not show that they were replaced |
| A direct chat with the bot | Loses its title and its id at the platform, and is archived |

**Not erased:**

- what other people wrote about the person, and words of theirs that somebody paraphrased. That includes the title and
  the location of a meeting, custom fields of issues and the glossary's descriptions;
- copies in wiki pages, in files, in e-mails that were sent, and at the receivers of webhooks;
- short texts such as "Yes, thank you" outside a quote made by Specivo, because the same words can be anybody's;
- the ids of the messages at the platform. On some platforms they contain a phone number;
- [backups](backup-restore.md) made before the erasure. They hold the text until they expire. After you
  restore one, repeat the erasure;
- the platform's own copy of the chat.

Text that somebody had [redacted](../projects/meeting-review.md#redacted-text) in a passage that was once split from or merged
with one of the person's passages cannot be restored any more. In decisions, people without an account are known by name
only: everybody of the same name in that project becomes "Erased person" there.

A block is stored as a hash made with `SECRET_KEY`, not as the account's id. If you change `SECRET_KEY`, or connect the
same platform again as a new source, the accounts are recorded again. Without a block, a bot that sends the older history
of a chat can also bring in messages Specivo never had.

Each preview, each confirmation and each end of an erasure is in the [audit log](audit-log.md#conversations).

## Live updates (WebSockets)

Signed-in pages keep one WebSocket open to Specivo, so the notification bell, boards and issue
pages update while you look at them. The socket lives at `/ws/`, after the `STEALTH_PREFIX` if you
set one (`https://specivo.example.com/x7k2-tracker/ws/`). Before it connects, the page asks for a
short-lived ticket with an ordinary request to `/api/v1/realtime/ticket/`, so nothing beyond the
normal sign-in is involved. Anonymous visitors open no socket.

The bundled nginx is already set up for it. No extra container or service is needed.

PostgreSQL limits each live subscription permission statement to four seconds, or to the configured
read timeout when it is shorter. If a refresh fails, that subscription skips updates for five
seconds, then tries again on the next event or heartbeat. Once the permission check succeeds, the browser
refetches current state.

### Your own reverse proxy

If Caddy, Traefik, a load balancer, a CDN or your own nginx stands in front of Specivo (in front of
the bundled nginx, or instead of it), make sure that for `/ws/` it:

- **lets the connection upgrade to a WebSocket.** nginx needs `proxy_http_version 1.1;` and passes
  the `Upgrade` and `Connection` headers on (see the example below). Caddy's `reverse_proxy` and
  Traefik pass upgrades on without extra settings. On a load balancer or CDN, check that WebSockets
  are switched on.
- **keeps an idle connection open for well over 25 seconds.** Specivo sends a message on every
  socket every 25 seconds, and the browser drops a connection that has been silent for 60. An idle
  or read timeout of 60 seconds or more works; the bundled nginx uses 120 seconds. Most proxies
  default to 60 seconds or more.
- **passes the `Host` header on as the browser sent it, or `APP_URL` is right.** Specivo accepts a
  socket only when the page that opens it comes from this instance: the browser's `Origin` must be
  the address in [`APP_URL`](#public-address-app_url) or name the same host and port as the `Host`
  header Specivo receives. A proxy that rewrites `Host` (for example to `localhost:9933`) and an
  `APP_URL` left at its default make every socket fail with `403`. Setting `APP_URL` to the address
  people use is the simplest fix.
- **names the client.** The limit of unauthenticated sockets per address uses the client's address,
  so set [`TRUSTED_PROXIES` and `TRUSTED_PROXY_HOPS`](#client-addresses-behind-a-proxy) as for the
  other rate limits. Otherwise everyone behind the proxy shares one limit.
- **does not buffer.** nginx: `proxy_buffering off;`.

For nginx, a block like this in front of the bundled stack (add the prefix to the path if you use
one):

```nginx
location /ws/ {
    proxy_pass http://127.0.0.1:9933;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_buffering off;
    proxy_read_timeout 120s;
}
```

To check a proxy from the command line, ask for an upgrade with your own address as the origin.
`101 Switching Protocols` means the socket gets through. `403` means Specivo refused it: the origin
check (see `APP_URL` above) or a path outside the `STEALTH_PREFIX`. A `400`, `404`, `502` or a plain
page means the proxy did not pass the upgrade on:

```bash
curl -si --http1.1 -o /dev/null -w '%{http_code}\n' --max-time 3 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
  -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Origin: https://specivo.example.com' \
  https://specivo.example.com/ws/
```

In the browser, the developer tools show the socket under **Network → WS**.

### When WebSockets are blocked

Specivo stays fully usable without them. After five failed attempts a page stops trying for a
while: the notification bell then checks for new notifications every minute, and boards and issue
pages work as they did before live updates (reload to see changes by others). Pages with live
content show "Live updates paused. Reconnecting…" while the socket is down. The page tries the
socket again every minute and switches back as soon as it connects.

To switch live updates off altogether, for example while you sort out a proxy:

```bash
# .env
REALTIME_ENABLED=false
```

Pages then ask for no ticket and open no socket, and the bell checks every minute.

### Several API processes

Live events go through Valkey to every API process, so running uvicorn with `--workers`, or several
`api` containers behind a load balancer, needs no extra configuration and no sticky sessions: the
ticket is kept in Valkey, so the ticket request and the socket may reach different processes.

If you start uvicorn yourself instead of using the image, pass `--ws-max-size 65536` as the image
does, so a frame over 64 KB is refused before it is read into memory.

### Limits

All are optional; the defaults suit most installs.

| Variable | Purpose / default |
|---|---|
| `REALTIME_ENABLED` | Live updates over WebSockets. Default `true`. With `false` the ticket endpoint answers `404`, no socket is accepted, and pages poll. |
| `REALTIME_MAX_CONNECTIONS` | Sockets one API process accepts. Default `1000`. Further ones are closed and the browsers retry later. |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | Sockets per person (one per open tab). Default `10`; opening another closes that person's oldest, and that tab falls back to polling. |
| `REALTIME_MAX_UNAUTHENTICATED_PER_IP` | Sockets one client address may hold before they have signed in with a ticket. Default `20`. |
| `REALTIME_MAX_SUBSCRIPTIONS` | Projects and issues one socket may follow at once. Default `50`. |
| `REALTIME_MAX_MESSAGE_BYTES` | Largest message a browser may send. Default `4096`. |
| `REALTIME_INBOUND_MESSAGES` / `REALTIME_INBOUND_WINDOW_SECONDS` | Messages a browser may send per window. Default `20` per `10` seconds. |
| `REALTIME_SEND_QUEUE_SIZE` | Messages waiting for one slow browser before its socket is closed (it reconnects and catches up). Default `100`. |
| `REALTIME_TICKET_RATE_LIMIT_PER_MINUTE` | Tickets per person and minute. Default `30`. |
| `REALTIME_HEARTBEAT_SECONDS` | Seconds between the messages that keep a socket alive. Default `25`. Keep it well under your proxy's idle timeout and under 60. |
| `REALTIME_GRANT_TTL_SECONDS` | How often, at most, a socket re-checks that its person may still see what it follows. Default `300`. Changes to members and roles apply at once anyway. |
| `REALTIME_GRANT_REFRESH_CONCURRENCY` | Such re-checks one process runs at the same time. Default `8`. |

## Repository integrations and webhooks

[Repository integrations](../integrations/repositories.md) receive webhooks from GitHub, GitLab,
Gitea and Forgejo at `APP_URL` followed by `/hooks/...` (after the `STEALTH_PREFIX`, if set), so
`APP_URL` must be the address the forge can reach. Both they and
[outgoing webhooks](../integrations/webhooks.md) do their work in the background containers
(`celery-worker`, with `celery-beat` to pick up anything that was missed): while those are down, incoming deliveries wait
as *Accepted* and outgoing ones as *Pending*, and both are picked up once they run again.

| Variable | Purpose / default |
|---|---|
| `GIT_HOOK_MAX_BODY_BYTES` | Largest webhook body a repository integration accepts; larger ones are answered 413. Default `5242880` (5 MB), at least `1024`. |
| `GIT_HOOK_RATE_LIMIT_PER_MINUTE` | Webhook requests per minute one repository integration may receive before Specivo answers 429. Changes to GitHub issues (edited, closed and so on), comments on them, deleted comments and replayed issues are each counted apart, up to the same number. Default `120`. |
| `GIT_HOOK_UNKNOWN_RATE_LIMIT_PER_MINUTE` | Requests per minute one client address may send to hook URLs that match no integration, or with a bad signature. Default `30`. |
| `ISSUE_MIRROR_ISSUES_PER_HOUR` | New issues one repository may [mirror from GitHub](../integrations/github-issue-mirror.md) per hour; further ones wait for the next hour. Default `60`, at least `1`. Kept in Valkey, so it applies only with `RATE_LIMIT_ENABLED` on. |
| `ISSUE_MIRROR_COMMENTS_PER_HOUR` | The same for new [comments on mirrored issues](../integrations/github-issue-mirror.md#comments). Default `300`, at least `1`. |
| `HERMES_EVENT_MAX_BODY_BYTES` | Largest event body a [Hermes receiver](../ai-agents/hermes-events.md) accepts; larger ones are answered 413. Default `1048576` (1 MB), at least `1024`. |
| `HERMES_EVENT_RATE_LIMIT_PER_MINUTE` | Hermes events per minute one client address may send before Specivo answers 429. Default `600`. |
| `SPEECH_WEBHOOK_MAX_BODY_BYTES` | Largest event body the [speech service](../integrations/speech-service.md) receiver accepts; larger ones are answered 413. Default `262144` (256 KB), at least `1024`. |
| `SPEECH_WEBHOOK_RATE_LIMIT_PER_MINUTE` | Speech service events per minute one client address may send before Specivo answers 429. Default `600`. |
| `SPEECH_REQUEST_TIMEOUT_SECONDS` | Seconds Specivo waits for an answer of the speech service. Default `30`. |
| `SPEECH_TRANSFER_TIMEOUT_SECONDS` | Seconds an upload to or a download from the speech service may wait for data. Default `600`. |
| `SPEECH_ALLOW_LOOPBACK` | Allow a speech service on a loopback address (`127.0.0.1`, `::1`). Default `false`: inside the containers loopback is Specivo itself. For an instance run outside the containers during development. |
| `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` | Batches per minute one account may send to the [AI usage ingest API](../ai-agents/reporting-ai-usage.md) before Specivo answers 429. Default `60`. |
| `CONVERSATION_INGEST_RATE_LIMIT_PER_MINUTE` | Calls per minute one [chat source](../integrations/chat-sources.md) may make before Specivo answers 429. Default `600`. |
| `WEBHOOK_TIMEOUT` | Seconds an outgoing webhook may take for each step of a request (connecting, sending, reading the answer). Default `30`; a whole attempt is always cut off after 60 seconds. |

The delivery log of outgoing webhooks keeps succeeded and failed deliveries for 30 days. The hourly
clean-up deletes older ones 1,000 at a time until none is left or it has run for a minute, which
keeps up with hundreds of thousands of deliveries an hour; a larger backlog is worked off over the
next runs. Pending deliveries are never deleted.

## Single sign-on: getting back in

Identity providers are configured in **Administration → Single sign-on**, and the login page
settings in **Administration → Settings → Authentication**. Those settings can hide the password
form, send the login page straight to one provider, and limit password sign-in to administrators.
None of them can lock an administrator out:

- With the password form hidden, the login page still shows a small **Sign in with a local
  account** link. It opens `/login/?local=1`, which always shows the form and never redirects.
- If the identity provider is down, the error on the login page links to the same form.
- If the SSO settings themselves are wrong (a broken provider, every admin refused), turn on the
  environment switch below. It overrides all three settings until you turn it off again:

  ```bash
  # .env
  SSO_FORCE_LOCAL_LOGIN=true
  ```

  ```bash
  docker compose up -d   # recreates the containers with the new value
  ```

  Specivo logs a warning at startup while it is on. Fix the settings, then remove the line and
  recreate the containers again.
- If no administrator knows a password, set one from the host with
  `make reset-password login=... password=...`, or create a new administrator with
  `make create-admin login=... email=... password=...`.

| Variable | Purpose / default |
|---|---|
| `SSO_FORCE_LOCAL_LOGIN` | Break-glass switch: always show the password form, never redirect the login page to a provider, and let every user sign in with a password. Default `false`. |
| `SSO_IDP_RECHECK_MINUTES` | How often, at most, renewing an SSO session asks the identity provider whether the person may still sign in (per session). Default: the access-token lifetime, `ACCESS_TOKEN_EXPIRE_MINUTES` (15). `0` asks at every renewal. See [The session check](single-sign-on/index.md#the-session-check). |

The other SSO variables are listed in [Single sign-on](single-sign-on/index.md#settings-in-the-environment).

## Imported passwords

These settings matter only if you import accounts from another system and let
them keep their passwords. A bundle can carry the old password hashes (see
[Importing from another tracker](importing.md)). See also
[Writing a password hasher plugin](password-hasher-plugins.md).

| Variable | Purpose / default |
|---|---|
| `LEGACY_PASSWORD_ALGORITHMS` | Imported password formats allowed to sign in, e.g. `["redmine_sha1"]`. Default `[]`: none. |
| `LEGACY_PASSWORD_HASHES_EXPIRE_AT` | After this moment no imported password works and those people use password recovery, e.g. `2027-03-31T00:00:00Z`. Default unset. |
| `PASSWORD_HASHERS` | Extra hasher classes by dotted path, e.g. `["acme_hashers.AcmeTrackerMd5"]`. |
| `INSTALLED_PLUGINS` | Plugins by dotted path; a plugin can provide password hashers. |

## Exchange rate feed

| Variable | Meaning |
|---|---|
| `EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS` | Let the optional daily exchange rate fetch reach loopback and private addresses, for a self-hosted Frankfurter on your internal network. Default `false`: only public addresses. Link-local and cloud metadata addresses are refused either way. See [Exchange rates](exchange-rates.md#fetch-the-ecb-rates-automatically-optional). |
| `EXCHANGE_RATE_FEED_ALLOW_UNRESOLVED_VIA_PROXY` | Behind a proxy, let the fetch use a feed host that does not resolve on this server (names resolve only through the proxy). Its address then cannot be checked here, so **your proxy must enforce egress rules** to private and link-local ranges. Default `false`: such a host is refused. |

The fetch itself is switched on by an administrator on **Admin → Exchange rates**; it honours
`HTTPS_PROXY` and `NO_PROXY`.

## Semantic search model

Hybrid and semantic search match by meaning, which needs an embedding model. Specivo runs one on
your own CPU, `multilingual-e5-small` (about 487 MB, 384-dimensional vectors, about 100 languages).
It is not part of the Docker image and is not downloaded automatically. You fetch it once, with the
stack running:

```bash
docker compose exec api python -m specivo.cli.download_model   # or: make download-model
```

It saves into `SPECIVO_DATA_DIR/models` and checks each file against its published checksum. See
[Semantic search and embeddings](semantic-search.md#turn-it-on).

There is no setting that turns it on: when the model files are in `SPECIVO_DATA_DIR/models`, it is
on. Without them, keyword search and everything else work normally and hybrid search behaves like
keyword search. Only this bundled local model is supported: there are no hosted embedding providers,
no bring-your-own-key (BYOK) option and no way to switch to another model (see
[Changing the model](semantic-search.md#changing-the-model)).

Embeddings are stored as half-precision vectors, in a partition of their own per model with its own
vector index; a model of up to 4,000 numbers is indexed, and dropping a model drops its vectors in
the background without locking search. A replaced (retired) model is dropped automatically after a
grace period; see [Changing the model](semantic-search.md#changing-the-model). See
[Vector index](semantic-search.md#vector-index).

| Variable | Purpose / default |
|---|---|
| `EMBEDDING_ONNX_THREADS` | CPU threads the model may use. Default `2`; `0` uses every core. |
| `EMBEDDING_WORKER_CONCURRENCY` | Processes in the `celery-embeddings` container. Default `1`; each one loads its own copy of the model. |
| `EMBEDDING_RETIRED_DROP_AFTER_DAYS` | Days a replaced (retired) embedding model and its vectors are kept, so you can switch back, before a nightly task drops them. Default `7`; `0` keeps them until you drop them yourself. |
| `EMBEDDING_QUEUE` | Celery queue for embedding jobs. Default `embeddings`, read by `celery-embeddings`; `celery` runs them in `celery-worker` instead. |
| `SEARCH_QUERY_EMBEDDER` | Where a search query is embedded: `worker` (default), by the worker that reads `EMBEDDING_QUEUE`, so the `api` never loads the model; `local`, in each `api` process, for a setup with no Celery worker. See [Where search queries are embedded](#query-embedding). |
| `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` | Seconds a search waits for the worker's query embedding before it falls back to keyword matching. Default `3` (at most `10`). |
| `SEARCH_INDEX_COMMENTS` | Index comments for search. Default `true`. |
| `SEARCH_MIN_COMMENT_LENGTH` | Comments shorter than this many characters are not indexed. Default `20`. |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | Skip comments made through an API key or by a service account. Default `true`. |
| `SEARCH_HNSW_EF_SEARCH` | Size of pgvector's candidate list for each vector index scan (`hnsw.ef_search`, 10 to 1000). Higher finds the true nearest matches more reliably and is a little slower. Default `100`. |
| `SEARCH_SEMANTIC_OVERFETCH` | Nearest chunks read from the vector index per wanted result, before results the reader may not see are removed (1 to 50). Default `4`. See [Vector index](semantic-search.md#vector-index). |
| `VECTOR_INDEX_BUILD_MEMORY` | Memory of a model's vector index build (`maintenance_work_mem`), from `64MB` to `2047GB`, written like `512MB` or `1GB`. Default `256MB`. With parallel workers it must fit in the database container's `/dev/shm` (`DB_SHM_SIZE`), or the build fails. See [Building the index](semantic-search.md#building-the-index). |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | Extra processes a vector index build may use (`max_parallel_maintenance_workers`, 0 to 64). Default `0`. Workers need `/dev/shm` larger than the build memory in the database container: raise `DB_SHM_SIZE` first. |
| `DB_SHM_SIZE` | Shared memory (`shm_size`) of the bundled `db` container, used by parallel index builds and parallel queries. Default `1g`. |
| `CONVERSATION_EMBEDDINGS` | Which parts of meetings and chats get an embedding: `recent` (the last 12 months, the default), `all` or `off`. Keyword search covers all of them in any case. See [What gets indexed](semantic-search.md#what-gets-indexed). |
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | Minimum cosine similarity (-1 to 1) a chunk needs to count as a semantic match; in hybrid search it applies to matches found by meaning alone. Unset by default, which uses the model's own minimum (`0.82` for `multilingual-e5-small`); `-1` turns it off. See [Minimum similarity](semantic-search.md#minimum-similarity). |

### Where search queries are embedded {#query-embedding}

A hybrid or semantic search turns its query into a vector with the same model. The `api` does not
load the model for that and needs no model files: the `celery-embeddings` worker, which holds the
model for indexing anyway, embeds the query too and sends the vector back through Valkey. Nothing
new listens on the network, and the `api` container stays at its size without a model (about
300 MB). A query seen in the last `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` is answered from the cache
and never reaches the worker. Only the first 1,000 characters of a query are embedded.

The worker looks the model up in its own database and embeds a query with the model and prefix of
the vectors it is compared with (for `multilingual-e5-small`, `query: `); the `api` uses the vector
only when it comes from that model. When the worker does not answer within
`SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` (it is stopped, busy, still loading the model after a
start, or the model's files are missing there), that search falls back to keyword matching, and the
`api` log says so once: `No embeddings worker answers search query embeddings ...`,
`The embeddings worker did not answer a search query embedding within ...` or
`The embeddings worker gave no vector for a search query (...)`. While a search waits for the
worker, it gives its database connection back to the pool when it can: a read request (a page or
API `GET`, a read-only MCP tool) whose transaction has nothing to write. An anonymous visitor's
search runs inside a savepoint and keeps its connection, so it waits at most one second (or the
timeout, if that is shorter); so does any other request that cannot give its connection back.

**Search text passes through Valkey.** Each request and reply is encrypted and authenticated with a
key derived from `SECRET_KEY`, so the query text is not stored in the clear in Valkey or in its
append-only file, and a client of Valkey without `SECRET_KEY` can neither read queries nor answer
them. The `api` and `celery-embeddings` must therefore have the same `SECRET_KEY` (the bundled
compose file gives both the one in `.env`). Keep Valkey reachable only from the compose network,
as the bundled stack does: it publishes no Valkey port. With an external server (`REDIS_URL`), use
`rediss://` (TLS), and a database number that no other application and no other Specivo instance
uses. The `api` and the workers compare the request's deadline with their own clocks, so on more
than one host keep the clocks synchronised.

The worker that reads only the embedding queue (`celery-embeddings`) loads the model when it
starts and answers once it has. With `EMBEDDING_QUEUE=celery`, the general `celery-worker` reads the
embedding jobs and answers the queries too; each of its processes then loads the model on its first
query or embedding job, so budget a copy of the model per `celery-worker` process. Only the
`prefork` (default) and `solo` Celery pools answer queries; a worker started with another pool
logs a warning and search falls back to keyword matching.

Without Celery at all (a single process for development), set `SEARCH_QUERY_EMBEDDER=local`: each
`api` process then loads its own copy of the model on its first semantic search, as before 0.19.0.

See [Semantic search and embeddings](semantic-search.md) for what it is used for, how existing
content is indexed, how to check it works, and troubleshooting. For an offline host, see
[Air-gapped install](air-gapped.md#semantic-search-offline).
