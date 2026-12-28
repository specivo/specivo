---
description: How Specivo's semantic search works and how to run it — what embeddings are for, the default multilingual-e5-small model, installing and backfilling it, offline setup, changing the model, and troubleshooting.
---

# Semantic search and embeddings

Specivo has two ways to find things. **Keyword search** matches words. **Semantic search** matches
meaning, and it needs an *embedding model* running on your server. This page explains what that
model does, how to switch it on, how to keep it working, and what to do when it does not.

Everything here is optional. Without an embedding model, Specivo works as usual and keyword search
keeps finding things by their words.

## What embeddings are for

An embedding is a list of numbers (384 of them, for the default model) that stands for the meaning
of a piece of text. Texts that mean similar things get similar numbers, even if they share no words.
Specivo stores one for each *chunk* of content and compares your search words against them.

Embeddings are used for **search, and only for search**. Nothing else in Specivo, such as
notifications, "related issues" or the board, uses them.

### Keyword, semantic and hybrid

| Mode | How it finds things | Good for | Needs a model |
|---|---|---|---|
| **Keyword** | PostgreSQL full-text search: your words, reduced to their stems in the project's search language | Exact names, error messages, ids | No |
| **Semantic** | Closeness of meaning to your words | "auth flow" finding an issue about the "login sequence" | Yes |
| **Hybrid** | Runs both and merges the two rankings, so a result both agree on rises to the top | Everything; the default for people | Yes, for the semantic half |

Issue keys such as `ACME-42` are matched directly and put first in every mode, with or without a
model.

Keyword search counts matches up to 1,000 of each kind (issues, wiki pages, comments, files,
decisions). Past that, the result count and the filter tabs show **1000+**, the REST API returns
`total_count: 1000` with `total_is_lower_bound: true`, and MCP says `1000+ total`. When a word
matches more than about 1,200 items of one kind, only the newest of them are ranked: add a second
word or narrow to a project to reach older ones.

Where each mode is offered:

