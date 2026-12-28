"""Named constants used across the application.

Single source of truth -- import from here, never duplicate values.
"""

from datetime import time

from specivo.core.i18n import gettext_lazy as _l

# Authentication
API_KEY_PREFIX = "spv_"
API_KEY_MIN_LENGTH = 20  # fast reject for obviously invalid keys (prefix + some entropy)
MCP_PENDING_CLIENT_ID = "pending-auth"  # placeholder until tool-level auth resolves real user
JWT_ALGORITHM = "HS256"
API_KEY_ENTROPY_BYTES = 32
REFRESH_TOKEN_ENTROPY_BYTES = 32
CREDENTIAL_TOKEN_ENTROPY_BYTES = 48
# Lifetime bounds of a brokered credential, in minutes. Brokered credentials are
# short-lived by design (default one hour); a day covers a long agent run, and
# longer access is issued again, so a leaked token never lives past a day.
CREDENTIAL_TTL_DEFAULT_MINUTES = 60
CREDENTIAL_TTL_MIN_MINUTES = 1
CREDENTIAL_TTL_MAX_MINUTES = 24 * 60
# Sanity bound on API keys per user, active and inactive alike. Key lists are
# not paginated and a runaway script should fail rather than add rows forever;
# authentication is an indexed hash lookup, so the count does not slow it down.
API_KEY_MAX_PER_USER = 500

# Pagination
DEFAULT_PAGE_LIMIT = 25
MAX_PAGE_LIMIT = 200

# Search
RRF_K = 60
SEARCH_SNIPPET_MAX_CHARS = 200
# Most characters of one searchable chunk (about 4 characters a token; the bundled
# model reads 512). Core content and conversations split by it alike.
SEARCH_CHUNK_MAX_CHARS = 1500
# Longest search query (characters) parsed and embedded; the rest is ignored.
# Every term of the free text must match, so a longer query finds nothing a
# shorter one would not, and parsing and embedding stay cheap whatever the
# caller sends (the model reads at most 512 tokens anyway).
MAX_QUERY_CHARS = 1000
SEARCH_HYBRID_PREFETCH_LIMIT = 100
# Deepest result offset search accepts. Each keyword-search part ranks every
# row up to the end of the requested page, so an unbounded offset would let a
# client make the database rank and sort arbitrarily many rows per request.
MAX_SEARCH_OFFSET = 1000
# Keyword search counts the matches of each result type up to this many and
# reports more as "1000+": counting every match of a common word costs as much
# as the search itself, and nobody pages that far.
SEARCH_COUNT_CAP = 1000
# The audit log (admin page and API) counts the rows of a listing up to this
# many, as keyword search does, and reports more as "1000+": an exact count
# over a large audit table costs seconds.
AUDIT_LOG_COUNT_CAP = SEARCH_COUNT_CAP
# The issue list (web, REST, MCP) counts matching issues up to this many and
# reports more as "1000+", as search and the audit log do.
ISSUE_LIST_COUNT_CAP = SEARCH_COUNT_CAP
# Deepest offset the issue list API and MCP accept; further pages use the
# keyset cursor (next_cursor), which costs the same on every page.
ISSUE_LIST_MAX_OFFSET = 1000
# Longest issue list cursor accepted. A cursor carries the last row's sort
# values (the subject when sorting by subject): a 1024-character subject of
# control characters (6 JSON bytes each) with every other sort value is about
# 8.6 KB of base64, so this leaves room.
ISSUE_LIST_CURSOR_MAX_LENGTH = 16384
# specivo_list_issues (and the version and sprint listings) sum the hours of
# every matching issue only up to this many issues; past it the hours line says
# the listing is too large to sum instead of reading every issue.
ISSUE_LIST_SUM_CAP = 5000
# Days the audit log shows when the reader gives no start of the range.
AUDIT_LOG_DEFAULT_DAYS = 7
#: Longest a keyword-search statement may run before it is cancelled (a 503 for the caller).
SEARCH_STATEMENT_TIMEOUT_MS = 15_000
# Results the MCP search tool returns at most.
MCP_SEARCH_MAX_LIMIT = 50
SEARCH_FTS_HEADLINE_OPTIONS = "MaxWords=35, MinWords=15, StartSel=<mark>, StopSel=</mark>"
# Delay before a queued embedding task runs, so a burst of edits to one source
# is embedded once, from its latest text.
SEARCH_EMBED_DEBOUNCE_SECONDS = 5
# Semantic search reads candidates from the index in widening rounds (times
# this factor) until enough of them are visible to the user, up to this many
# candidates (specivo.services.search_semantic_scan). The index scan is limited
# to the reader's projects; a reader whose projects hold at most
# SEMANTIC_EXACT_MAX_CHUNKS embedded chunks gets an exact ranking of all of
# them instead: cheap at that size, and it finds every match.
SEMANTIC_CANDIDATE_GROWTH = 4
SEMANTIC_MAX_INDEX_CANDIDATES = 10_000
SEMANTIC_EXACT_MAX_CHUNKS = 50_000
# The exact round that ends an index scan whose widest round found too few
# visible results scores every chunk of the reader's projects. It runs only
# while those hold at most this many embedded chunks; past it the search stops
# at the widest index round and reports its total as a lower bound, so its cost
# never grows with the size of the model's whole store.
SEMANTIC_EXACT_PASS_MAX_CHUNKS = 4 * SEMANTIC_EXACT_MAX_CHUNKS
# How far below the minimum similarity an index round's lowest candidate must be
# for the round to count as having seen every match (an exact total). An
# iterative scan in relaxed order returns its candidates only roughly sorted,
# so one whose lowest is just under the cut-off may still have missed a few
# above it; such a round's total stays a lower bound.
SEMANTIC_EXHAUSTED_SCORE_MARGIN = 0.02
# The most tuples a project-filtered index scan may visit (``hnsw.max_scan_tuples``),
# raised in rounds from 40,000 when a scan stops there: the reader's projects are
# a small share of the instance and the scan walks past other projects' vectors.
SEMANTIC_MAX_SCAN_TUPLES = 640_000

