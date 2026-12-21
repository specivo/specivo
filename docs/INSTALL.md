# Specivo — Installation guide

## Requirements

- Docker 24+ with Docker Compose V2
- 2 GB RAM minimum

## Online installation

```bash
git clone https://github.com/specivo/specivo.git
cd specivo
make configure     # writes .env, with a generated SECRET_KEY
make up            # docker compose up -d
```

Open http://localhost:9933

Compose pulls an application image and a matching `-media` tag for the isolated media worker.

## Offline installation

If you received this as a bundle (specivo-X.Y.Z-bundle.tar.gz):

```bash
# 1. Extract
tar xzf specivo-*-bundle.tar.gz

# 2. Load the application and media images
docker load < specivo-image.tar

# 3. Configure
python3 scripts/configure.py

# 4. Start with the loaded tags
SPECIVO_VERSION="$(cat VERSION)" docker compose up -d
```

Open http://localhost:9933

`configure.py` (and `make configure`) creates `.env` readable only by its owner (mode `0600`),
because it holds the database and cache passwords and `SECRET_KEY`. Docker Compose reads it as the user who runs
it, so run `configure.py` and `docker compose` / `make up` as the same user, or both with `sudo`.

`.env` is the only settings file. `docker compose` will not start without a `SECRET_KEY`, a
`POSTGRES_PASSWORD`, a `VALKEY_PASSWORD` and a `MEDIA_VALKEY_PASSWORD` in it, and the application refuses placeholder keys and
weak passwords for the bundled services. `configure.py` generates these values. Keep the key and never
change it on a running install: a new key signs everyone out and makes the secrets Specivo stores
(single sign-on client secrets) unreadable. Re-running `configure.py` keeps the key already in `.env`.
PostgreSQL applies `POSTGRES_PASSWORD` only when it first creates the data directory
(`<data dir>/postgresql`), so `configure.py` generates a new one only while that directory is empty,
and keeps the one in `.env` afterwards; to change it later, see
[Upgrading to 0.16.0](guide/en/install/upgrading.md#the-bundled-database-and-cache-server-get-passwords).

## Verify the SBOM

The bundle contains the software bill of materials (CycloneDX) of the image
and its Sigstore signature bundle, in `sbom/`. Release bundles are signed; a
bundle made with `make bundle` is not.

Bundles of 0.18.0 and later have `sbom/`. Older bundles have no SBOM and no
signatures, so the commands below fail for them; see "Software bill of
materials and signatures" in `docs/deployment.md` for how to generate an
unsigned SBOM of an older image.

From the directory you extracted the bundle into:

```bash
trivy sbom sbom/specivo-X.Y.Z.cdx.json   # vulnerabilities, needs Trivy and its advisory database
```

To check the signature without contacting Sigstore, you need a copy of
`trusted_root.json` (fetch it online once, see the deployment guide). Check the
bundle tarball the same way before you extract it. Then:

```bash
IDENTITY='https://github.com/specivo/specivo/.github/workflows/release.yml@refs/tags/vX.Y.Z'
cosign verify-blob sbom/specivo-X.Y.Z.cdx.json \
  --bundle sbom/specivo-X.Y.Z.cdx.json.sigstore.json \
  --trusted-root trusted_root.json \
  --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-repository specivo/specivo \
  --certificate-github-workflow-trigger push
```

The full procedure, including the caveats on offline checks, is in the
"Software bill of materials and signatures" section of
[docs/deployment.md](https://github.com/specivo/specivo/blob/main/docs/deployment.md#software-bill-of-materials-and-signatures).

## What happens on first start

1. PostgreSQL and Valkey start
2. `init-data` creates the app's folders in the data directory (`attachments`, `avatars`, `models`,
   `state`, `logs/app`), gives them to the app user (UID/GID `10001`) and exits; the data directory
   itself stays yours. The app containers then run as that user, not root
3. Database migrations run automatically
4. Default data (roles, statuses, priorities) is seeded
5. Admin account is created (from your configure answers)
6. API starts on port 8000, nginx proxies on port 9933

If you mount other host directories into the app containers, or point the data directory at an
existing folder, make them readable (and, for uploads, writable) by that user:
`sudo chown -R 10001:10001 <dir>`. To run without any root step, set `user: "10001:10001"` on the
`init-data`, `api` and Celery services in `docker-compose.override.yml`; see "Container user" in
`docs/deployment.md`.

## Multiple instances on one host

You can run several Specivo instances on the same machine (one per team, one for staging, etc.). Each instance gets isolated containers, networks, and data.

```bash
# Clone a second copy
cp -r specivo specivo-marketing
cd specivo-marketing

# Set a unique instance name and port
echo "COMPOSE_PROJECT_NAME=specivo-marketing" >> .env
echo "SPECIVO_PORT=9935" >> .env
echo "POSTGRES_DB=specivo_marketing" >> .env

# Start
docker compose up -d
```

Each instance uses its own:
- Container names (auto-prefixed with the project name)
- Docker network (isolated)
- Data volumes (separate databases)
- External port

## Using an external database or cache server

The bundled `db` (PostgreSQL) and `valkey` (cache and Celery broker) services are optional. To use
your own servers instead, set the URLs in `.env` (`make configure` asks for them too). Set them in
`.env`, the only file `docker-compose.yml` reads.

```bash
# In .env
DATABASE_URL=postgresql+asyncpg://user:password@dbhost:5432/specivo
REDIS_URL=redis://cachehost:6379/0
```

Then remove the `db` and/or `valkey` service from `docker-compose.yml`. The `api` container lists
both as optional dependencies (`required: false`), so the stack starts without them. If you leave
`valkey` in, set a `VALKEY_PASSWORD` anyway (Compose asks for it, and the server uses it); leave
`db` in without a `POSTGRES_PASSWORD` and it refuses to start, which does no harm when no URL points
at it. Put a password with characters other than letters, digits and `-._~` into the URL
percent-encoded (`@` is `%40`).

Make sure the database has the `ltree` and `vector` extensions:
```sql
CREATE EXTENSION IF NOT EXISTS ltree;
CREATE EXTENSION IF NOT EXISTS vector;
```

## Hybrid search (embedding model)

Specivo supports hybrid search (keyword + semantic) using a local embedding model,
`multilingual-e5-small`. No API keys are required; the model runs on the CPU. It is not included
in the image or in this bundle, so you download it once (about 487 MB). Without it, search falls
back to keyword matching and everything else works normally.

The files live in `specivo-data/models/` (your `SPECIVO_DATA_DIR`): `multilingual-e5-small.onnx`
and `tokenizer.json`.

### Online setup

With the stack running, download the model from inside the `api` container. It fetches a pinned
revision and checks each file's SHA-256:

```bash
docker compose exec api python -m specivo.cli.download_model    # or: make download-model
```

No restart is needed. Then index the content you already have:

```bash
docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings    # or: make backfill-embeddings
```

It reports how many items it chunked and how many chunks it embedded. If the model files are
missing it still writes the keyword-search chunks and says that semantic search stays off. After
that, new and edited content is indexed as it is saved; the `celery-embeddings` container adds the
embeddings a few seconds later, using one copy of the model in memory.

### Air-gapped / offline setup

On a machine with internet, run `bash scripts/download-model.sh ./models` (from this bundle; needs
`curl` and `sha256sum` or `shasum`). Copy the `models` folder to `specivo-data/models/` on the
target machine and run the backfill command.

### Without the embedding model

Search still works — semantic and hybrid modes give keyword results (PostgreSQL full-text search).

Full details: https://specivo.io/docs/specivo/install/semantic-search/

## Next steps

- See [docs/deployment.md](deployment.md) for full configuration reference
- Change the port: edit `SPECIVO_PORT` in `.env`
- Enable email: set `SMTP_*` variables in `.env`
