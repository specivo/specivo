# Deployment Guide

## Requirements

- Docker 24+ with Docker Compose V2
- 2 GB RAM minimum (4 GB recommended)
- PostgreSQL with pgvector 0.8+, `pg_trgm`, `btree_gist` and `ltree` (bundled or external). External PostgreSQL is supported from 15. CI covers 18 and 19. The bundled database defaults to 19 and can use 18 with `SPECIVO_PG_IMAGE`. The container checks the database before it migrates (`python -m specivo.cli.db_check`)
- Redis 7+ or Valkey 9 (bundled or external; the bundled image is Valkey 9)

## Quick Start (Online)

```bash
# 1. Download the project
git clone https://github.com/specivo/specivo.git
cd specivo

# 2. Run the setup wizard
make configure

# 3. Start all services
make up

# 4. Open in browser
open http://localhost:9933
```

The setup wizard creates the `.env` file (with a generated `SECRET_KEY`), initializes the data directory, and configures the admin account.

## Quick Start (Docker Hub or GHCR)

If you already have Docker Compose configured:

```bash
docker pull specivo/specivo:latest
docker pull specivo/specivo:latest-media
make configure
make up
```

Pin to a specific version:

```bash
# In .env:
SPECIVO_VERSION=0.8.0
```

Both images are published to the GitHub Container Registry. To pull from there (for example where
Docker Hub is blocked), set this in `.env`:

```bash
SPECIVO_IMAGE=ghcr.io/specivo/specivo
```

## Offline / Airgapped Installation

For networks without internet access:

