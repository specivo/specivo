---
description: Install Specivo with Docker — clone the repo, run docker compose up, create the first admin, and sign in at port 9933.
---

# Quick start with Docker

This is the recommended way to run Specivo. You clone the repo (for the compose file and nginx
config), bring the stack up, and create your first admin user. The application and media images are pulled from
Docker Hub (or from the GitHub Container Registry, see below), so there is nothing to build.

## 1. Clone and start

```bash
git clone https://github.com/specivo/specivo.git
cd specivo
[ -e .env ] || (umask 077; printf 'SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\nVALKEY_PASSWORD=%s\nMEDIA_VALKEY_PASSWORD=%s\n' "$(openssl rand -hex 64)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)
docker compose up -d
```

The command creates `.env` with a random signing key, passwords for PostgreSQL and
Valkey, and a separate Valkey password for the isolated media worker.
Compose refuses to start without them: there are no built-in defaults. The key signs sign-in tokens
and encrypts the secrets Specivo stores; the database and cache server accept only their password.
Keep the file; see [Configuration](configuration.md#secrets-secret_key). Prefer questions
to commands? `make configure` asks for the port, the data directory and the first admin, and writes
the whole `.env` for you.

`docker compose up -d` pulls `specivo/specivo:latest` and `specivo/specivo:latest-media`, along with the
Postgres, Valkey and nginx images. Only `celery-media` uses the image that includes `ffprobe`. It starts the
services in the background. The first run takes a moment while images download.

!!! tip "Docker Hub blocked or slow?"
    Every release is also published to the GitHub Container Registry as
    `ghcr.io/specivo/specivo`, with the same tags and the same image digests. To pull from there,
    put this in `.env` (next to `docker-compose.yml`) before `docker compose up -d`:

    ```bash
    SPECIVO_IMAGE=ghcr.io/specivo/specivo
    ```

    It needs no GitHub account. The Postgres, Valkey and nginx images still come from Docker Hub;
    use a registry mirror for those if Docker Hub is unreachable.

You can watch it come up:

```bash
docker compose ps
docker compose logs -f api
```

!!! note "Migrations and seed data run for you"
    The API container's entrypoint waits for the database, applies all migrations, and seeds the
    default trackers, statuses, priorities, and metadata presets. You do **not** run `migrate` or
    `seed` by hand on the Docker path — by the time the `api` service is healthy, the database is
    ready.

## 2. Create the first admin user

There is no public sign-up for the very first account — you create it from the command line:

```bash
docker compose exec api python -m specivo.cli.admin create \
  --login admin --email you@example.com --password 'choose-a-strong-one'
```

Use a real address you control and a strong password. This account can then create projects, invite
other users, and manage everything from the UI.

## 3. Sign in

Open **http://localhost:9933** (or `http://your-specivo-host:9933`) and sign in with the login and
password you just set. From here, follow
[Your first 10 minutes](../getting-started/first-10-minutes.md) to create a project and your first
issue.

## Before you go to production

The defaults are tuned for a quick local start, not for a public deployment. Three things to look at:

!!! warning "Keep your SECRET_KEY safe"
    There is no default key: the stack starts only with the `SECRET_KEY` in your `.env`. Do not
    share it, back it up with the database, and never change it on a running install. The same goes
    for `POSTGRES_PASSWORD`, which PostgreSQL applies only when it first creates the database: do
    not edit it afterwards without changing it inside the database too. See
    [Configuration](configuration.md#secrets-secret_key).

!!! tip "Pin your version"
    `latest` is convenient for trying things out, but for a real deployment pin a specific release
    so upgrades are deliberate. Set `SPECIVO_VERSION` in `.env` (for example `SPECIVO_VERSION=0.1.10`)
    and re-run `docker compose up -d`.

!!! tip "Size the database for the host"
    The bundled PostgreSQL starts with the `small` settings profile, safe on a 2 GB host. On a host
    with 8 GB or more, set `DB_PROFILE=medium` (or `large` from 32 GB, with `DB_SHM_SIZE=4g`) in
    `.env` and run `docker compose up -d`. See
    [PostgreSQL settings profiles](configuration.md#postgresql-profiles).

When you are ready to harden the install, work through [Configuration](configuration.md) — it covers
secrets, registration mode, CORS, SMTP, and pointing at an external database.

## Stopping and restarting

```bash
docker compose stop      # stop the stack, keep data
docker compose up -d     # start it again
docker compose down      # stop and remove containers (data in SPECIVO_DATA_DIR is kept)
```

Your data lives in `SPECIVO_DATA_DIR` (default `./specivo-data`), so `down` does not erase it. See
[Backup & restore](backup-restore.md) before you rely on the install.