# Hierarchy
MAX_HIERARCHY_DEPTH = 10  # Issue nesting (parent/child issues)
MAX_PROJECT_DEPTH = 5  # Project nesting (subprojects)

# Avatar. Initials are small text, so each entry reaches 4.5:1 with the text
# colour ``readable_text_on`` picks (tests/unit/test_colour_contrast.py).
DEFAULT_AVATAR_PALETTE = [
    "#c49a3c",
    "#4F7D4E",
    "#7B68AE",
    "#E07B6C",
    "#4A90B8",
    "#D4915A",
    "#8B7FC7",
    "#3D9B8F",
    "#B65947",
    "#5F6F80",
]

# Project colors — default palette for project card borders, with the names screen readers say
# for each swatch in the project dialogs.
DEFAULT_PROJECT_COLOR_NAMES = {
    "#c49a3c": _l("Gold"),
    "#7C3AED": _l("Violet"),
    "#D97706": _l("Amber"),
    "#2563EB": _l("Blue"),
    "#E11D48": _l("Rose"),
    "#0D9488": _l("Teal"),
    "#4F46E5": _l("Indigo"),
    "#059669": _l("Emerald"),
    "#64748B": _l("Slate"),
    "#EA580C": _l("Orange"),
}
DEFAULT_PROJECT_COLORS = list(DEFAULT_PROJECT_COLOR_NAMES)


def project_color_names() -> dict[str, str]:
    """The palette's colour names in the current locale, keyed by colour."""
    return {color: str(name) for color, name in DEFAULT_PROJECT_COLOR_NAMES.items()}


