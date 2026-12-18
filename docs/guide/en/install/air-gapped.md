---
description: Install Specivo on a host with no internet — pull and save the images on a connected machine, transfer them, load them, and run docker compose up.
---

# Air-gapped install

You can run Specivo on a host with no outbound internet. The idea is simple: do the downloading on a
connected machine, carry everything across, and load it on the offline host. At runtime Specivo
needs no internet at all.

## What you need to transfer

Two things move from the connected machine to the offline host:

1. The **container images**, saved as a single tar file.
2. The **cloned repo**, which contains `docker-compose.yml`, the nginx config, and `.env.example`.

## 1. On a connected machine — pull and save the images

Pull the four images Specivo uses. Pin `specivo/specivo` to the release you intend to run instead of
`latest`, so the offline host gets a known version.

```bash
TAG=0.1.10   # the Specivo release you want

docker pull specivo/specivo:$TAG        # or ghcr.io/specivo/specivo:$TAG, the same image
docker pull pgvector/pgvector:pg19
docker pull valkey/valkey:9-alpine
docker pull nginx:1-alpine
```

If you run PostgreSQL 18 (`SPECIVO_PG_IMAGE=pgvector/pgvector:pg18`, see
[PostgreSQL version](configuration.md#postgresql-version)), pull and save that image instead of
`pg19`.

Save them all into one archive:

```bash
docker save \
  specivo/specivo:$TAG \
  pgvector/pgvector:pg19 \
  valkey/valkey:9-alpine \
  nginx:1-alpine \
  -o images.tar
```

Also clone the repo so you have the compose file and nginx config to carry over:

```bash
git clone https://github.com/specivo/specivo.git
```

## 2. Transfer to the offline host

Copy both `images.tar` and the cloned `specivo/` directory to the offline host by whatever means you
use to cross the air gap (removable media, an internal file share, and so on).

## 3. On the offline host — load and start

```bash
docker load -i images.tar
```

In the repo directory, create `.env` with its secrets as in [Docker install](docker.md) (a
`SECRET_KEY`, a `POSTGRES_PASSWORD` and a `VALKEY_PASSWORD`; Compose will not start without them),
and pin the version you transferred so Compose uses your local image instead of trying to pull:

```bash
# .env
SPECIVO_VERSION=0.1.10
```

Then bring the stack up:

```bash
docker compose up -d
```

Create the first admin user and sign in exactly as on a normal install:

```bash
docker compose exec api python -m specivo.cli.admin create \
  --login admin --email you@example.com --password 'choose-a-strong-one'
```

Open `http://your-specivo-host:9933` and sign in.

!!! note "Migrations still run automatically"
    The entrypoint applies migrations and seeds defaults from inside the loaded image. There is
    nothing to download for this step.

## Semantic search offline

The embedding model is not in the Docker image or the release bundle; it is a separate download of
about 487 MB from Hugging Face. To use semantic search on an air-gapped host, fetch it on the
connected machine and copy it into `SPECIVO_DATA_DIR` on the offline host (default `./specivo-data`).

1. On the connected machine, download the model with `bash scripts/download-model.sh ./models`
   (the script is in the repository and in the release bundle; it needs `curl` and `sha256sum` or
   `shasum`). It fetches `multilingual-e5-small.onnx` and `tokenizer.json` from a pinned revision and
   checks their SHA-256. If the offline host itself reports *cannot reach huggingface.co* from
   `python -m specivo.cli.download_model`, that message lists the same files and checksums.
2. Copy the resulting `models` folder to `<SPECIVO_DATA_DIR>/models/` on the offline host, so
   that `<SPECIVO_DATA_DIR>/models/multilingual-e5-small.onnx` exists.
3. Index the content you already have:

    ```bash
    docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings
    ```

Specivo looks for the files whenever it needs them, so no restart is needed. It loads them locally and
runs the model on CPU, with no external calls.

Without the model, keyword search and the rest of Specivo work normally; only meaning-based search
is unavailable.

!!! tip "No runtime internet required"
    Once the images are loaded and the optional model is in place, Specivo needs no outbound
    internet. The only time you go online again is to fetch a newer image for an
    [upgrade](upgrading.md) — repeat the pull/save/transfer/load cycle with the new tag.

## Exchange rates offline

Money reports convert amounts with daily exchange rates. The optional daily fetch of the ECB rates
is off by default, so an offline host makes no request for them. Enter rates by hand or import a
`date,base,quote,rate` CSV file carried across with your other transfers; see
[Exchange rates](exchange-rates.md#air-gapped-installs).

## AI model prices offline

The AI model prices that value AI usage ship inside the image, as of the release date, and are
loaded without any download. Enter newer or missing prices by hand; see
[AI model prices](ai-model-prices.md).

## Concept extraction offline

[Concept extraction](../projects/index.md#concept-extraction-ai) is off by default and calls nothing
until a project has an AI provider. Point the provider at a model on your own network: any server
with an OpenAI-compatible API, such as Ollama, vLLM or LM Studio (for example
`http://ollama:11434/v1`, no API key). The project's content then never leaves the network.