1. **On a machine with internet**: download the release bundle from [GitHub Releases](https://github.com/specivo/specivo/releases)

2. **Transfer** `specivo-X.Y.Z-bundle.tar.gz` to the target machine (USB, internal network, etc.)

3. **On the target machine**:

```bash
# Extract the bundle
tar xzf specivo-X.Y.Z-bundle.tar.gz
cd specivo-*

# Load the application and media images
docker load < specivo-image.tar

# Run the setup wizard
python3 scripts/configure.py

# Start with the version in the bundle
SPECIVO_VERSION="$(cat VERSION)" docker compose up -d
```

The bundle includes:
- Pre-built application and media images in `specivo-image.tar`
- Docker Compose configuration
- Nginx reverse proxy config
- Setup wizard (`scripts/configure.py`)
- Container entrypoint script
- Host-side model download script (`scripts/download-model.sh`), for air-gapped setups
- `Makefile` (`make help`; the `download-model`, `backfill-embeddings`, `reindex-fts` and
  `import-data` targets work against the bundle's compose file)
- Installation guide (`docs/INSTALL.md`)
- Software bill of materials and its signature, in `sbom/` (release bundles of 0.18.0 and later; see [Software bill of materials and signatures](#software-bill-of-materials-and-signatures))

## Software bill of materials and signatures

Each release publishes a CycloneDX software bill of materials (SBOM) for the application image.
Both images carry BuildKit SBOM attestations. The release signs both images, the CycloneDX SBOM and
the offline bundle with Sigstore (keyless: the
signing identity is the release workflow of this repository, on a `vX.Y.Z`
tag). Use it to know what is inside the image, to check new advisories against
it yourself, and to confirm that a file or image really comes from the release
workflow.

**Available from 0.18.0 on.** Releases up to and including 0.17.x have no SBOM
file, no SBOM attestation and no signatures, and at most the minimal build
provenance that BuildKit adds by default. The commands below fail for them:
`cosign verify` fails with a non-zero exit because the image has no signature,
`docker buildx imagetools inspect` shows no SBOM, and the release assets and
bundles have no `.cdx.json` or `.sigstore.json` files. This does not
mean an older image was tampered with; it was released before signing started.
To get an inventory of an older image, generate one yourself (it is not signed,
so it tells you what is inside, not where it came from):

```bash
trivy image --platform linux/amd64 --format cyclonedx --scanners license --output specivo-X.Y.Z.cdx.json specivo/specivo:X.Y.Z
```

Upgrading to 0.18.0 or later is the way to get signed images and SBOMs.

### What you get

| Where | File or attestation | What it is |
|---|---|---|
| GitHub Release assets, and `sbom/` in the offline bundle | `specivo-X.Y.Z.cdx.json` | CycloneDX (JSON) SBOM of the release image, linux/amd64. Lists the OS packages and Python packages in the image. It is an inventory only: it has no vulnerability data, so it does not go stale. |
| Same | `specivo-X.Y.Z.cdx.json.sigstore.json` | Sigstore bundle for the SBOM file: signature, signing certificate and transparency log proof. |
| GitHub Release assets | `specivo-X.Y.Z-bundle.tar.gz` and `specivo-X.Y.Z-bundle.tar.gz.sigstore.json` | The offline bundle and its Sigstore bundle. Verify the tarball before you extract it. |
| Docker Hub and GHCR, attached to the image index | SBOM attestation (SPDX) | Made by BuildKit at build time, for both platforms. |
| Docker Hub and GHCR, attached to the image index | Provenance attestation (SLSA) | Build provenance of the image, at maximum detail (source, build inputs, builder). |
| Docker Hub and GHCR, in the registry | Image signature | Keyless signature on the image digest. |

Tags: `X.Y.Z` and `X.Y.Z-media` are the exact versions on both registries. The tags `X.Y-media` and
`latest-media` follow the same policy as the application tags. `X.Y` and `latest` move
only for final releases: a pre-release such as `0.19.0-rc1` gets its own tag and
leaves `latest` on the last final release.

The SBOM file describes the linux/amd64 image. The arm64 image is built from
the same Dockerfile and lockfile, but its package list is not in the file. For
an arm64 inventory, run Trivy on that platform:
`trivy image --platform linux/arm64 --format cyclonedx --scanners license --output sbom-arm64.cdx.json specivo/specivo:X.Y.Z`.

### Scan the SBOM for vulnerabilities

The SBOM is an inventory. Scan it when you want to, including after the
release, as new advisories are published. You don't need a new release for
that.

```bash
trivy sbom specivo-X.Y.Z.cdx.json      # vulnerabilities, from Trivy's advisory database
grype sbom:specivo-X.Y.Z.cdx.json      # the same check with Grype
```

To keep the components in Dependency-Track, upload the file (Projects, then
Upload BOM, in the UI) or use the API:

```bash
curl -X POST "https://dtrack.example.com/api/v1/bom" \
  -H "X-Api-Key: $DTRACK_API_KEY" \
  -F "autoCreate=true" \
  -F "projectName=Specivo" \
  -F "projectVersion=X.Y.Z" \
  -F "bom=@specivo-X.Y.Z.cdx.json"
```

### Read the attestations

Attestations are attached to the image index. With Docker Buildx:

```bash
docker buildx imagetools inspect specivo/specivo:X.Y.Z --format '{{ json .SBOM }}'
docker buildx imagetools inspect specivo/specivo:X.Y.Z --format '{{ json .Provenance }}'
```

### Verify the signatures

You need [cosign](https://docs.sigstore.dev/cosign/system_config/installation/).
The release is signed with cosign v3.1.6. The checks below accept only the
release workflow of this repository, run on the `vX.Y.Z` tag of this version
(set `IDENTITY` to that tag), through the GitHub OIDC issuer:

```bash
IDENTITY='https://github.com/specivo/specivo/.github/workflows/release.yml@refs/tags/vX.Y.Z'
ISSUER=https://token.actions.githubusercontent.com
REPO=specivo/specivo

# The image, by digest. The signature is on the digest, not on the tag. The
# tag resolves to the signed digest; the template prints that digest.
DIGEST=$(docker buildx imagetools inspect specivo/specivo:X.Y.Z --format '{{.Manifest.Digest}}')
cosign verify "specivo/specivo@${DIGEST}" \
  --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" \
  --certificate-github-workflow-repository "$REPO" \
  --certificate-github-workflow-trigger push

# The GHCR copy: the same digest, signed separately on that registry
cosign verify "ghcr.io/specivo/specivo@${DIGEST}" \
  --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" \
  --certificate-github-workflow-repository "$REPO" \
  --certificate-github-workflow-trigger push

# The SBOM file, with its bundle
cosign verify-blob specivo-X.Y.Z.cdx.json \
  --bundle specivo-X.Y.Z.cdx.json.sigstore.json \
  --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" \
  --certificate-github-workflow-repository "$REPO" \
  --certificate-github-workflow-trigger push
```

To run exactly the image that was signed, pin the image reference by digest in
your compose override for each Specivo service (`image: specivo/specivo@${DIGEST}`) instead of the tag.
A tag can be moved; a digest cannot.

A successful check exits with 0. If it fails, don't use the file or the image.

### Verify offline (air-gapped)

The image signature is stored in the registry, so it cannot be checked
without access to the registry. The offline bundle and the SBOM can be checked
without it, with a copy of the Sigstore trusted root:

1. While online, download the public Sigstore trusted root, `trusted_root.json`,
   from the [sigstore/root-signing](https://github.com/sigstore/root-signing)
   repository (`targets/trusted_root.json`). Keep it with the bundle. Check it
   against your own trust policy before you rely on it.
2. Download `specivo-X.Y.Z-bundle.tar.gz.sigstore.json` next to the bundle, and
   transfer both files together.
3. On the air-gapped host, before you extract or load anything:

```bash
IDENTITY='https://github.com/specivo/specivo/.github/workflows/release.yml@refs/tags/vX.Y.Z'
ISSUER=https://token.actions.githubusercontent.com
REPO=specivo/specivo

cosign verify-blob specivo-X.Y.Z-bundle.tar.gz \
  --bundle specivo-X.Y.Z-bundle.tar.gz.sigstore.json \
  --trusted-root trusted_root.json \
  --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" \
  --certificate-github-workflow-repository "$REPO" \
  --certificate-github-workflow-trigger push
```

After extracting, the SBOM in `sbom/` is checked the same way:

```bash
cosign verify-blob sbom/specivo-X.Y.Z.cdx.json \
  --bundle sbom/specivo-X.Y.Z.cdx.json.sigstore.json \
  --trusted-root trusted_root.json \
  --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" \
  --certificate-github-workflow-repository "$REPO" \
  --certificate-github-workflow-trigger push
```

The bundle includes the transparency log entry that cosign writes at signing,
so the log is not queried for these checks. Don't add `--insecure-ignore-tlog`:
it skips the log check. Whether cosign 3.1.6 makes no network request with
`--trusted-root` is not verified yet; test it on an isolated host before you
rely on it.

## Architecture

```
[Browser] → :9933 → [Nginx] → :8000 → [FastAPI API]
                                            ↕
                                    [PostgreSQL] [Valkey]
                                            ↕
                                    [Celery Worker] [Celery Beat]
```

### Services

| Service | Image | Purpose |
|---------|-------|---------|
| **nginx** | nginx:1-alpine | Reverse proxy, static files, TLS termination |
| **init-data** | specivo/specivo | Runs once as root before `api` starts, prepares the app's directories in the data directory for the app user, then exits |
| **api** | specivo/specivo | FastAPI application server; needs about 300 MB and loads no embedding model |
| **celery-worker** | specivo/specivo | Async task processing (emails, webhooks, search reindex) |
| **celery-embeddings** | specivo/specivo | Embedding jobs for semantic search, on the `embeddings` queue, and the embeddings of search queries for `api` (through Valkey); one process, so one copy of the model in memory (about 1 GB in all) |
| **celery-media** | specivo/specivo | Reads meeting recordings' metadata with ffprobe (uploads it cannot read are deleted), on the `media` queue, one task at a time in PID 1 (`--pool=solo`); isolated: no `.env`, database or secret key, the `media` network to Valkey only as the ACL user `specivo-media` (its queue and `media:*` keys), the recordings read-only, read-only root, no capabilities, CPU/memory/process limits |
| **celery-beat** | specivo/specivo | Scheduled task runner |
| **db** | pgvector/pgvector:pg19 (or `SPECIVO_PG_IMAGE`) | PostgreSQL with pgvector (optional — use external) |
| **valkey** | valkey/valkey:9-alpine | Cache, task broker, pub/sub (optional — use external) |

## Configuration

### Environment Variables

All configuration is via environment variables. Set them in `.env` (gitignored; it holds secrets). It is the only file Docker Compose reads.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `COMPOSE_PROJECT_NAME` | No | `specivo` | Instance name (prefix for containers, networks, volumes) |
| `SECRET_KEY` | Yes | — | JWT signing key and root of the key that encrypts stored secrets (min 32 bytes; placeholders are refused). Compose will not start without it. Never change it on a running install |
| `POSTGRES_PASSWORD` | Yes (bundled `db`) | — | Password of the bundled PostgreSQL; Compose builds `DATABASE_URL` from it and stops without it. Random, letters, digits and `-._~`. PostgreSQL applies it only when it first creates the data directory |
| `DATABASE_URL` | No | built from `POSTGRES_PASSWORD` | PostgreSQL connection string. Set it to use your own database; it then wins over the bundled default |
| `VALKEY_PASSWORD` | Yes | — | Password of the bundled Valkey; Compose builds `REDIS_URL` from it and starts Valkey with it |
| `REDIS_URL` | No | `redis://:<VALKEY_PASSWORD>@valkey:6379/0` | Cache and Celery broker (Redis protocol); the default is the bundled Valkey. Set it in `.env` to use your own server |
| `VALKEY_MEMORY_WARN_MB` | No | `512` | Valkey memory (MiB) past which `/health/` reports `redis_memory: high` and the worker logs a warning every 5 minutes; see [Valkey memory](#valkey-memory). `0`: only a server `maxmemory` warns |
| `SPECIVO_PORT` | No | `9933` | External port (nginx) |
| `MEETING_MEDIA_MAX_SIZE_MB` | No | `500` | Largest meeting recording in MB (413 above it; at most `2000`). The bundled nginx lets this route through up to 2 GB and leaves the limit to the app; a proxy of your own needs a body limit at least this large for `.../meetings/<n>/media/` |
| `FFPROBE_PATH` | No | empty (`ffprobe` on `PATH`) | ffprobe binary for recording metadata; the `-media` image bundles Debian's `ffmpeg`. Missing: metadata is `unavailable`, everything else works |
| `FFPROBE_TIMEOUT_SECONDS` | No | `30` | Seconds one probe may run before its process group is killed |
| `MEDIA_TOOL_MEMORY_MB` | No | `1024` | Address space one ffprobe run may use |
| `MEDIA_VALKEY_PASSWORD` | Yes | — | Password of `specivo-media`, the Valkey ACL user of `celery-media` (its queue and `media:*` keys only); the bundled Valkey creates it at every start |
| `MEDIA_REDIS_URL` | No | built from `MEDIA_VALKEY_PASSWORD` | Broker URL of `celery-media`; set it with your own Valkey, for a user created there with the same rules |
| `MEDIA_QUEUE` | No | `media` | Celery queue of the media tool tasks, read by `celery-media`; `celery` runs them in `celery-worker`, only with `MEDIA_ALLOW_UNISOLATED=true` and with `celery-worker` on the `-media` image (the default image has no ffprobe) |
| `MEDIA_ALLOW_UNSANDBOXED` | No | `false` | Run ffprobe without its sandbox (Landlock, seccomp, prlimit) where the host cannot apply it; development machines only. Off: such a host refuses probes (`sandbox_unavailable`) |
| `MEDIA_WORKER_MEMORY` / `MEDIA_WORKER_CPUS` | No | `1536m` / `1` | Limits of the `celery-media` container |
| `SPECIVO_VERSION` | No | `latest` | Docker image tag |
| `SPECIVO_DATA_DIR` | No | `./specivo-data` | Persistent data directory |
| `DEBUG` | No | `false` | Enable debug mode |
| `REGISTRATION_MODE` | No | `open` | `open`, `invite_only`, or `disabled` |
| `CORS_ORIGINS` | No | `[]` | Allowed CORS origins (JSON array) |
| `SMTP_HOST` | No | `localhost` | Email server |
| `SMTP_PORT` | No | `587` | Email server port |
| `SMTP_FROM` | No | `noreply@specivo.dev` | Sender address |
| `EMBEDDING_ONNX_THREADS` | No | `2` | CPU threads for the embedding model (`0` = all cores) |
| `EMBEDDING_WORKER_CONCURRENCY` | No | `1` | Processes in `celery-embeddings`; each loads its own copy of the model |
| `EMBEDDING_QUEUE` | No | `embeddings` | Celery queue for embedding jobs; `celery` runs them in `celery-worker` instead |
| `SEARCH_QUERY_EMBEDDER` | No | `worker` | Where search queries are embedded: `worker` (the worker that reads `EMBEDDING_QUEUE`, through Valkey) or `local` (in each `api` process; for a setup with no Celery worker) |
| `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` | No | `3` | Seconds a search waits for the worker's query embedding before it falls back to keyword matching (at most `10`) |
| `SEARCH_INDEX_COMMENTS` | No | `true` | Index comments for search |
| `SEARCH_MIN_COMMENT_LENGTH` | No | `20` | Comments shorter than this are not indexed |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | No | `true` | Skip comments made by API keys or service accounts |
| `INSTALLED_PLUGINS` | No | `[]` | Plugins by dotted path (JSON array). A plugin can add password hashers and import sources |
| `PASSWORD_HASHERS` | No | `[]` | Extra password hasher classes by dotted path (JSON array) |
| `LEGACY_PASSWORD_ALGORITHMS` | No | `[]` | Imported password formats allowed to sign in, e.g. `["redmine_sha1"]` |
| `LEGACY_PASSWORD_HASHES_EXPIRE_AT` | No | — | After this time no imported password works, e.g. `2027-03-31T00:00:00Z` |

The last three are explained in the user guide under
[Configuration](https://specivo.io/docs/specivo/install/configuration/#imported-passwords).

### Semantic search

Semantic and hybrid search need the `multilingual-e5-small` embedding model, which is not in the
image or the release bundle. Download it into `$SPECIVO_DATA_DIR/models/` with
`docker compose exec api python -m specivo.cli.download_model` (or `make download-model`; pinned
revision, SHA-256 checked), then run
`docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings` (or `make backfill-embeddings`)
to index existing content. The `celery-embeddings` service embeds new content as it is saved. See
[Semantic search and embeddings](https://specivo.io/docs/specivo/install/semantic-search/) for
what is indexed when, offline setup, and troubleshooting.

### Container user

The app containers (`api`, the Celery services and anything you run with
`docker compose exec api ...`) run as the unprivileged user `specivo`, UID/GID `10001`. The
application files in the image are read-only for that user. In the data directory
(`/app/data`, i.e. `SPECIVO_DATA_DIR`) it owns only these subdirectories:

| Directory | Holds |
|-----------|-------|
| `attachments/` | Uploaded files |
| `avatars/` | Profile photos |
| `models/` | The embedding model |
| `logs/app/` | `specivo.log` and its rotations (earlier versions wrote `logs/specivo.log`) |
| `state/` | The one-time admin bootstrap file (mode 0700) |

The data directory itself, `logs/`, `postgresql/`, `valkey/` and `logs/nginx/` are **not** the
app's. The data directory stays with root, or with the user who created it, and the app cannot
create, rename or replace entries in it. That matters because Docker mounts the host paths of
`postgresql/`, `valkey/` and `logs/nginx/` into other containers. Celery beat keeps its schedule in
the app user's home (`/home/specivo/.local/state/specivo/`, mode 0700).

- **Ownership is set on start.** The one-shot `init-data` service runs as root before `api`. It
  creates the directories above when they are missing, gives them to `10001:10001`, and moves the
  installer's `.bootstrap.json` into `state/`. The image's entrypoint does the same when a container
  is started as root (`docker run --user 0 ...`) and then drops to `10001` with `setpriv`. The root
  step is careful about what it changes:
    - A directory that already belongs to `10001` is not walked again, so restarts stay fast.
    - It never follows a symlink. If one of these directories is a symlink, it warns and leaves it
      alone: mount the target there instead. It also skips a directory on another filesystem (for
      example a separate volume) or owned by another user; `chown` those yourself.
    - Inside a directory it changes only entries owned by root or by the data directory's owner,
      and only directories and regular files with a single link. A hard-linked file keeps its owner
      and is reported, because changing it would change every name it is linked under.
    - If an earlier 0.9.0 build gave the data directory or `logs/` to the app, it gives them back
      to root, and it removes world-write permission from the data directory.
    - It works through file descriptors (`specivo/ops/fix_ownership.py`): each entry is opened
      without following symlinks and checked again before its owner changes, so renaming or
      swapping entries while it runs cannot point it elsewhere.
    - It does not enter a directory the app user already owns, because a running app container
      could change it meanwhile. If such a directory holds files of root, it says so: stop all app
      containers and run `docker compose run --rm init-data fix-permissions --all`, which does
      enter them.
- **Run `init-data` with the app containers stopped.** `docker compose up` starts it before `api`,
  but on an upgrade the old `celery-worker`, `celery-embeddings` and `celery-beat` containers can
  still be running at that moment. Stop them first (see [Upgrade](#upgrade)).
- **Host directories you mount yourself** (another data path, extra theme or error-page
  directories, a directory of attachment files for `import_data --files-path`) must be readable by `10001`, and
  writable where the app writes to them. Give such a directory to the app user on the host:

  ```bash
  sudo chown -R 10001:10001 /srv/specivo-uploads
  ```

- **Running without root at all.** Set `user:` on the app services and the entrypoint skips the
  ownership step and runs as given; this also works with a read-only root filesystem. Create the
  app directories and give them to that user on the host first, because nothing will do it for
  you, e.g. `cd <SPECIVO_DATA_DIR> && sudo mkdir -p attachments avatars models state logs/app &&
  sudo chown 10001:10001 attachments avatars models state logs/app && sudo chmod 700 state`
  (plus `chown -R` for directories that already hold files). A minimal
  `docker-compose.override.yml`:

  ```yaml
  services:
    init-data:
      user: "10001:10001"   # not root: it leaves ownership alone and exits
    api:
      user: "10001:10001"
      read_only: true       # optional
      tmpfs: [/tmp]
    celery-worker:
      user: "10001:10001"
    celery-embeddings:
      user: "10001:10001"
    celery-beat:
      user: "10001:10001"
  ```

  With a read-only root filesystem the home directory is read-only too, so Celery beat keeps its
  schedule in a private directory under `/tmp` (hence the `tmpfs`), which starts over on every
  restart: the periodic jobs then run once soon after a restart, which is harmless. To keep it, mount
  a volume at `/home/specivo/.local/state/specivo` or set `CELERY_BEAT_SCHEDULE_FILE`.

  For a different UID, build the image with `--build-arg SPECIVO_UID=... --build-arg
  SPECIVO_GID=...`, or use that UID in `user:` and own the data directory accordingly.
- **Health check.** The image has a `HEALTHCHECK` that requests `/health/` (behind
  `STEALTH_PREFIX` when set) in the container that runs the web server; in the Celery containers it
  passes without probing.
- **Stopping.** On `docker compose stop` uvicorn finishes the requests it can, cancels those still
  open after 5 s (`--timeout-graceful-shutdown 5`: open live-update sockets and MCP streams), gives
  their audit rows 3 s more and shuts down. The api service has `stop_grace_period: 20s` for that. If
  you start uvicorn yourself, pass the same option.

### Using External Database

To connect your own PostgreSQL server (15–19):

1. As a superuser, create the role and the database it owns, and pgvector, which is not a trusted
   extension: `CREATE ROLE specivo LOGIN PASSWORD '...'; CREATE DATABASE specivo OWNER specivo; \c specivo; CREATE EXTENSION vector;`. The
   migrations create `pg_trgm`, `ltree` and `btree_gist` themselves. The role needs no superuser.
2. Set `DATABASE_URL` in `.env` (the only file `docker-compose.yml` reads; without it Compose builds
   the URL for the bundled database from `POSTGRES_PASSWORD`). Your URL wins, and `POSTGRES_PASSWORD`
   is not needed. A `postgresql://` URL is used through asyncpg, and libpq's `sslmode=` works; the CA
   file goes into `PGSSLROOTCERT`, not the URL. A password with characters other than letters,
   digits and `-._~` goes into the URL percent-encoded (`@` is `%40`)
3. Turn the bundled `db` off in `docker-compose.override.yml` (`services: db: profiles:
   [bundled-db]`) rather than editing `docker-compose.yml`. `make configure` writes that file when
   you choose an external database.

PgBouncer works in session mode only. Privileges, TLS, poolers, managed services, backups and
major upgrades: the guide's Configuration page, "External database and Redis".

```env
# .env
DATABASE_URL=postgresql://specivo:password@your-db-host:5432/specivo?sslmode=verify-full
PGSSLROOTCERT=/run/specivo/db-ca.crt
```

### Using External Redis

Any Redis 7+ or Valkey server works:

```env
# .env
REDIS_URL=redis://your-redis-host:6379/0
```

Set it in `.env`, like `DATABASE_URL`, with the password in it if the server has one
(`redis://:password@your-redis-host:6379/0`). Turn the `valkey` service off in
`docker-compose.override.yml` (`profiles: [bundled-valkey]`). Like `db`, it is an optional dependency
of the `api` container. Compose still asks for a `VALKEY_PASSWORD` (any generated value).

### Valkey memory

Valkey holds the Celery queue, the rate-limit counters, the audit throttle's counts and caches. The
bundled server runs with no `maxmemory` and no eviction policy on purpose: evicting keys would drop
queued tasks, rate-limit counters and counts of throttled audit events. Do not add an eviction policy
(`maxmemory-policy allkeys-lru` and the like). With your own server, keep its policy at
`noeviction`. Memory is watched instead:

- `/health/` reports `redis_memory`: `ok`, `high` once Valkey uses more than `VALKEY_MEMORY_WARN_MB`
  (default 512 MiB; with a `maxmemory` set on the server, 80 % of it when that is lower), or `unknown`
  when the server refuses `INFO`. While it is `high`, `status` is `degraded`. The answer stays HTTP
  200, so the container health check does not restart anything. The reading is taken at most every
  10 s. The bundled nginx answers `/health/` only to private networks (the Docker networks and
  localhost), so poll it from the host or your monitoring network, not from the internet.
- The `check-valkey-memory` beat task logs a warning in the `celery-worker` log every 5 minutes while
  the memory is high: `Valkey uses N MiB of memory, past the warning threshold ...`.

A small install uses a few MiB. The audit throttle's waiting counts are bounded (at most 50,000
per-address keys and 10,000 claims) and the sweep drains them every two minutes; each address also
holds a one-minute window key. A heavy spray of refused credentials from many addresses stays in the
order of 100 MiB, so the default threshold leaves room for it and warns about anything larger.

**Recommended alert.** Poll `/health/` (behind `STEALTH_PREFIX` when set) from the host every minute
and alert when
`redis_memory` is `high` for 10 minutes, or alert on the warning line in the worker log. To see what
grows: `docker compose exec valkey sh -c 'REDISCLI_AUTH="$VALKEY_PASSWORD" valkey-cli --no-auth-warning --bigkeys'`
and `INFO keyspace`. Without a limit, Valkey grows until the host runs out of memory and the kernel
stops it. It restarts with its data, kept in its append-only file; if that data is what filled the
memory, it can be stopped again while loading it. With a `maxmemory` and `noeviction`, Valkey refuses
writes instead: new tasks are not queued, and every throttled audit event is written as a row of its
own, so no audit row is lost, but the throttle no longer holds back a flood of rows.

## Multiple instances on one host

You can run several Specivo instances on the same machine, each with its own containers, network, database, and port. This is useful for:

- Separate instances per team or department
- Staging + production on the same server
- Multi-tenant setups with isolated data

### How it works

Set `COMPOSE_PROJECT_NAME` to a unique value per instance. Docker Compose uses this to prefix all container names, networks, and volumes automatically. No container name conflicts.

### Example: three instances

```bash
# Copy the project for each instance
cp -r specivo specivo-engineering
cp -r specivo specivo-marketing
cp -r specivo specivo-staging
```

Each instance gets its own `.env`:

**specivo-engineering/.env:**
```env
COMPOSE_PROJECT_NAME=specivo-eng
SPECIVO_PORT=9933
POSTGRES_DB=specivo_eng
SECRET_KEY=<its own key>
POSTGRES_PASSWORD=<its own password>
VALKEY_PASSWORD=<its own password>
```

**specivo-marketing/.env:**
```env
COMPOSE_PROJECT_NAME=specivo-mkt
SPECIVO_PORT=9934
POSTGRES_DB=specivo_mkt
SECRET_KEY=<its own key>
POSTGRES_PASSWORD=<its own password>
VALKEY_PASSWORD=<its own password>
```

**specivo-staging/.env:**
```env
COMPOSE_PROJECT_NAME=specivo-stg
SPECIVO_PORT=9935
POSTGRES_DB=specivo_stg
SECRET_KEY=<its own key>
POSTGRES_PASSWORD=<its own password>
VALKEY_PASSWORD=<its own password>
```

Start each:
```bash
cd specivo-engineering && docker compose up -d
cd specivo-marketing  && docker compose up -d
cd specivo-staging    && docker compose up -d
```

Each instance gets isolated containers:
```
specivo-eng-api-1, specivo-eng-nginx-1, specivo-eng-valkey-1, ...
specivo-mkt-api-1, specivo-mkt-nginx-1, specivo-mkt-valkey-1, ...
specivo-stg-api-1, specivo-stg-nginx-1, specivo-stg-valkey-1, ...
```

### Shared external database

If you use an external PostgreSQL server, create a separate database for each instance:

```sql
CREATE DATABASE specivo_eng OWNER specivo;
CREATE DATABASE specivo_mkt OWNER specivo;
CREATE DATABASE specivo_stg OWNER specivo;

-- Each database needs pgvector, created by a superuser
\c specivo_eng
CREATE EXTENSION IF NOT EXISTS vector;
-- repeat for other databases
```

Then point each instance's `DATABASE_URL` to its database, and turn the `db` service off in each instance's `docker-compose.override.yml` (see "Using External Database" above).

### Shared external Redis

You can share one Redis server across instances by using different database numbers:

```env
# Instance 1
REDIS_URL=redis://redis-host:6379/0

# Instance 2
REDIS_URL=redis://redis-host:6379/1

# Instance 3
REDIS_URL=redis://redis-host:6379/2
```

Remove the `valkey` service from each instance's `docker-compose.yml` (left in, it needs its own `VALKEY_PASSWORD`).

### Reverse proxy for multiple instances

Put all instances behind one nginx with different subdomains:

```nginx
server {
    listen 443 ssl;
    server_name eng.specivo.example.com;
    location / { proxy_pass http://localhost:9933; }
}

server {
    listen 443 ssl;
    server_name mkt.specivo.example.com;
    location / { proxy_pass http://localhost:9934; }
}

server {
    listen 443 ssl;
    server_name staging.specivo.example.com;
    location / { proxy_pass http://localhost:9935; }
}
```

## SSL/TLS

### Option 1: Reverse Proxy (recommended)

Place Specivo behind your existing reverse proxy (Nginx, Caddy, Traefik):

```nginx
# Your main Nginx
server {
    listen 443 ssl;
    server_name specivo.example.com;

    ssl_certificate /etc/ssl/certs/specivo.pem;
    ssl_certificate_key /etc/ssl/private/specivo.key;

    location / {
        proxy_pass http://localhost:9933;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # WebSocket support (live updates at /ws/)
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 120s;
    }
}
```

Browsers keep a WebSocket open at `/ws/` (after `STEALTH_PREFIX`) for live updates. Whatever proxy
you use must let it upgrade, keep it open well past the 25 second heartbeat, and either pass `Host`
on unchanged or have `APP_URL` set to the public address. See "Live updates (WebSockets)" in the
[configuration guide](guide/en/install/configuration.md#live-updates-websockets).

#### Calendar feed URLs in your proxy's logs

A calendar feed URL carries its secret in the path: `/calendar/feeds/<token>.ics` (after
`STEALTH_PREFIX`). Anyone who reads the token from a log can read the feed. The bundled nginx cuts
the token to its first 8 characters in its access log and writes only critical errors for that path.
Specivo's own logs do the same. A proxy in front of it logs the whole path by default, so do the
same there. For nginx:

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

The URL of an HTTP mail source (`/api/v1/mail/inbound/<token>/`) names the source the same way. The
bundled nginx and Specivo's own logs cut that token too; in your proxy, add a second line to the map,
`"~^(?<mail>[^?]*/mail/inbound/[A-Za-z0-9_-]{0,8})" "${mail}...";`, and a location for
`/api/v1/mail/inbound/` like the one above (with `client_max_body_size` at least
`MAIL_IN_MAX_MESSAGE_MB`). In Caddy, `log_skip /api/v1/mail/inbound/*`.

Hermes event receiver URLs (`/api/v1/hermes/events/<token>/`) receive the same treatment in
Specivo's app logs and bundled nginx. For an external nginx proxy, add
`"~^(?<hermes>[^?]*/hermes/events/[A-Za-z0-9_-]{0,8})" "${hermes}...";` to the map and add a
location for `/api/v1/hermes/events/` with the same proxy headers and `error_log ... crit` as above.
Include `STEALTH_PREFIX` in the location when configured. In Caddy, use
`log_skip /api/v1/hermes/events/*` with the configured prefix.

### Incoming mail from an IMAP mailbox on your own network

An IMAP mail source connects only to public addresses: the worker resolves the
host right before each connection and refuses a private, loopback, link-local
or reserved address, so an administrator cannot point the poller at internal
services. A mail server on your own network (a local Dovecot, a server on the
LAN or on the compose network) needs the operator setting
`MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS=true` in `.env`, then a restart of the
worker. TLS still checks the certificate against the host name you entered.

### Option 2: Caddy (auto-HTTPS)

```Caddyfile
specivo.example.com {
    reverse_proxy localhost:9933
}
```

## Backup

### Database

```bash
# Dump
docker compose exec db pg_dump -U specivo specivo > backup.sql

# Restore
docker compose exec -T db psql -U specivo specivo < backup.sql
```

For an external database, use the PostgreSQL client of the server's major. The
[backup and restore guide](guide/en/install/backup-restore.md) gives the commands for keeping the
administrator-owned vector extension out of the restore.

### Data Directory

Back up the entire `SPECIVO_DATA_DIR`:

```bash
tar czf specivo-backup-$(date +%Y%m%d).tar.gz specivo-data/
```

## Upgrade

### Online

```bash
# Pull new image
docker compose pull

# Stop the app containers, so none runs while init-data prepares the data directory
docker compose stop api celery-worker celery-embeddings celery-beat

# Start (init-data prepares the app directories, the entrypoint runs migrations)
docker compose up -d
```

Since 0.9.0 the containers run as UID `10001` instead of root. Take the new
`docker-compose.yml` with the upgrade: on the first start its `init-data` service gives the app
directories, with the files an older version wrote as root, to that user. See [Container user](#container-user).

### Offline

```bash
# Load new image from bundle
docker load < specivo-image.tar

# Stop the app containers, then start
docker compose stop api celery-worker celery-embeddings celery-beat
docker compose up -d
```

### Release-specific steps

Some releases need a step after the containers start, such as rebuilding the search index.
The user guide lists them per release under
[Upgrading](https://specivo.io/docs/specivo/install/upgrading/).

### Pin Version

```env
SPECIVO_VERSION=0.8.0
```

## Admin Management

```bash
# Create admin user
make create-admin login=admin email=admin@example.com password=secret

# Reset password
make reset-password login=admin password=newpassword
```

Accounts imported with their old passwords can be inspected and retired with the same command
(see [Imported passwords](https://specivo.io/docs/specivo/install/configuration/#imported-passwords)):

```bash
# Registered password hashers, whether each is enabled, and how many accounts use it
docker compose exec api python -m specivo.cli.admin password-hashers

# Accounts that still hold an imported password hash
docker compose exec api python -m specivo.cli.admin legacy-passwords

# Make them use password recovery from now on
docker compose exec api python -m specivo.cli.admin legacy-passwords expire --yes
```

### Marking past agent-logged time entries

Time entries record how they were written (web, REST with an API key, MCP, import). Entries
written before an instance had that column are all marked as manual, also the ones agents logged
through MCP under a person's account, so they still count as people's hours. A one-off command
finds the MCP audit row each such entry was written with and, where exactly one fits (same user,
created in the same second, same hours, project and issue), marks the entry as logged through MCP.
Hours, dates, comments and authors are never changed. Entries whose audit rows are past the audit
retention, or that cannot be told apart, stay as they are.

```bash
# Dry run (the default): prints counts only and changes nothing
docker compose exec api python -m specivo.cli.backfill_time_entry_source

# Mark the matched entries; safe to run again
docker compose exec api python -m specivo.cli.backfill_time_entry_source --apply

# Optionally limit the run to entries created in a date range (UTC)
docker compose exec api python -m specivo.cli.backfill_time_entry_source --since 2026-11-01 --until 2026-11-27
```

The run reads one group of audit rows at a time and only the time entries created near them. On an
instance with millions of time entries, a temporary index makes it faster:
`CREATE INDEX CONCURRENTLY tmp_time_entries_user_created ON time_entries (user_id, created_at);`
before the run, and `DROP INDEX CONCURRENTLY tmp_time_entries_user_created;` after it.

## Troubleshooting

### Database connection failed

Check that PostgreSQL is running and the extensions are installed:

```bash
docker compose exec db psql -U specivo -d specivo -c "SELECT * FROM pg_extension;"
```

### Migrations failed

Run migrations manually:

```bash
docker compose exec api alembic upgrade head
```

### Container health check failing

Check logs:

```bash
docker compose logs api --tail 50
```

### Port conflict

Change the port in `.env`:

```env
SPECIVO_PORT=8080
```