# Outgoing webhooks
# Response body kept on a delivery for the log (an excerpt, in characters).
WEBHOOK_RESPONSE_MAX_BYTES = 4096
# Attempts per delivery before it is marked failed.
WEBHOOK_MAX_ATTEMPTS = 8
# Whole send-and-read budget for one attempt, on top of httpx's per-phase timeout,
# so a receiver trickling bytes cannot hold a worker and the row lock.
WEBHOOK_ATTEMPT_DEADLINE_SECONDS = 60
# Retry n waits BASE * 2**(n-1) seconds, capped at MAX, plus up to 25% jitter.
WEBHOOK_BACKOFF_BASE_SECONDS = 30
WEBHOOK_BACKOFF_MAX_SECONDS = 3600
# A queued delivery is left to its task for this long before the sweeper queues it again.
WEBHOOK_LEASE_SECONDS = 300
# How often the sweeper looks for due pending deliveries, and how many it queues per run.
WEBHOOK_SWEEP_INTERVAL_SECONDS = 60
WEBHOOK_SWEEP_BATCH = 200
# How long a project's active-webhook list is cached in Redis.
WEBHOOK_SUBSCRIPTION_CACHE_SECONDS = 60
# Settled delivery log rows older than this are deleted by the hourly cleanup,
# WEBHOOK_PURGE_BATCH per transaction, batch after batch until none is left or
# the run has spent WEBHOOK_PURGE_TIME_BUDGET_SECONDS (well inside the cleanup
# lock's 120 s), and never more than WEBHOOK_PURGE_MAX_BATCHES batches. At a
# few milliseconds a batch, one run keeps up with hundreds of thousands of
# deliveries an hour; a larger backlog is worked off over the next runs.
WEBHOOK_DELIVERY_RETENTION_DAYS = 30
WEBHOOK_PURGE_BATCH = 1000
WEBHOOK_PURGE_TIME_BUDGET_SECONDS = 60
WEBHOOK_PURGE_MAX_BATCHES = 2000

# Incoming repository webhooks (see specivo.services.repository_hooks)
# Commit messages are stored up to this many characters.
REPOSITORY_COMMIT_MESSAGE_MAX_CHARS = 10_000
# References taken from one commit (message plus branch name); the rest are ignored,
# so one commit cannot fan out into thousands of journals.
REPOSITORY_MAX_REFS_PER_COMMIT = 20
# Delivery log rows older than this are deleted by the scheduled cleanup.
REPOSITORY_DELIVERY_RETENTION_DAYS = 30
#: Login of the service account that writes commit journals and creates mirrored issues.
GIT_LOGIN = "$git"
# A new accepted delivery is due for the sweeper this long after it arrived
# (``next_attempt_at``), in case its task was lost.
REPOSITORY_SWEEP_AGE_SECONDS = 300
# How often the sweeper runs, and how many deliveries it claims per run. It
# runs every minute so the first retry (one minute) is not held back.
REPOSITORY_SWEEP_INTERVAL_SECONDS = 60
REPOSITORY_SWEEP_BATCH = 200
# Retries of a delivery whose processing failed with a temporary error (see
# specivo.services.repository_delivery_retry): the wait after each failed try,
# and the tries before the row is ``failed`` for good.
REPOSITORY_RETRY_BACKOFF_SECONDS = (60, 300, 900, 3600)
REPOSITORY_RETRY_MAX_ATTEMPTS = 5
# Issue mirroring (see specivo.services.issue_mirror): waiting ``issues``
# deliveries per integration before new ones are dropped, people one
# repository may notify, and the longest subject taken from the forge.
ISSUE_MIRROR_BACKLOG_MAX = 1000
# New issues that may wait per integration before replayed ones are refused for now, so they never fill that backlog.
ISSUE_REPLAY_WAITING_MAX = 60
ISSUE_MIRROR_NOTIFY_MAX = 20
ISSUE_MIRROR_SUBJECT_MAX_CHARS = 256
# Waiting comments (or edits of them) per integration whose issue no delivery has told about yet.
ISSUE_MIRROR_UNKNOWN_ISSUE_MAX = 100
# What the mirror writes on one issue in an hour before it stops telling people.
ISSUE_MIRROR_NOTICES_PER_HOUR = 20
# Commits handled per database round trip while processing a push.
REPOSITORY_COMMIT_BATCH = 500
# Linked commits listed by specivo_show_issue before "and N more".
REPOSITORY_MCP_COMMIT_LIMIT = 10
# Linked commits and pull requests the issue Development tab and API return.
DEVELOPMENT_COMMIT_LIMIT = 50
DEVELOPMENT_PULL_REQUEST_LIMIT = 100