- The **web search page** offers *Hybrid* (the default) and *Keyword*, to people without an account
  too, over the public projects they may read. Embedding a query costs CPU, so searches are limited
  per client address instead; see [Search rate limits](configuration.md#search-rate-limits).
- The **REST API** (`GET /api/v1/search/`) takes `mode=keyword` (the default), `semantic` or `hybrid`.
- **AI agents** over MCP use `hybrid` unless they ask for another mode. See
  [What agents can do](../ai-agents/capabilities.md).

### What you lose without a model

Nothing breaks and nothing errors. Hybrid search quietly becomes keyword search, and semantic search
returns only the issues whose key you typed. People still find work by its words, but not by its
meaning: a search for "auth flow" will not surface the issue titled "login sequence".

### What gets indexed

Content is cut into chunks, and each chunk gets an embedding:

| Content | Chunks |
|---|---|
| Issues | One chunk: the subject followed by the description |
| Wiki pages | One chunk per section (split at `#`, `##` and `###` headings, code blocks kept whole), each with the page title in front. Tiny sections are merged and sections over about 1,500 characters are split |
| Comments | One chunk per comment, if it has at least `SEARCH_MIN_COMMENT_LENGTH` characters (default 20). Comments written through an API key or by a service account are skipped by default |
| Attachments | One chunk of the filename and description, plus the extracted text and AI description when an attachment carries them |
| Meetings and chats | One chunk per turn: consecutive passages of one speaker, up to about 1,500 characters; in a chat a pause of more than five minutes ends the turn. Texts of a message's attachments are included |

The model reads at most 512 tokens of a chunk (roughly the first 2,000 characters); the rest of a
long chunk does not influence its embedding.

Related settings, all in `.env`:

| Variable | Default | Effect |
|---|---|---|
| `SEARCH_INDEX_COMMENTS` | `true` | `false` stops comments from being indexed |
| `SEARCH_MIN_COMMENT_LENGTH` | `20` | Shorter comments are not indexed |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | `true` | Comments made through an API key or by a service account are not indexed |
| `CONVERSATION_EMBEDDINGS` | `recent` | Which chunks of meetings and chats get an embedding: `recent` for the last 12 months, `all`, or `off` for none. Keyword search covers all of them in any case |

The chunks of meetings and chats and their embeddings are kept apart from the others, in monthly
partitions. When a passage is edited, redacted or deleted, its chunk and every embedding of it are
replaced or removed in the same step, not by a later task.

### Vector index

Embeddings are stored in PostgreSQL with pgvector, as half-precision vectors (`halfvec`, half the
size of full precision, with no noticeable effect on ranking). Each embedding model has its own
partition of the embeddings table and its own **HNSW index**, so semantic and hybrid search find the
nearest chunks without comparing the query with every stored embedding. A model of any size up to
4,000 numbers is indexed, and two models never share an index. Deleting a model drops its
partition, and with it all of its vectors, at once (see [Changing the model](#changing-the-model)).

Each embedding also carries its project, so search reads candidates only from the projects the
reader can read something in:

- When those projects hold at most 50,000 embedded chunks, search compares the query with every
  one of them. At that size this is fast, and it finds every match.
- Otherwise it reads the nearest chunks of those projects from the index: pgvector skips other
  projects' vectors while it walks the index, so a project-scoped search, or one by someone who sees
  a few projects of a large instance, costs about as much as an administrator's.
- An administrator searching every project reads the index without a project condition.

Search then removes what the reader may not see in those projects: private issues and notes,
pages in the trash, modules that are off. Every hit is checked against the issue, comment or page
as it is now, so an item that just moved to another project never shows up in its old one. When
too few of the candidates are visible, search reads a wider set from the index, up to 10,000
chunks. If that is still not enough, which happens when a filter, a scope or a tag keeps few of the
candidates (a status filter, comments only, someone who sees only their own issues), search compares
the query once with every chunk that can still match, so the pages and the total agree:

- when the search has a filter of its own (an issue filter such as status, tracker or assignee, a
  tag, a scope such as comments only), the chunks of the items that filter leaves: the issues of
  that status, all the comments;
- otherwise every chunk of the reader's projects (for an administrator's search of every project:
  the whole model).

It does that only while there are at most 200,000 of those chunks. Past that, the comparison would
cost more the more content the instance has, so search returns what the widest index read found
instead. A filter that leaves at most 50,000 chunks skips the index altogether: search compares the
query with each of them from the start. So a selective filter, such as a status few issues have,
finds the true nearest matches and their exact number however large the instance is. A filter on
issues does not narrow the other kinds of results in an "all" search (wiki pages, comments,
attachments): those still count toward the chunks. Counting the chunks a filter leaves runs under
the same time limit as the search; a count that takes longer is treated as too many, so the search
reads the index, and its total is a lower bound.

#### The total of a semantic search

Search never counts the matches by comparing the query with every embedding of a large instance.
The total comes from the same reads as the results:

- When search compared the query with every chunk of the reader's projects (few chunks, or the
  last comparison above), the total is exact.
- When it read the index, the total is the number of visible matches among the chunks it read. It
  is exact when that read reached every chunk that could match: the last chunks read were already
  clearly below the [minimum similarity](#minimum-similarity) (by 0.02: the index returns its chunks
  only roughly in order, so a read that ends just under it may have missed one or two), or the
  index holds fewer chunks than were asked for. Otherwise there may be more matches further away. If the first page filled up from a
  narrower read, search reads the widest set (10,000 chunks) once more to count, so the total is
  either exact or as large as that set allows.
- When there may be more, the total is a **lower bound**: `total_is_lower_bound` is true in the REST
  response, and the search page and the MCP `search` tool show it as, for example, `120+`. Paging
  goes on as long as there are results.

The total is also a lower bound when the last exact comparison or the count runs out of time: every
semantic search statement runs under the same time limit as keyword search.

Hybrid search counts the results of its fused lists, each of up to 100 keyword and 100 semantic
hits. Its total is a lower bound when either list was full, or when its semantic side stopped short
as described above; the search page then shows the counts per kind (issues, wiki pages, comments)
with a `+` as well, since they count the same lists.

A filtered index scan visits more index entries than an unfiltered one before it has its candidates:
up to 640,000 for a reader whose projects are a small share of a large instance. pgvector also ends a
scan when its memory reaches `work_mem` times `hnsw.scan_mem_multiplier`; search raises that
multiplier for its own transaction so the entry limit is what ends the scan, at about 150 MB
for the widest scan. Such a scan takes a few seconds.

The index needs pgvector **0.8 or later**, for its iterative index scans; the bundled database image
has it. On an older pgvector, search compares every embedding and logs a warning once per process.

| Variable | Default | Effect |
|---|---|---|
| `SEARCH_HNSW_EF_SEARCH` | `100` | Candidates pgvector keeps per index scan (`hnsw.ef_search`). Higher finds the true nearest chunks more reliably, at some speed |
| `SEARCH_SEMANTIC_OVERFETCH` | `4` | Nearest chunks read per wanted result before invisible ones are removed. Raise it if many readers see only part of their projects (their own issues, no private ones) |

Index lookups are approximate: on a large instance a close match can rank a place or two
differently than an exact comparison would. Raising `SEARCH_HNSW_EF_SEARCH` narrows that.

#### Building the index

A model's index is built once over the vectors already stored: when the first backfill of a model
creates its storage, or when a lost index is rebuilt. Two settings govern that build:

| Variable | Default | Effect |
|---|---|---|
| `VECTOR_INDEX_BUILD_MEMORY` | `256MB` | Memory of the build (`maintenance_work_mem`, for example `1GB`, at least `64MB`). An index whose graph fits builds several times faster. In our test, a `1GB` build held the graph of about 740,000 384-number vectors, so one million need about 1.4 GB |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | `0` | Extra processes the build may use (`max_parallel_maintenance_workers`, up to `64`, still limited by the server's `max_parallel_workers`). `0` builds in one process |

A parallel build keeps its graph in shared memory of about the build memory, in the database
container's `/dev/shm`. Docker gives a container 64 MB there by default, which is why the defaults
build without workers. The bundled `db` service sets `shm_size` from `DB_SHM_SIZE` (default `1g`);
before you turn workers on, make it larger than `VECTOR_INDEX_BUILD_MEMORY`, and make sure the
database container has that memory to spare. A parallel build whose memory does not fit in
`/dev/shm` fails, and the backfill that started it fails with it. The settings are read by the `api` container (the seed)
and by the workers (the backfill). With your own database, size `/dev/shm` on that server.

Searches read the planner statistics of the embeddings table as a whole. PostgreSQL's autovacuum
keeps the statistics of each model's partition but never of the table they belong to, so a worker
task analyzes it once a day (`analyze-vector-tables`, at 04:00 UTC), the seed does it at start when
it was never done, and the backfill after each run.

### Minimum similarity

Every query has nearest chunks, even one that has nothing to do with your content. So semantic
search only counts a chunk as a hit when its similarity to the query reaches a minimum. Chunks
below it are left out of the results and out of the result count, and a query with no real match
shows the normal "no results" page.

Similarity is the cosine similarity of the two embeddings, from -1 to 1; it is also the `score` the
REST API returns for each result in `semantic` mode. How high related and unrelated texts score
depends on the model, so the minimum comes from the model unless you set one:

| Model | Default minimum |
|---|---|
| `multilingual-e5-small` and the rest of the E5 family | `0.82` |
| Any other model | None: every nearest chunk counts |

The E5 models score every pair of texts high, between about 0.7 and 0.9. Measured on issue and wiki
text, a search for something a chunk actually describes scored 0.81 to 0.89 (0.87 typically), and
searches unrelated to the content (a recipe, sports, random letters, or a lone word like "trash")
reached at most 0.81. The default sits just above that.

In **hybrid** search the minimum applies to the semantic half only. Every keyword match stays; a
result found by meaning alone needs to reach the minimum.

| Variable | Default | Effect |
|---|---|---|
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | unset (the model's default) | The minimum cosine similarity, from `-1` to `1`. Lower it if semantic search misses loosely worded matches, raise it if unrelated results still appear. `-1` turns the cut-off off |

To tune it for your content, set it to `-1` for a moment and restart the `api` container. Then
search through the REST API (`GET /api/v1/search/?q=...&mode=semantic`) for a few things you know
are there and a few that should find nothing, and compare the `score` of the top results. Set the
variable between the two groups and restart again.

## The default model

| | |
|---|---|
| Name | `multilingual-e5-small` (from the `intfloat/multilingual-e5-small` repository on Hugging Face, MIT license), pinned to revision `fd1525a9fd15` |
| Format | ONNX, run on the CPU with ONNX Runtime. No GPU, no external service, no API key |
| Size | About 487 MB to download: the model file is about 470 MB, the tokenizer about 17 MB |
| Vector size | 384 numbers per chunk |
| Languages | About 100 |
| Similarity | Cosine, on length-normalized vectors |

The model is a text-in, numbers-out network. Specivo adds the `passage: ` and `query: ` prefixes that
this model family expects, to content and to search text respectively. You do not need to do that.

### Where it lives

The model is **not** inside the Docker image, **not** in the release bundle and **not** downloaded on
first use. You put its files in a `models` folder inside your data directory:

```
<SPECIVO_DATA_DIR>/models/multilingual-e5-small.onnx
<SPECIVO_DATA_DIR>/models/tokenizer.json
```

`SPECIVO_DATA_DIR` defaults to `./specivo-data`, which Docker Compose mounts at `/app/data` in the
`api`, `celery-worker` and `celery-embeddings` containers, so the files are found at
`/app/data/models/`. They are also covered by your normal [backup](backup-restore.md) of the data
directory.

Those two files are all Specivo reads, and all the download command fetches.

**There is no on/off setting.** The files being present is the switch. Specivo looks for them each
time it needs an embedding, so you do not have to restart after adding them. A fresh install already
has the model registered in the database (the entrypoint does this), so adding the files is all it
takes.

### CPU and memory

- The model is loaded into memory the first time it is used by a process, and it stays there. Budget
  at least the size of the model file for each process that embeds. That is only the
  `celery-embeddings` container: it embeds content, and it embeds search queries for the `api` too
  (see [Where search queries are embedded](configuration.md#query-embedding)), so the `api` never
  loads the model. Embedding jobs go to a queue of their own (`embeddings`) that only
  `celery-embeddings` reads, and it runs **one process** by default, so it keeps one copy of the
  model in memory however many cores you have. The general `celery-worker` never loads the model.
  Measure on your host; a small team fits the 2 CPU / 2 to 4 GB guidance in the [overview](index.md).
- To embed faster on a big host, set `EMBEDDING_WORKER_CONCURRENCY` in `.env` (default `1`); each
  extra process costs another copy of the model. To run embedding in the general worker instead of
  a separate container, set `EMBEDDING_QUEUE=celery` and stop `celery-embeddings`. Restart the stack
  after changing either.
- Inference uses **2 CPU threads** by default. Set `EMBEDDING_ONNX_THREADS` in `.env` to change that:
  a higher number makes indexing faster and uses more CPU, and `0` lets the model use every core.
  Restart the stack afterwards.
- Embedding a search query is a single short text, which is cheap: tens of milliseconds, plus about
  a millisecond for the round trip to the worker. Indexing a large instance is the heavy part (see
  [Index existing content](#index-existing-content)). While `celery-embeddings` is stopped, hybrid
  search behaves like keyword search.

## Turn it on

1. **Download the model** into the data directory, from inside the running `api` container:

    ```bash
    docker compose exec api python -m specivo.cli.download_model
    ```

    `make download-model` runs the same command, from a checkout or from the release bundle. It
    needs the `api` container to reach `huggingface.co` (set `HTTPS_PROXY` for the container if you
    use a proxy) and writes to `/app/data/models`, which is `<SPECIVO_DATA_DIR>/models` on the host.
    Each file comes from a pinned revision and is checked against its SHA-256 before it replaces
    anything; a file that fails the check is discarded and the command exits with an error. Files
    already present with the right checksum are skipped, so it is safe to run again. `--force`
    downloads them anyway. When the host is offline, the command stops with the list of files, their
    URLs and checksums.

    `scripts/download-model.sh` (in the repository and the release bundle) does the same on a host
    without Docker, for example to prepare the files for an air-gapped server:
    `bash scripts/download-model.sh /path/to/models`. It needs `curl` and `sha256sum` or `shasum`.

2. **Index the content you already have** (below). New content is picked up as described under
   [How content is indexed](#how-content-is-indexed).

3. **Check that it works** (below).

For a host without internet, download on a connected machine and copy the `models` folder across, as
described in [Air-gapped install](air-gapped.md#semantic-search-offline).

## How content is indexed

Indexing happens in two steps, and only the second needs the model.

1. **Chunks, at once.** When an issue, wiki page, comment or attachment is created, edited or
   deleted, its chunks are written, replaced or removed in the same database transaction as the
   change. Keyword search reads them straight away. This needs no model and no worker, and it is
   cheap enough not to slow saving down.
2. **Embeddings, a few seconds later.** After the change is saved, Specivo queues a job for the
   `celery-embeddings` worker, which embeds the new chunks. Semantic and hybrid search find the content once
   that job has run, usually within seconds. Quick edits in a row are usually embedded once, from
   the latest text.

An edit rewrites only the chunks whose text changed. Editing one section of a long wiki page
replaces that section's chunk and embeds it again; the other chunks keep their embeddings, even
when a new section above them moved them down the page (they only get their new position). Saving
without a change writes nothing. Two exceptions rewrite every chunk of a page: renaming it (each chunk starts with
the title), and an edit that changes how small sections are merged into chunks (see the table
above), which can shift the sections after it into other chunks.

This covers every way content changes: the web UI, the REST API, agents over MCP, recurring issues,
moving an issue to another project (its chunks, comments and attachments move with it) and commit
messages that reference an issue. An import indexes everything it brought in at the end of the run.

| Event | Keyword search | Semantic search |
|---|---|---|
| An issue, wiki page, comment or attachment is created or edited | Immediately | Once the worker has embedded it |
| One is deleted, or a wiki page is moved to the trash | Gone immediately | Gone immediately |
| A wiki page is restored from the trash | Immediately | Once the worker has embedded it |
| A comment is made private | Hidden from people who cannot see private notes immediately | Same |

Things to know:

- **The `celery-embeddings` worker must be running for semantic indexing.** The standard Compose
  file starts it. Without it, keyword search still finds everything, but new and edited content
  waits for the worker (or the backfill below) before semantic search finds it. The queued jobs are
  kept in Valkey and run when the worker comes back.
- **Without the model files nothing is queued.** Chunks are still written, so keyword search is
  complete. When you add the files later, run the backfill once to embed what was written in the
  meantime. The embedding worker logs at startup whether semantic indexing is on.
- If Valkey cannot be reached when a change is saved, the change is still saved and keyword-searchable;
  the `api` logs a warning, and the backfill embeds the content later.
- Indexing problems are logged at warning level, with the kind of content and its id. They never make
  the save itself fail.
- The comment settings above are applied as comments are written and edited. Changing them later
  affects comments written or edited afterwards; run the backfill to apply them to older comments
  too.

## Index existing content

The backfill goes through every issue, wiki page, comment and attachment, brings its chunks in line
with the content and the current settings, and embeds the chunks that have no embedding yet. It
indexes every attachment, with or without a description, whether it hangs off an issue, a comment
or a wiki page. It removes the chunks of comments the comment settings now exclude, and of items
that no longer exist. It is safe to run again whenever you like: chunks whose text has not changed
keep their embeddings. Run it after you add the model files, and after you change a comment
setting. Day to day there is no need to run it, because new and edited content is indexed as it is
saved.

```bash
docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings
```

`make backfill-embeddings` runs the same command (`make backfill-embeddings ARGS=--require-model`
passes options). It runs in `celery-embeddings`, the container that holds the model; with
`EMBEDDING_QUEUE=celery`, add `EMBED_SERVICE=celery-worker`. It runs in the foreground, prints progress, and ends with what it did:

```
Chunked 1840 sources into 2312 chunks; removed 3 stale sources.
Embedded 2312 chunks with multilingual-e5-small; 2312 of 2312 chunks now have an embedding.
```

Work is saved in small batches, so stopping it with Ctrl+C loses very little, and you can start it
again. The time it takes grows with the number of chunks and your CPU. Run a large first backfill
when the server is quiet, and raise `EMBEDDING_ONNX_THREADS` for the duration if you have cores to
spare.

| Option | Effect |
|---|---|
| `--require-model` | Stop with exit status 2, without doing anything, when no model can run. Useful in scripts that expect semantic search to be on |

The exit status is 0 when the run succeeded, with or without a model, and 1 when some items could
not be indexed (the log names each one).

!!! note "Without the model it writes keyword chunks only"
    If the model files are missing, the backfill still writes every chunk, which is all keyword
    search needs, and embeds nothing. It says so at the end with a warning: *Only keyword-search
    chunks were written; 0 chunks were embedded and semantic search stays off.* Add the files and
    run it again for semantic search.

An administrator can also start a backfill for one registered model in the background with
`POST /api/v1/admin/embedding-models/{id}/backfill/`. It runs on the `celery-embeddings` worker and
embeds the chunks that have none for that model. It does not rebuild chunk text (that is kept current
as content is saved, and the command above rebuilds it). It answers `409` when the model cannot run
here, for example because its files are missing or changed, when a backfill of that model is
already running, and for a retired model or one being dropped. It needs an administrator account; there is no button for it in the web UI.

The background backfill commits every 256 chunks. If it stops part-way, starting it again resumes
after the last committed batch; `?restart=true` starts from the first chunk. Follow it at
`GET /api/v1/admin/embedding-models/{id}/backfill/status/`: see
[Long-running maintenance jobs](configuration.md#maintenance-jobs).

## Check that it works

1. **Are the files there?**

    ```bash
    docker compose exec api ls -l /app/data/models
    ```

    You should see `multilingual-e5-small.onnx` and `tokenizer.json`.

2. **Does the log agree?** The embedding worker says at startup whether semantic indexing is on,
   and each process logs the line below when it first loads the model. When the model is missing,
   the `api` logs a warning each time it needs to embed a search query.

    ```bash
    docker compose logs celery-embeddings api | grep -iE "semantic indexing|embedding model|ONNX model"
    ```

    ```
    Semantic indexing is on: embedding with multilingual-e5-small
    Loaded ONNX model multilingual-e5-small from /app/data/models/multilingual-e5-small.onnx (threads=2)
    Local embedding model 'multilingual-e5-small' is not available (missing ONNX/tokenizer files)
    ```

3. **Is anything indexed?** Compare chunks with embeddings. Once the worker has caught up they should
   be close to equal.

    ```bash
    docker compose exec db psql -U specivo specivo -c \
      "SELECT (SELECT count(*) FROM search_chunks) AS chunks,
              (SELECT count(*) FROM chunk_embeddings) AS embeddings;"
    ```

    (Use your `POSTGRES_USER` and `POSTGRES_DB` if you changed them.) Many chunks and zero
    embeddings means the chunks were built while the model files were missing, or the
    `celery-embeddings` worker is not running. Check the worker, add the files, and run the backfill
    again.

4. **Does a meaning-based search work?** Search for a paraphrase of something you know is in an
   issue, using an [API key](../ai-agents/api-keys.md):

    ```bash
    curl -H "Authorization: Bearer spv_your_api_key_here" \
      "https://your-specivo-host/api/v1/search/?q=sign-in+flow&mode=semantic"
    ```

    Results that do not contain your words mean semantic search is working.

## Changing the model

Search uses one model at a time: the **active** one, marked as default. To move to another model,
you build the new one next to it while search carries on with the old one, check it, and switch in
one step. The old model is kept for a grace period, so you can switch back.

**Only local ONNX models can be registered.** Hosted embedding providers and bring-your-own-key
(BYOK) setups are not available. The bundled model, `multilingual-e5-small`, is registered by the
seed command on a fresh install; any other model is yours to download and register.

### States

| State | Search | New content | Meaning |
|---|---|---|---|
| `building` | not used | embedded by it too | Being filled; at most one model is building at a time |
| `active` | used (the default) | embedded | The model search ranks with |
| `retired` | not used | not embedded | Replaced; kept `EMBEDDING_RETIRED_DROP_AFTER_DAYS` days, then dropped |

Each model stores a fingerprint of its files (a SHA-256 over the ONNX and `tokenizer.json`). If the
files under a registered model change, for example a different download put over them, Specivo
refuses to embed with it (`embedding_model_files_changed`, logged once a minute) rather than mix
vectors of two models, and keeps the vectors already stored. Put the original files back, or
register the new files as a new model.

### Replace the model

Run the steps in the `celery-embeddings` container, where the model files are, with
`python -m specivo.cli.embedding_models` (`make embedding-models ARGS='...'` runs the same). The
administrator REST API under `/api/v1/admin/embedding-models/` has the same steps; both need an
administrator, there is no screen for them, and each change is in the
[audit log](audit-log.md#embedding-models).

1. **Put the files in place.** Each model has its own folder:
   `data/models/<model-name>/<model-name>.onnx` and `data/models/<model-name>/tokenizer.json`.
2. **Register it.** It starts as `building`, with its fingerprint and empty storage; its vector
   index is built later, once it is full.

    ```bash
    python -m specivo.cli.embedding_models register e5-base --model-name multilingual-e5-base --dimensions 768
    ```

    API: `POST /api/v1/admin/embedding-models/` with `name`, `model_name`, `dimensions` (and
    optional `passage_prefix`, `query_prefix`). It is refused when a model is already building, when
    the name is taken, when the files are missing, and when the same files are already registered.
3. **Fill it.** From now on, new and edited content is embedded by both models. The backfill embeds
   everything older, then builds the new model's vector indexes without locking the tables, and
   analyses them. It resumes where it stopped if interrupted.

    ```bash
    python -m specivo.cli.embedding_models backfill <id>
    ```

    API: `POST /api/v1/admin/embedding-models/{id}/backfill/` runs it on the worker; follow it at
    `GET .../backfill/status/`.
4. **Check it.** `check <id>` (API `GET .../{id}/check/`) says whether it may be activated, and lists
   what is missing otherwise: `chunks_missing` (with how many chunks still lack a vector),
   `index_missing`, `files_missing`, `files_changed`, `dropping`, `not_building`.
5. **Activate it.** `activate <id>` (API `POST .../{id}/activate/`) is refused until the check
   passes. In one transaction it makes the new model the active one and retires the old one, so
   every search after it ranks with the new model only, never with a mix. Dismissed and accepted
   link suggestions are carried over; new suggestions are computed with the new model in the
   background.

To go back during the grace period, `rebuild <old id>` makes the retired model `building` again
and drops its vector indexes; run its backfill (it embeds only the content written since the switch,
then refreshes its document vectors and builds the indexes again) and activate it. A model the
0.20.0 upgrade retired has no fingerprint and cannot be rebuilt (`embedding_model_unfingerprinted`):
register its files as a new model instead.

### Dropping a model

A retired model is dropped automatically once `EMBEDDING_RETIRED_DROP_AFTER_DAYS` (default `7`)
have passed since it was retired; `0` turns the automatic drop off. To drop one sooner, or a model
being built that you no longer want: `drop <id>`, or `DELETE /api/v1/admin/embedding-models/{id}/`,
which answers `202`. The active model cannot be dropped (`409`), nor one being backfilled.

- A worker task detaches the model's partitions without locking the embeddings table, so searches
  and indexing carry on, then drops them with their vectors and index and deletes the model.
  Follow it at `GET /api/v1/admin/embedding-models/{id}/drop/status/` (`job.state` is `done` once
  the model is gone); the model list shows `dropping: true` until then, a backfill of it is refused,
  and the seed leaves it alone. When the tables are busy the task tries again later, with growing
  pauses (from 30 seconds up to 30 minutes, for about three and a half hours); a detach that was
  interrupted is finished by the next try, and so is another model's interrupted detach, since
  PostgreSQL detaches one partition of a table at a time. If it still fails (`job.state` is
  `failed`), send the `DELETE` again. The task is given back to the queue if its worker dies; if it
  is lost anyway (the queue was flushed), the status shows `stale: true` once it has not moved for
  45 minutes, and another `DELETE` starts it again. The vectors of the other models are not touched.
- The end of each detach, and the drop after it, lock the search chunks and the models table
  against writes for a moment: PostgreSQL moves the foreign keys of the detached table. A detach
  waits for content being saved at that moment, at most 3 seconds, and saving content waits
  behind it as long: a save can take up to 3 seconds longer, once per try. A detach that cannot
  get the lock in time leaves the partition half-detached, and the next try finishes it.
- If someone makes a model the default by hand while it is being dropped, its row is kept, it gets
  empty storage again, and the job fails with `embedding_model_made_default`: run a
  [backfill](#index-existing-content) of it.
- Vectors from different models cannot be compared, so each model has its own
  [vector index](#vector-index), whatever its size, and search never mixes two models.

## Troubleshooting

**Semantic or hybrid search finds nothing beyond keyword results.**
Work down the list in [Check that it works](#check-that-it-works): the files in
`/app/data/models`, the log line, and the chunks and embeddings counts. The usual causes are no
model files, files in the wrong folder (it must be the `models` folder *inside* the folder mounted
as `/app/data`, and `SPECIVO_DATA_DIR` in `.env` must point at the same place for all containers), a
stopped `celery-embeddings` worker, or a backfill that has not run since the files were added.
If those are fine, the semantic matches may score below the [minimum similarity](#minimum-similarity):
check their `score` in the REST API and lower `SEARCH_SEMANTIC_MIN_SIMILARITY` if needed.

**Semantic search returns results that have nothing to do with the query.**
Results below the [minimum similarity](#minimum-similarity) are left out, but a short or very
generic query can still reach it. Raise `SEARCH_SEMANTIC_MIN_SIMILARITY` a little (for example to
`0.84`) and restart the `api` container.

**A result I know exists is missing, or looks out of date.**
In keyword mode, check that you can open the item: search only shows what you are allowed to see,
and comments shorter than `SEARCH_MIN_COMMENT_LENGTH` or written by a bot are not indexed. In
semantic mode, the `celery-embeddings` worker may not have embedded the latest text yet; check that
it is running and look for warnings in its log. Content from before 0.9.0 that was never backfilled may lack
embeddings; run the backfill. See [How content is indexed](#how-content-is-indexed).

**The model download fails.**
*Cannot reach huggingface.co* means the `api` container has no route to Hugging Face. Behind a
proxy, set `HTTPS_PROXY` for the container; behind a firewall, allow that host; otherwise download on
another machine with `scripts/download-model.sh` and copy the files over (see
[Air-gapped install](air-gapped.md#semantic-search-offline)). The error lists both files with their
URLs and checksums. *Checksum mismatch* means the file that arrived is not the pinned one, for
example because a proxy altered it; it was discarded and nothing was replaced. A failed download
leaves no partial file, and running the command again skips the files that are already complete.

**Indexing is slow.**
Embedding runs on the CPU, 32 chunks per model call. Raise `EMBEDDING_ONNX_THREADS` while you backfill, and
give the `api` and `celery-embeddings` containers more cores, or raise
`EMBEDDING_WORKER_CONCURRENCY` if you have memory for another copy of the model. Saving is not slowed down: content is
embedded by the worker after it is saved, so a burst of changes only means semantic search catches up
a little later.

**Searching is slow on a large instance.**
Semantic search reads the nearest chunks from the [vector index](#vector-index), so its cost grows
slowly with the number of chunks. Check that each model's index exists and is valid:

    docker compose exec db psql -U specivo -d specivo -c \
      "SELECT m.name, x.indisvalid FROM embedding_models m
         LEFT JOIN pg_index x ON x.indexrelid = to_regclass('ix_chunk_embeddings_m' || m.id || '_hnsw')"

`t` is what you want. An empty `indisvalid` means the index is missing: start a
[backfill](#index-existing-content), which builds it (content saves wait while it does). `f` means it is broken; rebuild it without blocking search with
`REINDEX INDEX CONCURRENTLY ix_chunk_embeddings_m<id>_hnsw` in the same `psql`. Check the pgvector
version too (`SELECT extversion FROM pg_extension WHERE extname = 'vector'`): before 0.8 the index
is not used. Check that the embeddings carry their project index too (`\d chunk_embeddings` lists
`ix_chunk_embeddings_project_id`); without it a reader with few chunks is slow. With the indexes in
place, a reader who sees only part of their projects (their own issues, say) is the slow case,
because search widens its candidate set until it has enough results they may see; a higher
`SEARCH_SEMANTIC_OVERFETCH` gets there in fewer steps. Hybrid search also runs a keyword search,
which is often the larger part of its time.

**The `celery-embeddings` container uses a lot of memory.**
The model is loaded into each process the first time it embeds something and stays loaded. This is
expected: the model file alone is about 470 MB. `celery-embeddings` runs one process by default; if
you raised `EMBEDDING_WORKER_CONCURRENCY`, lower it. If memory is still tight, give the container
more, or leave the model files out and use keyword search. The general `celery-worker` does not load
the model; if it does, check that `EMBEDDING_QUEUE` is not set to `celery`. The `api` does not load
it either unless `SEARCH_QUERY_EMBEDDER=local` is set. The backfill command runs in
`celery-embeddings` for the same reason; run it there, not in `api`.

**Hybrid search finds only keyword matches, and the `api` log says the embeddings worker did not answer.**
The `api` asks `celery-embeddings` for each new query's vector. `No embeddings worker answers ...`
means none is running: check `docker compose ps celery-embeddings` and its log. `... did not answer
a search query embedding within ...` means it is running but was too slow: right after a start it
is still loading the model (the log says `Answering search query embeddings for the API` when it is
ready), or it is busy on a host with few cores. Raise `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` if it
happens often. `... gave no vector for a search query (...)` names the reason: `unavailable` (the
model's files are missing in that container), `other_model` (the `api` and the worker see different
models; restart both after changing the model). When the `api` and the worker have different
`SECRET_KEY`s, the `api` log shows the timeout message above and the worker log shows `Dropped a
query embedding request this worker cannot read`: give both the same `SECRET_KEY`. The worker logs `Not answering search query embeddings yet: ...` while it cannot embed. See [Where search queries are embedded](configuration.md#query-embedding).

## Link suggestions without an embedding model

Under **Project settings → General**, set **Link suggestion method** to **Automatic** to use stored vectors from the
active default model when the project has them. Otherwise, Specivo finds issues and wiki pages with similar wording
using the project's full-text search language. You can also select **Similar wording**, **Similar meaning**, or **Off**.
The **Keyword similarity threshold** defaults to 0.25. Raising it gives fewer suggestions. The nightly sweep refreshes
the project’s suggestions, and indexing updates suggestions for changed issues and pages.

Over the REST API (`PATCH /api/v1/projects/<KEY>/`) the same settings are `similar_links_method`
(`auto`, `keyword`, `embedding` or `off`), `similar_links_keyword_threshold` (0.05 to 0.9) and, for
**Suggest links to other projects**, `similar_links_cross_project` (`true` or `false`).

Cross-project semantic suggestions compare each item's vector after subtracting the mean vector
of its own project. A match must reach the higher of the two projects’ thresholds. See
[Suggestions across projects](../wiki/history-linking.md#suggestions-across-projects) for the opt-in settings.