# Built-in system accounts (``$`` logins) shown with a bundled icon instead of
# initials: login -> icon name, served as /static/img/avatars/<name>.svg.
# The frontend keeps the same map in frontend/js/lib/avatar.js.
SYSTEM_AVATAR_ICONS: dict[str, str] = {"$git": "git"}

# Development activity beyond commits and pull requests (see specivo.services.repository_activity).
# Rows kept per repository integration; past the cap the oldest (by the forge's time) are deleted.
DEVELOPMENT_CI_RUNS_PER_REPOSITORY = 5000
DEVELOPMENT_DEPLOYMENTS_PER_REPOSITORY = 2000
DEVELOPMENT_RELEASES_PER_REPOSITORY = 1000
# Releases an issue is recorded as released in; past the cap the oldest links are deleted.
DEVELOPMENT_RELEASES_PER_ISSUE = 20
# Issues one tag may mark as released by the default-branch rule (the newest first).
DEVELOPMENT_RELEASE_MAX_ISSUES_PER_TAG = 500
# Reviewers kept per pull request; a reviewer past the cap is not recorded.
DEVELOPMENT_REVIEWERS_PER_PULL_REQUEST = 50
# CI runs and deployments of an issue that its summary and lists consider (the newest).
DEVELOPMENT_ACTIVITY_PER_ISSUE = 200
# Timeline paging: default and largest page, and the deepest offset.
DEVELOPMENT_TIMELINE_DEFAULT_LIMIT = 50
DEVELOPMENT_TIMELINE_MAX_LIMIT = 200
DEVELOPMENT_TIMELINE_MAX_OFFSET = 10_000

# Entity link graph (links written in issue descriptions, comments and wiki pages)
# Links per source text, counted as written (distinct links, whether they name anything or not), not as
# stored rows, which may be up to twice as many; links beyond are dropped with a warning.
ENTITY_LINKS_MAX_PER_SOURCE = 500
# Neighbours a link graph read returns by default, and at most.
ENTITY_LINKS_DEFAULT_LIMIT = 50
ENTITY_LINKS_MAX_LIMIT = 200
# Edges a link graph read returns at most (more are cut, and the read says it was truncated),
# so a densely linked project cannot send the browser thousands of edges to lay out.
ENTITY_LINKS_MAX_EDGES = 1000
# Edges a link graph read keeps between a node and one neighbour per edge family (seven comments of one
# issue mentioning the node are seven edges); more mark the read truncated.
ENTITY_LINKS_EDGES_PER_NEIGHBOUR = 20
# Refs one ``resolve_refs`` call (REST, MCP specivo_resolve_refs) checks at most.
RESOLVE_REFS_MAX = 100
# Neighbours of the first hop expanded when depth=2.
ENTITY_LINKS_MAX_EXPANDED = 50
# Linked items listed inline by specivo_show_issue / specivo_read_wiki per list; specivo_get_links lists all.
ENTITY_LINKS_INLINE_LIMIT = 8
# Characters of a linked item's title those inline lists show.
INLINE_TITLE_MAX = 60
# How deep a read from a hub root (tag, component, version, sprint, user) may go; items stop at 2.
ENTITY_LINKS_HUB_MAX_DEPTH = 3
# Path finding (specivo_get_links to=): hops at most, and nodes discovered before giving up.
ENTITY_LINKS_PATH_MAX_HOPS = 4
ENTITY_LINKS_PATH_NODE_BUDGET = 500
# Hubs (tags, versions, ...) whose members one hop of path finding reads at most.
ENTITY_LINKS_PATH_MAX_HUBS = 20
# Context pack (``services/context_pack``): what to read before working on an issue or page.
# Token budget: default and bounds (tokens are estimated as characters / 4, rounded up).
CONTEXT_PACK_DEFAULT_BUDGET = 4000
CONTEXT_PACK_MIN_BUDGET = 500
CONTEXT_PACK_MAX_BUDGET = 20_000
# Neighbours each graph read gathers at most: the first hop over every kind, the second over the
# typed links, decisions and parent/child only. Both reads filter for the reader before the cap.
CONTEXT_PACK_HOP1_LIMIT = 200
CONTEXT_PACK_HOP2_LIMIT = 100
# Items one section lists at most (more are counted in its ``omitted``).
CONTEXT_PACK_SECTION_MAX_ITEMS = 25
# Characters of plain text in one excerpt at most.
CONTEXT_PACK_EXCERPT_CHARS = 480
# People ranked for the people section at most.
CONTEXT_PACK_PEOPLE_MAX = 10
# kind_weight of the ranking, by the edge that reaches the item (see ``context_pack_score``).
CONTEXT_PACK_KIND_WEIGHTS: dict[str, float] = {
    "typed_link:documents": 1.0,
    "typed_link:implements": 1.0,
    "decision": 1.0,
    "parent": 0.8,
    "child": 0.8,
    "relation:blocks": 0.8,
    "relation:precedes": 0.8,
    "relation:relates": 0.6,
    "relation": 0.5,
    "typed_link": 0.5,
    "passage": 0.7,
    "request": 0.8,
    "text_link": 0.6,
    "concept": 0.3,
}
# confidence of the ranking, by the link's confirmation; an unconfirmed LLM link counts its own
# confidence (a concept mention's), or this when it records none.
CONTEXT_PACK_CONFIDENCE: dict[str, float] = {
    "explicit": 1.0,
    "confirmed": 1.0,
    "confirmed_channel_unknown": 1.0,
    "agent_confirmed": 0.9,
    "unconfirmed": 0.8,
    "rejected": 0.0,
}
CONTEXT_PACK_UNCONFIRMED_LLM_DEFAULT = 0.5
# confidence of a meeting passage, by its transcript: verified by a person, or as imported.
CONTEXT_PACK_TRANSCRIPT_CONFIDENCE: dict[str, float] = {"verified": 1.0, "unverified": 0.9}
# hop of the ranking: one hop, two hops.
CONTEXT_PACK_HOP_FACTORS: tuple[float, float] = (1.0, 0.5)
# similarity_bonus of the ranking (AI level 1): this times the centred cosine to the root.
CONTEXT_PACK_SIMILARITY_BONUS = 0.3
# Search with expand=1: the top hits (issues and wiki pages) expanded, and neighbours listed per hit.
SEARCH_EXPAND_HITS = 5
SEARCH_EXPAND_NEIGHBOURS = 10
# Project settings graph_metadata_keys: how many keys at most, and how long each may be.
GRAPH_METADATA_KEYS_MAX = 10
GRAPH_METADATA_KEY_MAX_LENGTH = 64
# Suggested links (``similar`` edges) from document vectors. Neighbours are ranked by raw cosine
# similarity, but a pair is suggested only when its *centred* cosine (both vectors minus the mean
# document vector of the project) reaches the project's threshold: two unrelated items of one project
# score about 0.88 raw (every document vector shares the model's and the project's common direction)
# but about 0 centred, while pairs people link score about 0.34 centred. The threshold is
# settings["similar_links_threshold"] within the bounds below, a centred cosine. A project with fewer
# than SIMILAR_LINKS_MIN_ITEMS vectors gets no suggestions: its mean is mostly its own items, which
# makes centred scores meaningless. Also: the nearest issues, and as many nearest pages, kept per
# item; the extra candidates read so that linked and dismissed pairs do not leave an item short; how
# many are listed inline by show_issue / read_wiki; how many of each type ("Issues", "Wiki pages")
# the web pages list; and the length of the plain-text preview each web row shows.
SIMILAR_LINKS_TOP_K = 10
SIMILAR_LINKS_MAX_PEERS = 8
SIMILAR_LINKS_DEFAULT_THRESHOLD = 0.30
SIMILAR_LINKS_MIN_THRESHOLD = 0.0
SIMILAR_LINKS_MAX_THRESHOLD = 0.95
SIMILAR_LINKS_MIN_ITEMS = 10
SIMILAR_LINKS_CANDIDATE_MARGIN = 20
SIMILAR_LINKS_INLINE_LIMIT = 3
SIMILAR_LINKS_WEB_LIMIT_PER_TYPE = 10
SIMILAR_LINKS_PREVIEW_CHARS = 220
# Above this many vectors of one kind (issues, or pages) in a project, the neighbours of that kind
# are found through the model's HNSW index (approximate, about n log n for the project) instead of
# ranking every vector of the kind for every item (exact, n squared). At 20,000 the exact ranking of
# one kind already compares 400 million pairs per sweep. The index scan of a neighbour search may
# visit this many candidates (``hnsw.ef_search``), at least: more than the default of semantic
# search, since an item's neighbours are what is stored, not one page of hits.
SIMILAR_LINKS_INDEX_ABOVE = 20_000
SIMILAR_LINKS_INDEX_EF_SEARCH = 200
#: Items ranked per committed transaction in a project ranked through the index, so one run's work is bounded.
SIMILAR_LINKS_INDEX_CHUNK = 2_000
#: Statement timeout of one such chunk's transaction: well below the indexing tasks' 30-minute soft limit.
SIMILAR_LINKS_INDEX_STATEMENT_SECONDS = 600
# Concept extraction (``concept`` nodes, ``mentions`` edges) with the project's own AI provider:
# the confidence a mention needs to be shown by default (below it, it is a suggestion; per project:
# settings["concept_confidence_threshold"] within the bounds below), how many changed sources one run
# sends to the model (settings["concept_extraction_run_limit"]), how much of a source is sent, the
# answer size, how many concepts are kept per source and per project, and the request timeout.
CONCEPT_DEFAULT_CONFIDENCE_THRESHOLD = 0.6
CONCEPT_MIN_CONFIDENCE_THRESHOLD = 0.1
CONCEPT_MAX_CONFIDENCE_THRESHOLD = 0.99
CONCEPT_EXTRACTION_DEFAULT_RUN_LIMIT = 50
CONCEPT_EXTRACTION_MAX_RUN_LIMIT = 500
CONCEPT_EXTRACTION_MAX_INPUT_CHARS = 12_000
CONCEPT_EXTRACTION_MAX_OUTPUT_TOKENS = 1_500
CONCEPT_EXTRACTION_MAX_RESPONSE_BYTES = 256 * 1024
CONCEPT_EXTRACTION_MAX_PER_SOURCE = 20
CONCEPT_EXTRACTION_MAX_PER_PROJECT = 5_000
CONCEPT_EXTRACTION_TIMEOUT_SECONDS = 120
# Consecutive failed provider calls after which a run stops (the provider is down or refusing).
CONCEPT_EXTRACTION_MAX_CONSECUTIVE_FAILURES = 3
# Failed calls for the same content after which a source waits until its content changes.
CONCEPT_EXTRACTION_MAX_SOURCE_FAILURES = 3
# Wall-clock limit of one run (its lock lasts longer), and the pause between two manual runs of a project.
CONCEPT_EXTRACTION_MAX_RUN_SECONDS = 5 * 3600
CONCEPT_EXTRACTION_RUN_COOLDOWN_SECONDS = 600
# Suggestions about requests in chats, with the project's own AI provider: how many of the latest messages one
# run reads, how much of each and of all of them it sends, and the answer's size; the pause between two runs
# somebody asks for in a chat, and how long after a message an automatic run starts (at most one in that time).
REQUEST_SUGGESTION_MESSAGES = 100
REQUEST_SUGGESTION_MESSAGE_CHARS = 1_000
REQUEST_SUGGESTION_INPUT_CHARS = 20_000
REQUEST_SUGGESTION_OUTPUT_TOKENS = 1_500
REQUEST_SUGGESTION_COOLDOWN_SECONDS = 120
REQUEST_SUGGESTION_AUTO_SECONDS = 300
# An automatic run does not ask about the very same messages again for this long.
REQUEST_SUGGESTION_SAME_SECONDS = 86_400

# Celery tasks
CELERY_MAX_RETRIES = 3
CELERY_RETRY_DELAY_EMAIL = 60
CELERY_RETRY_DELAY_EMBEDDING = 30
CELERY_RETRY_DELAY_LINK_GRAPH = 15
CELERY_RETRY_DELAY_RECURRING = 120

# Activity feed
ACTIVITY_DEFAULT_PER_PAGE = 25
ACTIVITY_PER_PAGE_OPTIONS = [25, 50, 100]
#: The key in ``users.preferences`` that holds the reader's activity page size.
ACTIVITY_PER_PAGE_KEY = "activity_per_page"

# Emoji reactions
REACTION_EMOJI = {
    "thumbs_up": "\U0001f44d",
    "thumbs_down": "\U0001f44e",
    "heart": "\u2764\ufe0f",
    "rocket": "\U0001f680",
    "eyes": "\U0001f440",
    "tada": "\U0001f389",
}

# Transcript parsers (conversations/transcripts): limits for uploaded transcript files.
TRANSCRIPT_MAX_BYTES = 5 * 1024 * 1024
TRANSCRIPT_MAX_PASSAGES = 20_000
# A longer passage is split at sentence ends.
TRANSCRIPT_MAX_PASSAGE_CHARS = 10_000
TRANSCRIPT_MAX_SPEAKER_CHARS = 200
# The name of an external participant of a project (also a speaker mapped to a new one).
EXTERNAL_NAME_MAX = 200
# A "Name:" prefix longer than this is text, not a speaker label.
TRANSCRIPT_MAX_NAME_PREFIX_CHARS = 80
# Passage times are stored as PostgreSQL integers (milliseconds, about 596 hours).
TRANSCRIPT_MAX_TIME_MS = 2_147_483_647
# Warnings and errors kept in a parse report; the counts per code cover all of them.
TRANSCRIPT_MAX_REPORTED_ISSUES = 200
# Report codes that inform without warning (the models a speech service ran): listed, not counted as warnings.
TRANSCRIPT_INFO_CODES = frozenset({"speech_model"})

# Transcript preview and import (conversations/services/transcript_service).
# Passages a preview returns; fatal errors a 422 ``transcript_invalid`` lists.
TRANSCRIPT_PREVIEW_PASSAGES = 20
TRANSCRIPT_ERRORS_SHOWN = 20
# A transcript larger than this is a "large" parse: parsing 5 MiB of JSON can
# take about 130 MB, so one process parses one large file at a time, off the
# event loop, and a second waits up to TRANSCRIPT_PARSE_WAIT_SECONDS (503
# ``transcript_busy`` after that). Smaller files parse in a thread at once.
TRANSCRIPT_LARGE_PARSE_BYTES = 1024 * 1024
TRANSCRIPT_LARGE_PARSE_SLOTS = 1
# Threads that parse smaller files (each takes at most about 26 MB).
TRANSCRIPT_SMALL_PARSE_THREADS = 4
TRANSCRIPT_PARSE_WAIT_SECONDS = 10.0
# The longest a transcript upload body may take to arrive (408 after it).
TRANSCRIPT_BODY_READ_SECONDS = 120.0
# The largest chat export file an import reads (``conversations/exports``, ``api/v1/chat_history.py``).
CHAT_EXPORT_MAX_BYTES = 50 * 1024 * 1024
# Passages one meeting holds at most (appends stop there).
TRANSCRIPT_MAX_MEETING_PASSAGES = 100_000
# Room for the multipart envelope and the form fields around an uploaded file.
TRANSCRIPT_UPLOAD_OVERHEAD_BYTES = 64 * 1024
# Passages inserted per INSERT statement (bounded statement count for 20,000 passages).
TRANSCRIPT_INSERT_BATCH = 1000
# Meeting media uploads (``services/meeting_media_upload.py``, ``services/meeting_media_pace.py``):
# the longest a media body may pause between two chunks (408 after it), and the
# room the multipart envelope and the ignored form fields may take besides the file.
MEETING_MEDIA_BODY_IDLE_SECONDS = 60.0
MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES = 64 * 1024
# The largest MEETING_MEDIA_MAX_SIZE_MB an operator may set.
MEETING_MEDIA_MAX_SIZE_MB_CEILING = 2000
# A media body must bring at least MIN_BYTES_PER_SECOND over every window of
# RATE_WINDOW_SECONDS once the first window has passed (408 otherwise): a fast
# start does not buy a trickle afterwards.
MEETING_MEDIA_MIN_BYTES_PER_SECOND = 8 * 1024
MEETING_MEDIA_RATE_WINDOW_SECONDS = 60.0
# A stream or download response of a recording is held to the same window rule on the bytes it
# sends, and ended (connection closed, the reader's stream slot given back) once it has run this
# long, however fast: a reader cannot keep a slot for days by reading a little at a time.
MEETING_MEDIA_SEND_MAX_SECONDS = 6 * 3600.0
# A stream (playback) response counts only the time its sends wait for the reader: it is ended
# when one send waits longer than MAX_BLOCKED_SECONDS (the player stopped reading; it asks again
# when it resumes), or when it delivers less than MIN_BYTES_PER_SECOND over a window of
# RATE_WINDOW_SECONDS of such waiting. Downloads keep the wall-clock rule above.
MEETING_MEDIA_STREAM_MAX_BLOCKED_SECONDS = 120.0
# One wait of at least IDLE_SECONDS that then ends is a pause of the player (its read-ahead was
# full, or it was paused), not slow reading: it restarts the window instead of counting in it,
# provided the reader took a window's worth at the floor since the window last started.
MEETING_MEDIA_STREAM_IDLE_SECONDS = 30.0
MEETING_MEDIA_STREAM_MIN_BYTES_PER_SECOND = 8 * 1024
# Each upload must end within max(DEADLINE_MIN_SECONDS, size / DEADLINE_BYTES_PER_SECOND),
# size being the file limit or the declared Content-Length when that is smaller (408 after it).
MEETING_MEDIA_DEADLINE_MIN_SECONDS = 600.0
MEETING_MEDIA_DEADLINE_BYTES_PER_SECOND = 256 * 1024
# Unfinished upload files (``.media-*.part``) are swept once untouched for this much longer than
# the longest upload deadline (the deadline at MEETING_MEDIA_MAX_SIZE_MB_CEILING).
MEETING_MEDIA_STALE_PART_MARGIN_SECONDS = 30 * 60
# Project setting: days after a meeting was held that its media file is deleted (0 keeps it).
MEETING_MEDIA_RETENTION_SETTING = "meeting_media_retention_days"
MEETING_MEDIA_RETENTION_MAX_DAYS = 36_500
#: The most days a project or a chat can name; the instance's own setting is usually less.
CONVERSATION_RETENTION_MAX_DAYS = 36_500
#: When conversations past their retention are deleted every day (UTC), after the partitions and the search index.
CONVERSATION_RETENTION_AT = time(3, 20)
# Meeting recordings are stored in this subdirectory of the attachments directory, so the isolated
# media worker can be given them (read-only) and no other attachment.
MEETING_MEDIA_SUBDIR = "meeting-media"
# Technical metadata of a meeting's recording, read with ffprobe (``services.media_probe``).
MEDIA_PROBE_STATUSES: tuple[str, ...] = ("pending", "ok", "failed", "unavailable")
MEDIA_PLAYABLE_VALUES: tuple[str, ...] = ("yes", "no", "unknown")
# Key of the probe state (``meetings.media_probe``) that keeps a recording download only while it is
# probed again after its probe crashed ffprobe (``services.meeting_media_reprobe``); dropped only when a
# probe succeeds (``services.meeting_media_access.download_only``).
MEDIA_PROBE_KEPT_DOWNLOAD_ONLY = "download_only"

#: The largest value an INTEGER column holds; a larger id in a form or URL names nothing.
MAX_DB_INT = 2_147_483_647

#: Most files one comment save may carry.
MAX_FILES_PER_COMMENT = 20
