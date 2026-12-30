# ADR-0004: Backend Conventions

**Date:** 2026-04-04
**Revised:** 2026-09-08 — recorded the three middleware added since (CSRF, token refresh, SQL
debug), the `Permission` enum, and project membership becoming principal-shaped; corrected the
xdist distribution mode in §16.
**Revised:** 2026-10-26 — recorded role visibility settings and the time tracking permissions,
the password hasher and import source plugin hooks, and that the plugin contract lists them.
**Revised:** 2026-10-28 — removed the import source plugin hook and the direct-import test marker with
the direct import (imports now go through bundles, see `docs/import-bundle/v1.md`); recorded the `sso_idp`
marker.
**Revised:** 2026-10-29 — recorded how an API key's project limit is enforced (§7).
**Revised:** 2026-10-31 — recorded the SSO session check at the IdP and its session columns (§7).
**Revised:** 2026-11-05 — recorded that metadata schemas and workflow field rules judge the change a
write makes, not the state of the issue (§6).
**Revised:** 2026-11-06 — recorded how MCP transport sessions live and end (§4).
**Revised:** 2026-11-05 — recorded the email change audit events and what their details hold (§18).
**Revised:** 2026-11-06 — recorded the money convention (§4), the currency audit events and the repository provider change audit event (§18).
**Revised:** 2026-11-06 — recorded exchange rates and the conversion contract (§4), and the exchange rate and development link detach/move audit events (§18).
**Revised:** 2026-11-06 — recorded AI tools and personal AI subscriptions, their coverage and proration rules (§4), and the AI subscription audit events (§18).
**Revised:** 2026-11-06 — recorded AI spend reports: grouping, conversion, seat allocation and who sees seat cost (§4), and the route order of `/ai-usage/report/` (§4).
**Revised:** 2026-11-06 — recorded that notifications and mail are rendered per recipient, in their language and timezone, with links built from `APP_URL` (§6).
**Revised:** 2026-11-07 — recorded the AI spend report drill-down: URL state, narrowing filters and bounds (§4).
**Revised:** 2026-11-21 — recorded AI spend by release and sprint: the nearest-ancestor lookup, its visibility and its query shape (§4).
**Revised:** 2026-11-23 — recorded the optional idempotency key on manual, API and MCP AI usage entries (§4).
**Revised:** 2026-11-23 — recorded AI billing accounts, the payer and route on AI usage entries and the project payer default (§4).
**Revised:** 2026-11-23 — recorded billing resolution at ingest and the re-resolution when an account changes (§4).
**Revised:** 2026-11-23 — recorded the AI billing account and project payer default audit events (§18).
**Revised:** 2026-11-23 — recorded the parent session, unattended flag and agent profile of AI usage entries (§4).
**Revised:** 2026-11-23 — recorded AI reimbursement claims and their snapshot rule (§4) and the claim audit events (§18).
**Revised:** 2026-11-23 — recorded the Hermes event receiver: webhook sessions (§4), the session-only receiver routes (§7) and the Hermes audit events (§18).
**Revised:** 2026-11-23 — recorded the manual billing override on AI usage entries (§4) and its audit event (§18).
**Revised:** 2026-11-24 — recorded AI spend budgets, the viewer-less budget report and the once-per-month alert rule (§4), and the budget audit events (§18).
**Revised:** 2026-11-25 — recorded the lean MCP tool listing and MCP toolsets (§4).
**Revised:** 2026-11-25 — recorded short MCP tool descriptions with the full help on demand (§4).
**Revised:** 2026-11-28 — recorded the REST request audit for API keys and tokens, and its place in the middleware stack (§8, §18).
**Revised:** 2026-11-28 — recorded that ingest pushes open no agent session, that MCP and REST calls never share a window, and the window's `client_kind` (§4).
**Revised:** 2026-12-01 — recorded where MCP tools are registered: `specivo.mcp.app` and one `specivo.mcp.register` module per domain (§4).
**Revised:** 2026-12-01 — recorded link provenance: `ProvenanceMixin`, the acting principal and its guard (§4), and the `on_behalf_of_refused` audit event (§18).
**Revised:** 2026-12-02 — recorded the `on_behalf_of_refused` throttle: counts with their addresses, the summary row of a key that stopped, and the count given back when a row fails (§18).
**Revised:** 2026-12-03 — recorded switching external systems of the credential broker off and on, what that does to issued credentials, and its audit events (§18).
**Revised:** 2026-12-04 — recorded that an administrator agent holds admin rights only while its person is an administrator (§7).
**Revised:** 2026-12-04 — recorded that an issue an agent creates for a person records that person and counts as theirs under the `own` issue visibility (§6).
**Revised:** 2026-12-04 — recorded that notification recipients follow the administrator agent rule for stored accounts (§7).
**Revised:** 2026-12-04 — recorded that logging AI usage runs the "on behalf of" guard, the reporter ingest included (§6).
**Revised:** 2026-12-04 — recorded one own-issue rule for visibility, search, live updates, thread resolve and files, and that an agent's authorship counts only for the person it works for now (§6).
**Revised:** 2026-12-04 — recorded that changing who an agent works for needs a session, and that an API key cannot grant rights to its own account (§7).
**Revised:** 2026-12-05 — recorded how MCP tools mark text people wrote (content blocks, one-line names) and the `user_text` declaration every tool registers with, and the `read_only` toolset filter (§4).
**Revised:** 2026-12-05 — recorded the decision log's per-project numbers, provenance and read rule (§4), and its audit events (§18).
**Revised:** 2026-12-05 — recorded the scheduling surface (preview and apply over REST and MCP), `schedule_conflicts` on an issue update, and that an explicit null clears an issue date (§6).
**Revised:** 2026-12-09 — recorded what a scheduling preview shows of hidden issues (`may_move`, `hidden_affected`, a plan token without them), its accepted leaks, and that relation changes lock both issues (§6).
**Revised:** 2026-12-09 — recorded knowledge health: rules as bounded statements filtered for the reader, their registry and dismissals by fingerprint (§4).
**Revised:** 2026-12-09 — recorded the curated glossary: concept terms, curation provenance, its read rule and how it coexists with extraction (§4), and its audit events (§18).
**Revised:** 2026-12-10 — recorded that gaps in the numbers of restricted meetings are an accepted leak (§6).
**Revised:** 2026-12-11 — recorded that a key cannot grant rights to the other agents of its person or to administrator agents, cannot open access to everyone, and mints only keys bounded by itself (§7).
**Revised:** 2026-12-11 — recorded that project reach binds an agent to its person: a project the person cannot reach is a 404 for the agent, audited as `on_behalf_of_refused` (§3, §4).
**Revised:** 2026-12-11 — recorded the permission kinds (read, write, write gating reads) and that reads gated on a write permission bind an agent to its person (§3).
**Revised:** 2026-12-13 — recorded the audit throttle's claim index and the decision not to claim the admitted event, in-process counts without Valkey, the address cap on played recordings, audited link review refusals and hidden wiki pages in session steps (§18).
**Revised:** 2026-12-13 — recorded MCP call admission (caps per key, user and process) and how held audit rows of a tool call are queued and written (§4).
**Revised:** 2026-12-17 — recorded the statement timeout per request class and its middleware (§8, §12), the configurable pool (§12) and the Celery time limits per task family (§14).
**Revised:** 2026-12-18 — recorded that broad exception handlers on auth paths fail closed, the best-effort audit write, the reason format of `BLE001`/`S110` suppressions (§3) and that the rate limiter fails open only on a Redis outage, never on a full connection pool (§9).
**Revised:** 2026-12-20 — recorded the audit event id and schema version, the export feed, who acted, MCP permission refusals, maintenance run requests and the retention trail (§18).
**Revised:** 2026-12-21 — recorded that a search's audit row carries its search id as `event_id`, shared with its search impression, and the `search_impressions_purged` event (§18).
**Revised:** 2026-12-21 — recorded the agent session on history entries, wiki versions and issues, and the evidence trail's read rule (§4).
**Revised:** 2026-12-23 — recorded the speech service connection, its webhook receiver, the hand-off registry and the polling fallback (§4).
**Revised:** 2026-12-25 — recorded the inbound mail core: sources, the message log, `accept()`, the pipeline and its handler registry (§4), and the `get_inbound_mail_handlers` plugin hook (§10).
**Revised:** 2026-12-25 — recorded inbound mail classification and the trusted `Authentication-Results` reader (§4).
**Revised:** 2026-12-25 — recorded inbound mail administration: settings, per-source trust and storage share, the message log, tombstones and alerts (§4).
**Revised:** 2026-12-28 — recorded the search index of conversations and the ports added since (§2).
**Status:** Accepted
**Deciders:** Maintainers

## Context

Specivo's backend is a FastAPI + SQLAlchemy 2.0 async + Pydantic V2 application with a plugin system for password hashers, routers, services and templates. As the codebase grows, consistent patterns across routing, models, schemas, services, error handling, and testing are essential for maintainability and onboarding. This ADR documents the conventions observed in the codebase and establishes them as the canonical reference.

## Decision

### 1. Project Structure and Layering

The application follows a strict **router -> service -> model** flow. Routers never execute raw SQL or ORM queries directly; they delegate to service classes.

```
specivo/
  api/v1/           # JSON API routers (versioned, included in OpenAPI)
    router.py       # Aggregates all sub-routers under /api/v1
    admin/          # Admin-only endpoints (settings, workflows, audit)
    issues.py       # Domain routers
  web/              # HTML page handlers (excluded from OpenAPI via include_in_schema=False)
    pages/          # Full page renders (Jinja2)
    partials/       # htmx partial responses
    deps.py         # Template loading, optional auth
    router.py       # Aggregates all web sub-routers
  services/         # Business logic — stateless classes, receive AsyncSession as argument
  models/           # SQLAlchemy ORM models
    base.py         # Base, TimestampMixin, LockVersionMixin
  schemas/          # Pydantic V2 request/response models
    common.py       # PaginatedResponse[T], ErrorResponse, IdName, EntityRef
  core/             # Framework plumbing — config, database, security, middleware, plugins
  tasks/            # Celery async tasks (email, webhooks, embeddings)
  testing/          # Shared test infrastructure (fixtures, factories)
  hooks/            # Incoming webhook receivers (e.g. GitHub, GitLab)
  mcp/              # MCP server for AI tool integration
  cli/              # CLI commands (seed, admin)
  templates/        # Jinja2 templates (themes/default/, _shared/)
  static/           # CSS, JS, vendor assets
```

Router mounting order in `main.py` matters: API router first, then plugin routers, then incoming webhooks, then static files, then web pages (catch-all paths last).

#### The conversations boundary

`specivo/conversations/` (meeting transcripts and chats today, mail later) keeps its tables in the
PostgreSQL schema `conv` and is written so it can move to its own database later. The build enforces it:

- **Imports** (`pyproject.toml`, import-linter). Core imports only `specivo.conversations.api` (the facade)
  and `specivo.conversations.schemas`; the package's models, services, policy and ports modules are
  protected (`specivo.testing` may build rows directly). The package never imports a core service or a core
  model other than the shared base; `specivo.models.user` only under `TYPE_CHECKING`, as the actor type.
- **Ports.** What the package needs from core it asks through the protocols in
  `specivo/conversations/ports.py` (`ProjectAccess`, `People`, `Targets`, `ProjectFacts`, `Clients`,
  `EmbeddingModels`, `Journal`), implemented in
  `specivo/services/conversation_ports.py` and registered at start-up (and on first use elsewhere). Tests
  swap them with `ports.override(...)`.
- **One read rule.** Every read of a conversation by a person or an agent passes
  `specivo/conversations/access.py` (`visible_conversations_clause`, or what is built on it: `find`,
  `is_visible`, `visible_ids`): module, key limit, view permission, members or author, and an agent's
  person. The services that list passages, history, redactions and speakers trust that check and make
  none. Anyone else gets 404, and lists and totals leave the conversation out. Writes add `guard`,
  `recheck_under_lock` and `person_opens`. A chat's owners and its `access` are changed only by an owner or
  an administrator (`require_owner`, under the lock; an agent and its person each have to be one).
- **Search.** What was said has its own index in `conv` (`passage_chunks`, `passage_embeddings`, partitioned
  like the passages): a chunk is replaced, never updated, in the transaction that changes its passages
  (`services/index.py`, called by the change hooks), and its embeddings go with it by foreign key. Core ranks
  its own content and the package ranks passages under the read rule above; `services/search_unified.py`
  merges the two ranked lists. No statement joins them. Text must leave the index in the transaction that
  removes it: `conversations.remove_from_search`. A filter that names something the reader may not see runs
  the statements of one that names nothing. For a reader of many conversations the search by meaning walks
  the vector index within their projects, and its total is a lower bound unless a round saw every match.
- **Policies.** What differs between kinds is a policy object (`policy.py`): `meeting` lives in core, `chat`
  in the package (`chat_policy.py`), since a chat owns itself.
- **Soft references.** No foreign key crosses the schema in either direction: core ids in `conv` and
  conversation ids in core are plain columns. What a cascade would do is an explicit call in the same
  transaction (the member mirror with every roster change, and `forget_statements` from the
  delete listeners in `specivo/services/conversation_references.py`). Project deletion first hides
  the project, then a background worker removes core and conversation data in bounded transactions.
  Each batch that deletes issues also clears their soft references. Readers treat an id that names no row as
  deleted. The nightly `sweep_conversation_orphans` task reports what slipped past (project or owner gone)
  and clears the ids of deleted rows a raw SQL delete left, and repairs drifted meeting access, as audit
  events.
- **A bot service that sends chats** reads nothing, so the read rule does not fit it. Its calls pass
  `specivo/conversations/services/ingest_access.py` instead (the source's own service account, else 404;
  module, `ingest_conversations`, the person it works for), before the body is read and again with the
  source and the conversation locked. What it stores repeatedly on a conversation (times, totals, facts,
  cursors) goes by plain SQL `UPDATE`, so `lock_version` and `updated_at` stay with what people edit.
- **A deleted chat message keeps no words.** `services/message_deletion.py` is the one way to delete one:
  the passage stays as a tombstone, and every copy goes in the same transaction (history, originals and
  text of redactions, attachments, reactions). A new table or index that stores words of a message is
  emptied there or through `register_after_change`, and `test_chat_message_changes.py`, which searches every
  text column of `conv` and `public` for the deleted words, has to store something in it first. An edit
  from a source never reaches a message with a redaction. The one exception is `conv.history_import_files`:
  the export file of an open import of older history, as bytes that nobody can read through the
  application. It is deleted in the transaction that ends the import (`history_import_rows.end`), after a
  day at the latest, and an erasure ends the imports of its sources.
- **Older history from a file** takes the bot's way into a chat (`ingest.store_history`), so every rule about
  what stays out holds for it. Whoever brings the file can have written it, so it only adds messages: it
  changes no message, account name, member or request. Until the source has sent such a message too
  (`message_keys.imported`), it decides nothing: requests leave it out (`request_tracking.said`) unless a
  person marked it (`marked`), a request of such messages alone is on no calendar, AI suggestions neither read
  nor name it, it counts for no statistics, and it neither maps its speaker to a user nor makes the user a
  member. What the source says about it replaces it, and the history keeps nothing of what the file said.
  The one condition is in `services/file_messages.py`. **Code that reads who wrote** decides with it, and
  **code that shows the words of a message** passes `imported` on to the reader: the message list, quotes
  (`QuotePassage`), graph edges, search hits, the context pack and a copy in an issue do.
- **No cross-schema SQL** except the entries of `specivo/conversations/cross_schema_allowlist.py`, each
  tagged in its SQL (`/* conv-join:<name> */`) and each naming what it becomes with two databases. Prefer
  two queries (core ids first, then `conv` by those ids) to a new entry.
- **Tests** that fail the build: `tests/unit/test_conversations_import_contracts.py` (the contracts on
  deliberately bad modules), `tests/integration/test_conversations_boundary.py` (`pg_constraint`, and the
  statements of a run over every conversations service checked against the allow-list). Every test's SQL
  is checked too: the shared `db_engine` fixture fails a test at teardown when it sent a statement joining
  `conv` with core outside the allow-list (`specivo/testing/cross_schema_guard.py`; a deliberate case
  takes `@pytest.mark.allow_cross_schema_sql`).

### 2. API Endpoint Conventions

**Trailing slashes.** All routes end with `/`. FastAPI's redirect_slashes handles the no-slash case, but canonical URLs always include the trailing slash:

```python
@router.get("/", response_model=PaginatedResponse[ProjectOut])
@router.get("/{key}/", response_model=ProjectOut)
@router.post("/", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
@router.patch("/{key}/", response_model=ProjectOut)
@router.delete("/{key}/", status_code=status.HTTP_204_NO_CONTENT)
```

**HTTP methods and status codes:**
- `GET` returns 200 with the resource or paginated list.
- `POST` returns 201 with the created resource.
- `PATCH` for partial updates (not PUT), returns 200 with the updated resource.
- `DELETE` returns 204 with no body.

**Pagination.** List endpoints accept `offset` and `limit` query parameters and return `PaginatedResponse[T]` from `specivo.schemas.common`:

```python
class PaginatedResponse[T](BaseModel):
    total_count: int
    offset: int
    limit: int
    items: list[T]
```

Defaults and bounds are defined in `specivo.core.constants`: `DEFAULT_PAGE_LIMIT = 25`, `MAX_PAGE_LIMIT = 200`.

**Router instantiation.** Each router module creates a module-level `router = APIRouter(...)` and module-level service instances (`_service = ProjectService()`). The underscore prefix signals these are module-private singletons.

**Dependency injection.** Authentication and database sessions are injected via FastAPI `Depends`:

```python
async def create_project(
    data: ProjectCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ProjectOut:
```

Take the session as `db: DbSession` (an `Annotated` alias), or as `db: AsyncSession = DB_SESSION` where the parameter follows others with defaults. Never write a bare `Depends(get_db)` -- see section 12.

**Published contracts.** An API that third parties implement on either side (today the AI usage ingest, `docs/contracts/ai-usage/v1/`; the import bundle, `docs/import-bundle/v1/`, follows the same idea) is a versioned folder in `docs/`: JSON Schemas (draft 2020-12, `$id` under `https://specivo.io/schemas/<name>/v<N>/`), a README written for implementers, and `examples/` with an `expected.json` of the server's answers. The schemas the server validates against are a copy inside the package (`specivo/data/contracts/...`), and a unit test keeps the two identical; another test validates every example and replays the valid ones through the endpoint. Within a major version changes are additive only; the server ignores request properties it does not know (and says so in a warning) and clients ignore unknown response properties. A breaking change is a new version on the same endpoint, selected by a `schema` property in the body, and the server keeps the current and the previous major version.

**Batch ingest endpoints.** A batch `POST` (the AI usage ingest) answers **200** with one result per record whenever the envelope is readable, even if every record was rejected; records are processed one by one, each in its own savepoint, so a rejected record leaves nothing behind. Envelope problems are **400** with their own codes (`invalid_json`, `invalid_batch`, `unsupported_schema`) rather than 422, because the body is read and validated against the published schema by hand, not by Pydantic; a body over the size or record limit is **413**, and the per-account rate limit is **429** with `Retry-After` (`enforce_rate_limit`). Per-record errors are contract codes (`invalid_record`, `forbidden`, `not_found`, ...), mapped from the services' `AppError` codes in one table. Because external clients post to the URL the contract spells, such a route is registered both with and without the trailing slash (the slash-less one hidden from OpenAPI) instead of relying on a redirect that a `POST` client may not follow.

### 3. Error Handling

**`AppError` hierarchy** in `specivo.core.exceptions`:

```python
class AppError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400,
                 field: str | None = None, details: dict | None = None,
                 headers: dict[str, str] | None = None): ...

class NotFoundError(AppError):     # 404, code="not_found"
class PermissionDeniedError(AppError):  # 403, code="permission_denied"
class ConflictError(AppError):     # 409, code="conflict_lock_version"
class UnauthorizedError(AppError): # 401, code="unauthorized"
class ValidationError(AppError):   # 422, code="validation_error"
```

**Unified error response format.** All errors (AppError, HTTPException, RequestValidationError) are normalized into the same JSON envelope by three exception handlers registered in `main.py`:

```json
{
  "errors": [
    {
      "code": "not_found",
      "message": "Project 'XYZ' not found",
      "field": null,
      "details": null
    }
  ]
}
```

The `errors` array supports multiple validation errors in a single response. The `code` field is machine-readable (snake_case); the `message` is human-readable. Validation errors from Pydantic strip the leading `body`/`query`/`path` location prefix and set the `field` to the dotted field path.

**Broad exception handlers fail closed.** A handler in an authentication, authorisation, token, signature or rate-limit check never turns an unexpected error into access: it refuses (the revoked-token check answers "revoked" without Redis, a hasher that raises is "no match", a ticket or session that cannot be checked is refused) or lets the error fail the request. Handlers that degrade catch only the errors they expect (`REDIS_ERRORS`, `SQLAlchemyError`). The audit write after a decision is best effort (`specivo.services.audit_best_effort.best_effort_audit`): its failure is logged and the decision stands, a refusal as much as a success. A logged failure names the operation, ids and `describe_error(exc)`, never the exception text, which can quote a password, token or typed login. A failed write of a revocation to Redis (`blocklist_token`, `mark_sessions_revoked`) is logged at ERROR: the refresh rows are gone, but an access token already issued stays usable until it expires (one access-token lifetime, 15 minutes by default) unless Redis comes back first. The audit write runs in a savepoint after the request's own writes are flushed, so a failed audit insert neither poisons the transaction nor hides a failure of the work it records. The rate limiter's fail-open on a Redis outage (§9) and the realtime session re-check, which closes no socket while the database is down, are the deliberate exceptions. Every `# noqa: BLE001` / `S110` states its reason after the codes (`# noqa: BLE001 - <why>`); `tests/unit/test_broad_except_reasons.py` enforces it.

**Anti-enumeration.** For private resources, endpoints return 404 (not 403) to prevent existence leakage:

```python
# _require_project_access in api/v1/projects.py
if not project.is_public:
    # ... check membership ...
    raise NotFoundError(f"Project '{project.key}' not found")  # 404, not 403
```

**An agent reaches only what its person reaches.** Project reach (`ProjectService.require_project_access`,
`accessible_projects_clause`; the rule lives in `specivo.services.project_reach`) is, for an agent working for a
person, the intersection of the agent's reach and the person's (`acting_principal.read_binding`,
`issue_read_rule.for_both`), the same rule as for its reads. A missing or inactive person reaches nothing. A project
the agent reaches but its person does not answers like a missing one: 404 on every path that resolves the project
(the project itself, its members, versions, sprints, tags, metadata schemas, saved filters and wiki, and every write there),
left out of the project list. The refusal is still audited as `on_behalf_of_refused` (reason
`on_behalf_of_not_permitted`, or `on_behalf_of_inactive`; the project, no permission), so administrators can
investigate it as they can the guard's 403.

**Permission kinds.** Whether a permission binds an agent on every check is not read from its name: every
`Permission` is classified by hand in `specivo.services.permission_kinds` as `READ` (it lets its holder see
something), `WRITE` (it lets its holder change something) or `WRITE_GATING_READS` (a write permission some reads are
gated on too), and a unit test fails for a permission without a kind. `check_permission` and `projects_granting` grant
a `READ` permission to an agent only while its person holds it too. Writes check the person on every write path
(`acting_principal.require`, `agent_write_guard`). A read gated on a `WRITE_GATING_READS` permission (`manage_project`:
a project's webhooks, repository integrations, agent sessions, API client windows, computed metadata, search, link
graph and concept extraction status, metadata schemas and presets; `delete_wiki_pages`: the wiki trash;
`manage_recurring_tasks`: why an occurrence was skipped; `manage_glossary`: a term's match count; `add_issues`: the
similar issues the new issue form shows) checks the person through `specivo.services.agent_read_guard`: the agent gets the 403 a person without the
permission gets, code `on_behalf_of_not_permitted`, audited as `on_behalf_of_refused` naming the permission, and a
list that only shows more to holders is narrowed without an audit row. The read guard refuses a `WRITE` permission
outright, so gating a new read on a write permission starts with reclassifying it.

**Write-intent flags are not reads.** A read that marks what its reader may change, without showing anything more
(the timeline's draggable rows and the scheduling preview, on `edit_issues`), stays on its `WRITE` permission. It
checks the person by hand, as the write it prepares will (`acting_principal.person_refusal`, then the person's issue
visibility), so it never offers an agent a change its person's write would refuse.

### 4. SQLAlchemy Model Conventions

**Base class** (`specivo.models.base`):

```python
class Base(AsyncAttrs, DeclarativeBase):
    pass
```

All models inherit from `Base`. Two mixins are available:

- `TimestampMixin` -- adds `created_at` and `updated_at` (timezone-aware, `server_default=func.now()`, `onupdate=func.now()`).
- `LockVersionMixin` -- adds `lock_version: int` for optimistic locking via SQLAlchemy's `version_id_col`. Raises `StaleDataError` on concurrent update collision.

Typical model declaration:

```python
class Issue(Base, TimestampMixin, LockVersionMixin):
    __tablename__ = "issues"
    __table_args__ = (
        UniqueConstraint(...),
        Index(...),
        CheckConstraint(...),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
```

**Naming conventions:**
- Table names: plural snake_case (`projects`, `issues`, `enabled_modules`).
- Index names: `ix_{table}_{column}` or `idx_{table}_{purpose}`.
- Unique constraint names: `uq_{table}_{columns}`.
- Check constraint names: `ck_{table}_{purpose}`. The prefix `ck_attach_` is reserved: the partition engine (`specivo/core/partitioning.py`) adds `ck_attach_YYYY_MM` to default partitions while it attaches a month and drops every constraint with that prefix it finds left over.
- Column types are always explicit (`mapped_column(Integer, ...)`, not inferred from the Python type alone).

**PostgreSQL-specific features used:**
- `JSONB` for extensible settings/metadata bags.
- `ltree` for hierarchical paths (project tree), with GiST indexes.
- `pgvector` for embedding-based semantic search.
- Expression-based unique indexes for case-insensitive uniqueness: `Index("uq_users_login_ci", func.lower(text("login")), unique=True)`.
- Partial indexes for sparse columns: `Index("ix_user_group_members_managed_by_provider_id", "managed_by_provider_id", postgresql_where=text("managed_by_provider_id IS NOT NULL"))`.
- `Numeric` (never Float) for time and money fields to avoid IEEE 754 rounding.

**Money.** Every amount is an exact `NUMERIC` plus a sibling `<name>_currency` `CHAR(3)` column referencing
`currencies.code` (ISO 4217, seeded from `specivo/data/iso4217.csv`; rows are deactivated, never deleted).
Declare the pair with `specivo.models.money` (`amount_column`, `currency_column`, `money_pair_constraints`):
computed amounts `NUMERIC(20, 8)`, unit prices `NUMERIC(18, 6)`, exchange rates `NUMERIC(24, 12)`. In Python an
amount is `specivo.core.money.Money` (immutable `Decimal` + code; arithmetic within one currency only, mixing
raises `CurrencyMismatchError`; floats are refused). Computed values are stored unrounded and rounded half up to
the currency's minor units on display and in posted totals (`Money.quantize`, `Money.format`). Values people type
are validated to the minor units on input. Over the API an amount is a string (`MoneyIn` / `MoneyOut` in
`specivo.schemas.money`), never a JSON number. A currency chosen now must be enabled
(`CurrencyService.require_selectable`); a stored reference to a currency disabled since stays valid. The reporting
currency is the instance setting `reporting_currency` (default USD) unless `projects.reporting_currency_code`
overrides it; resolve it with `reporting_currency_for(session, project)`.

**Exchange rates and conversion.** Rates live in `exchange_rates` (`1 base_code = rate quote_code` on `rate_date`, a
`DATE`; `NUMERIC(24, 12)`; source `manual`, `csv` or `ecb`; one row per day, pair and source; the inverse is never
stored). Convert only through `ExchangeRateService` (`convert`, `convert_many`, `summarize`), which loads the rates a
batch needs in at most two queries and resolves them in memory with `specivo.core.exchange.RateBook`: newest date on
or before the amount's date within `exchange_rate_max_age_days` (policy `entry_date`, the default; or `latest`, or a
fixed date), then same-day precedence manual > csv > ecb, the stored pair before its inverse, and triangulation
through `exchange_rate_pivot` (EUR) only when neither direction has a rate. A missing rate is a `RateMissing` result
(`no_rate` / `stale`), never zero: reports total the `Converted` results and list the rest per currency and reason
(`ConversionSummary`, `ConversionSummaryOut`). Never convert per row in a loop of queries, and never through `float`.
The optional ECB fetch is off unless `exchange_rates_fetch_enabled` is `"true"`. It goes through
`specivo.services.exchange_rate_feed`: every hop resolved, checked and pinned (private ranges only with
`EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS`, metadata never), environment proxies chosen per hop inside that guard
(`trust_env=False`; unresolvable targets refused unless `EXCHANGE_RATE_FEED_ALLOW_UNRESOLVED_VIA_PROXY`; the proxy
must enforce egress rules, as it resolves again), one total deadline, strict UTF-8 with no DTD, and error messages that never echo the response.

**AI model prices.** `ai_model_prices` is a price **history**: one model's per-1M-token prices (`NUMERIC(18, 6)`,
any active currency) during a half-open period `[effective_from, effective_to)` (`TIMESTAMPTZ`, `NULL` end = open),
from source `seed` (the bundled LiteLLM snapshot in `specivo/data/ai_model_prices.json`, plus the optional
hand-kept `ai_model_prices_history.json`) or `admin`. A `btree_gist` exclusion constraint keeps the active periods
of one provider, model and source from overlapping; the trigger `ai_model_prices_immutable` refuses any UPDATE of
prices, currency, identity or start. A change closes the open period and inserts a new one in one transaction
(`AiModelPriceService.create`); the seed loader (`specivo.core.ai_pricing_seed.plan_seed`, applied by
`specivo.services.ai_model_price_seed.apply_seed` in migration 0061, at worker start and on demand) only appends
periods and never touches `admin` rows. Resolve a price only through `AiModelPriceService.resolve(model, at,
provider)`: names normalised (case, provider prefixes such as `openrouter/anthropic/` or `nousresearch/`) and tried
in their spelling variants (`specivo.core.ai_pricing.model_name_variants`: dots and dashes between digits, so
`claude-sonnet-4.6` finds `claude-sonnet-4-6`, and OpenRouter routing suffixes such as `:free`; never `-fast` or other
name suffixes) against model names and aliases. The reported spelling ranks before an alias of it, which ranks before a
variant; then `admin` before `seed`. Add an alias only for a name no variant covers. An explicit provider restricts the
match unless it is a gateway (`GATEWAY_PROVIDERS`: `openrouter`, `litellm`, `nous`), whose own rows then only win
ties. The instant is aware and compared in UTC; no match is `None` (unpriced), never zero and never the latest price.
`GET /api/v1/admin/ai-model-prices/resolve/` and the probe on the admin price list show the variants tried and how the
row matched. Compute costs only
with the pure `specivo.core.ai_pricing.price_usage(tokens, long_context_tokens, price)` (exact `Decimal`, partial
when a class with tokens has no price). A table that prices with these rows registers a `PriceReference` so
referenced rows cannot be deleted or ended before their entries.

**AI tools and subscriptions.** `ai_tools` is a lookup keyed by slug (`^[a-z0-9][a-z0-9-]{1,49}$`), seeded with the
common coding agents; a slug a reporter sends that is not listed is created on first use, inactive, only through
`AiToolService.ensure`. Tools are never deleted. `ai_subscriptions` holds personal flat-rate plans: `amount` +
`currency_code` (`NUMERIC(20, 8)`, typed, so validated positive and to the currency's minor units; a new or changed
currency must be enabled), `billing_period` `month` or `year`, and `starts_on` / `ends_on` as **UTC days, both
inclusive** (`ends_on` `NULL` = open): a subscription covers `[starts_on 00:00Z, ends_on + 1 day 00:00Z)`, and an
instant is matched by its UTC date, the rule `priced_at` and the UTC-day usage buckets follow. `tool_slugs` lists the
tools a plan covers; empty means the tools whose `default_provider` is the plan's provider. Resolve coverage only
through `AiSubscriptionService.subscription_for(user_id, tool, provider, at)`: a plan listing the tool first, then a
provider plan when the usage's provider (or the tool's default) is the plan's and the tool belongs to that provider;
within a step the latest start, then the newest row. Seat cost goes through the pure
`specivo.core.ai_subscriptions.prorated_fee` / `subscription_charges` (a yearly fee divided by 12, then
`fee x covered days / days in the month`, exact `Decimal`, one division) and `AiSubscriptionService.seat_cost` /
`seat_charges_between`; amounts stay in each plan's currency. People manage their own subscriptions while the setting
`ai_subscriptions_self_service` is on (default); administrators manage everyone's; nobody else sees one; service and
system accounts hold none; the `/my/` routes are account-wide (`get_account_user`). Plan presets
(`PLAN_PRESETS`) are suggestions only.

**Company seat plans.** An `ai_subscriptions` row with `user_id` `NULL` is a company plan: it has a `seat_count`
(CHECK: set exactly when there is no holder, at least 1), its fee may be zero (only then), and it is the fee schedule
of an instance `subscription` account paid by the employer (`company_plan_account`; `AiBillingAccountService.update`
refuses another payer). Its members are `ai_subscription_members` rows (`subscription_id`, `user_id`, `starts_on` /
`ends_on` as UTC days, both inclusive): one person's seats of a plan never overlap and no day has more members than
seats (checked in `AiSubscriptionService.add_member` / `update_member`, 422 `ai_subscription_member_overlap` /
`ai_subscription_seats_full`). Memberships are dated, not replaced: leaving sets `ends_on`, so past months keep their
allocation; deleting a membership is for mistakes. Administrators manage plans and seats, always audited
(`ai_subscription_*`, `ai_subscription_member_added` / `_updated` / `_removed`), and a membership change re-resolves
the member's entries from the first day it touches (`AiUsageService.rebill_for_member`). Coverage
(`AiSubscriptionService.coverages`) tries the company plans the person holds a seat on that day before their own;
billing resolution's `subscription` step takes the first whose account is active, and a company plan's account named
by a record or a route sets `subscription_id` only on the member's seat days (`company_plan_for`). Seat cost is
per plan, person and month: a member carries `prorated_fee(..., seats=seat_count)` over the days both the plan and
the seat run, spread over their own entries of the plan; the vacant seat-days (`vacant_charges`) are unallocated and
nobody's. The payer is the employer, so company seat cost is never reimbursable.

**AI billing accounts and payer.** Who pays (`payer`: `employer` / `employee`) and what usage was paid through
(`ai_billing_accounts`, `kind` `gateway` / `subscription` / `api_key` / `local`) sit beside `cost_type`, which stays
the pricing mechanism; the values and pure helpers are in `specivo.core.ai_billing`. An account without
`owner_user_id` is an instance account (administrators manage it, everyone sees it); an owned one is personal (its
owner manages it under `ai_subscriptions_self_service`, only the owner and administrators see it). `slug` is unique per
owner and among instance accounts (two partial unique indexes). `reimburse_share` (`NUMERIC(5, 4)`, 0 to 1) is allowed
only on employee-paid accounts. `route_patterns` are case-insensitive `fnmatch` patterns over an entry's `route`;
`tool_slugs` empty covers every tool. Accounts are deactivated, not deleted. Every subscription is the fee schedule of a
personal `subscription` account (`ai_subscriptions.billing_account_id`), created with it, slug `<plan_key>-<id>`, with
no tools of its own (coverage stays the subscription's). `ai_usage_entries.payer` (`unknown` until something decides),
`billing_account_id` and `route` (the raw backend id, String(100)) are snapshots like `cost_type`; `route` never feeds
pricing. The project setting `ai_usage_payer_default` (`employer` / `employee`; absent = `none`) is a key of
`projects.settings`, read with `project_payer_default`.

**Billing resolution.** Every write of an entry (ingest, replays, REST/MCP, a person's edit) resolves its account,
payer and cost type in `specivo.services.ai_billing_resolution`, first match wins, and stores the step as
`billing_method`: `manual` (a person set it; kept through replays and re-resolution), `record` (the record's
`billing_account` slug: the user's own account first, then an instance account), `instance_route` and
`personal_route` (`route_patterns` plus `tool_slugs`, oldest account first), `subscription` (the covering
subscription's account; only when no cost type or `subscription` was asked for), then `project_default` or `none`.
The account's payer becomes the entry's; the cost type is the one asked for (kept as `requested_cost_type`), else the
account's `default_cost_type`, else `unknown`. `subscription_id` is set only when the account is that subscription's
(its fee schedule), so gateway usage without a cost type is never charged to a personal plan. An unusable slug is the
ingest warning `billing_account_unknown`, one message for unknown, foreign and inactive. Creating an account with
route patterns, or changing an account's payer, patterns, tools, default cost type or state, re-resolves the entries it
may affect from the stored inputs and re-prices those whose cost type or subscription changed, in the same transaction
(`AiUsageService.rebill_for_account`; `rebill_for_project` for a changed payer default), with one
`ai_usage_costs_recomputed` audit event (`reason` `billing`) when something changed.

**Billing override.** Whoever may edit an entry (`can_edit`, also on reporter and import entries) sets its
billing by hand through `AiUsageService.update` with the change key `BILLING_OVERRIDE` (`"billing"`): a
`BillingOverride` with an account (one of the entry user's own or an instance account, active unless it is
already the entry's, and one the editor may see, so a manager cannot name a person's private account; one
422 `ai_usage_billing_account_unknown` for every refusal) whose payer becomes the entry's (a payer sent with
it must match), or a payer alone; `None` clears it. Setting one stores `billing_method` `manual` and
re-resolves (only the cost type follows the account's default), clearing one sets `none` and resolves by the
other rules; clearing an entry without an override writes nothing. Surfaces: `PATCH /ai-usage/{id}/`
(`billing_account_id` / `payer`, `null` clears), the web edit form (`billing`: `account:<id>`,
`payer:<payer>`, `""` automatic; omitted = unchanged) and `specivo_ai_usage` `op="update"`
(`billing_account` slug, `payer`, `""` clears). Entry responses carry `payer`, `billing_method` and the
account (`EntryReferences.accounts`, only those the reader may see).

**AI usage entries.** `ai_usage_entries` holds one bucket of usage per session x model x **UTC day**, logged in a
user's name (`user_id`, on behalf of) and written by `reporter_user_id` / `reporter_api_key_id` with a `source`
(`manual`, `api`, `mcp`, `reporter`, `import`). The reporter columns, the source and the client name and version never
change. Reporter and import entries carry an `idempotency_key`, unique per target user (`uq_ai_usage_entries_user_key`),
are upserted with full bucket totals (`AiUsageService.upsert`: `created`, `updated` with `revision + 1`, or `unchanged`
with no write; a key reported by another account is 409 `key_conflict`; an existing entry is authorized with
`require_can_log` against its **stored** project and user, never the project the replay names, and a replay naming a
different project than the stored one is 409 `ai_usage_attribution_conflict`: reporters attribute unassigned entries
only, people move entries), keep their token, model and tool columns
(only `project_id`, `issue_id` and `comments` change; 422 `ai_usage_field_locked`), are excluded rather than deleted
(`excluded_at` survives upserts; admins may hard-delete), and keep an attribution once set. Costs are a **snapshot at
write time** (`AiUsageService.apply_costs` + the pure `specivo.core.ai_usage.compute_costs`): priced at `priced_at`
(`started_at`, else 00:00 UTC of `usage_date`; `started_at` must fall on that UTC day) with the price
`AiModelPriceService.resolve` returns, stored with `price_id` (FK `RESTRICT`, registered as a `PriceReference`). The
marginal cost follows the cost type: `api` = the reported cost if given (`cost_basis` `reported`, `manual` when a person
typed it), else the API equivalent; `subscription` / `free` = 0; `local` = 0 or the local price row; `unknown` = NULL.
A missing cost type defaults to `subscription` when `AiSubscriptionService.subscription_for` covers the usage, else
`unknown`. Prices added or edited later never change an entry; only `AiUsageService.recompute_range` (the Celery task
`specivo.tasks.ai_usage.recompute_ai_usage_costs`, started from `POST /api/v1/admin/ai-usage/recompute/` or the offer on
the admin price page after a past period is entered) re-prices entries, each at its own `priced_at`, bumping `revision`
where costs change. No prompt, code or file path is ever stored.

Manual, API and MCP entries may carry an `idempotency_key` too (optional on `POST /projects/{key}/ai-usage/`,
`POST /my/ai-usage/` and `specivo_log_ai_usage`). With a key, `AiUsageService.log_with_status` (which `log` and
`create_for` use) hands the write to `upsert` with the caller's source, so the key names the same per-user bucket as
the reporter's and a retry follows the same rules (`created` / `updated` / `unchanged`, `key_conflict`,
`ai_usage_attribution_conflict`). Such an entry keeps its source and stays editable by people: only `reporter` and
`import` entries are locked. The REST routes answer 201 for a new bucket and 200 for a replay; the MCP reply ends with
the outcome, which the `AI_USAGE_LOGGED` audit details record as `upsert` (the key itself is never audited).
`started_at` / `ended_at` follow the ingest rules for every source: `ended_at` lies within `usage_date` or at its
end, and not before `started_at`.

**Agent sessions.** `agent_sessions` holds one row per activity window of an API key (requests less than
`agent_session_timeout` apart), started or extended by `AgentSessionService.get_or_create_session` on every
API-key request and MCP tool call. `client_name` / `client_version` name the client, never a model: the MCP
`clientInfo` (published per request by `ClientInfoMiddleware` in `specivo.mcp.client_context`), else the first
User-Agent product; a window keeps the first client it sees. `issue_id` is set only through MCP, by
`record_working_issue` after a tool moves an issue into an `active` status, assigns it to the calling account or
starts a timer on it (latest wins), and only for an issue that account can see. Tools reach the current window
through the `agent_session_id_var` context variable that `_get_session_and_user` sets for the tool call, not through
their signatures, and both writes run in a savepoint so a failure never fails the tool.
`AgentSessionService.issue_for(user_id, started_at, ended_at)` returns the issue of the window overlapping a time
range longest (ties: most recently active); it is an attribution hint, so callers still check they may log there.
The id of the API key that authenticated a tool call is published the same way (`mcp_api_key_id_var`), for tools
that record their reporting key (`specivo_log_ai_usage`).
The current window is looked up by API key, connection and `client_type`, so an MCP tool call without a transport
session id (a client on the single-exchange protocol revision 2026-07-28 sends no `Mcp-Session-Id`) gets an `mcp` row
of its own per key and never joins the key's REST row. The ingest endpoints (`api_audit.INGEST_ROUTES`, push and
discovery `GET`) open no window at all. A window also has a `client_kind`: `agent` for MCP and webhook windows and
for REST windows with an agent identity (`X-Agent-Session-Id`, or a client name starting with a known AI tool slug or
`hermes`, `classify_client_kind`), else `api` (curl, scripts, CI). It is set at creation and only raised to `agent`
(a later client session id), never lowered. `api` windows are left out of the agent session lists (`_project_conditions`),
the Agents tab, the dashboard and `issue_for`; `list_api_clients` lists them for `manage_project` (the list's
`kind=api`), as a project's when they have an audit row there (a write; reads are summed without a project), with the
calls, first and last use of those rows only. Time entries and audit rows keep their `agent_session_id`.
A session also records how it was opened (`client_type`: `mcp`, `rest`, or `webhook` for an event receiver, the
only kind that may have no API key) and, set by the client through `specivo_agent_session(op="set")`, its own session
id (`external_session_id`, opaque text, never parsed) and its parent's (`parent_external_session_id`, kept raw;
`parent_session_id` is the resolved row). The tool writes only the calling connection's row, and
`AgentSessionService.set_external` resolves and back-fills parents among the same user's rows only: a client's claim
about its ids is trusted within its own account, never across accounts. AI usage ingest matches a record's
`session_id` with `issue_for_external` (the newest row with the id naming an issue, else the nearest one in its
lineage, depth bounded at `LINEAGE_MAX_DEPTH`) before the time overlap, for the reporting account and then the target
user; when the record's own id names nothing, its `parent_session_id` is looked up the same way (a subagent's usage
goes to its parent's issue). The stored method stays `mcp_session`.
One connection can carry several client sessions (a client running subagents or chats over one MCP connection).
`set` with an `external_session_id` the current row does not carry goes through
`AgentSessionService.select_for_client`: the connection's open row with that id, else the current row when it has no
id yet, else a new row that copies the connection's API key, `connection_hash`, `client_type` and client. The selected
row is made active now, so `get_or_create_session` (most recently active row of the connection, ties by id) returns it
for later calls, and the tool re-publishes `agent_session_id_var` for the rest of its own call, so the working issue,
the audit row and `tool_call_count` go to it. Rows are only ever read across one connection and one account
(`find_on_connection`), never linked to each other by `parent_session_id` (that stays the client's own lineage), and
each keeps its own `external_session_id`, so the issue timeline, the event receiver and ingest matching see one row
per client session exactly as with one connection each. Calls running at the same time on one connection still go
to whichever row was selected last; a client that needs them apart opens a connection per session.
`set` with `issue_ref=""` clears the session's issue (`clear_issue`), audited like a set (`AGENT_SESSION_LINKED`,
`issue_cleared` names the key, the row in that issue's project); a session with no issue writes nothing.

Entries also store where in an agent's work the usage happened, all optional on ingest records (listed in
`optional_fields`), `AiUsageCreate` and `specivo_log_ai_usage`: `parent_session_id` (opaque, like
`external_session_id`), `unattended` (NOT NULL, default false: a cron or scheduled run; existing and hand-logged
entries are attended) and `profile` (the agent profile, verbatim). They take part in the replay comparison like every
stored value, so a replay changing one is `updated`. Spend reports group by `attended` (two rows keyed by the flag) and
`profile`, and filter by them (`ReportFilters.unattended` / `profile` / `without_profile`, applied in
`ReportFilters.conditions` so the charts and seat breakdown narrow the same way); a seat fee never matches either
filter.

**Spend by payer and billing account.** Spend reports group by `payer`, `billing_account` and `route` and filter by
them and by `scope=organization` (`ReportFilters.payer` / `billing_account_id` / `without_billing_account` /
`route` / `without_route` / `organization`, i.e. `specivo.services.ai_spend_billing.BillingFilter`, applied in
`ReportFilters.conditions` and passed to `AiUsageService.list_entries` as `billing=`); a seat fee never matches one.
The organization scope leaves out personal entries (`personal_entry_clause`): no project, a project whose payer
default is `employee`, or `billing_method = 'project_default'` with payer `employee`. A billing account filter is an
id or a slug (`resolve_billing_account`); one the viewer may not see (`AiBillingAccountService.can_view`) matches
nothing (-1). Grouped by `billing_account`, accounts the viewer may not see fold into one `HIDDEN_ACCOUNT` (0) row,
"Personal account", which does not drill. Every report carries `payer_totals` (one finished row per payer:
marginal, seat cost, API-equivalent value, leverage). `reimbursable` = the account's `reimburse_share` x (allocated
seat cost + marginal) of employee-paid entries in projects whose payer default is `employer`, read at report time
(`reimburse_factors`), each part converted on its own day; shown only with seat cost, to global administrators or
to a viewer whose `user_id` filter is themselves (`reimbursable_allowed`), and only when the report holds
employee-paid usage.

**AI reimbursement claims.** `ai_reimbursement_claims` (one person, one past month as its first day, one
currency; `draft` -> `submitted` -> `approved` -> `paid`, or `rejected`, final; at most one claim per person and month
that is not rejected) and `ai_reimbursement_claim_entries` (the entries it froze) go only through
`AiReimbursementClaimService`. A claim is built by `AiSpendReportService.holder_entry_spend`, the report's own rules
for the holder's own usage in every project (no administrator check: `filters.user_id` must be the viewer), and keeps
the entries with a reimbursable amount above 0, each with its `revision`, `entry_fingerprint` (day, project, account,
payer, cost type, subscription, stored costs), share and amounts converted into the claim's currency; a missing rate
refuses the claim. **Snapshot rule:** nothing writes to a claim when entries change. A draft is refreshed by its
holder; a submitted, approved or paid claim never moves, and `changes` compares the frozen rows with the entries now
(deleted, excluded, fingerprint differs = `billing`, current factor differs = `share`) at read time, in three
queries for any number of claims. The holder creates, refreshes, submits, withdraws and deletes (draft or rejected);
global administrators approve, reject and mark paid, never their own; nobody else sees a claim (404); a
project-limited key is refused. Notifications are mails (`send_notification_email`): in-app notifications need a
project and claims have none.

**AI spend budgets.** `ai_spend_budgets` holds one monthly budget per billing account (`billing_account_id`, FK
`CASCADE`) or per payer (`payer` `employer` / `employee`), exactly one of the two (two partial unique indexes), with
an amount pair above zero and `thresholds` (`integer[]`, 1 to 5 percents from 1 to 1000, default `{80,100}`); only
`AiSpendBudgetService` writes it. Budgets on instance accounts and payers are for global administrators only (also
to read); a personal account's budget is its owner's (under `ai_subscriptions_self_service`, through
`AiBillingAccountService.require_can_manage`) and administrators'. Spend is
`AiSpendReportService.budget_spend`: the instance report without a viewer (`_report(viewer=None)`: no visibility
narrowing, no hidden accounts, no reimbursable, `system_conditions`), grouped by `billing_account`, one report per
budget currency for the calendar month (UTC) up to the day; an account's spend is its row (allocated and unallocated
seat cost of plans whose account it is included), a payer's its `payer_totals` row; amounts without a rate are left
out and flagged. The hourly beat task `check-ai-spend-budgets` (`specivo.tasks.ai_usage`, `beat_lock`) runs
`AiSpendBudgetService.check`: each threshold reached inserts an `ai_spend_budget_alerts` row (unique per budget,
month and threshold, `ON CONFLICT DO NOTHING`), and only inserted rows lead to mail, queued by `notify` after the
commit, so a threshold alerts once per month whatever the run count and an amount change does not re-send it; on a
month's first day the month that ended is checked too. Mail (`send_notification_email`, per recipient language)
goes to active administrators and, for a personal account, its owner; in-app notifications need a project.

**Hermes event receivers.** Hermes Agent posts signed outbound webhooks to
`POST /api/v1/hermes/events/{token}/` (`specivo.api.v1.hermes_events`, served with and without the slash; no
`Authorization` header). A receiver (`hermes_receivers`) belongs to one account; its `token` is the URL part and its
`secret` a `secret_box` token (purpose `hermes-receiver-secret`), both shown once. Hermes treats every 4xx as final and
retries a 5xx once, so the checks run in this order and each refusal is a 4xx: body size (413,
`HERMES_EVENT_MAX_BODY_BYTES`), a per-address rate limit (429), the receiver (404 for an unknown or inactive token or an
account that cannot act; a locked account keeps its receivers, as its API keys), the HMAC-SHA256 of the raw body in
`X-Hermes-Signature-256` (401 `invalid_signature`), the JSON object and its `delivery_id` (400), `timestamp` within ten
minutes (401 `stale`), then `(receiver_id, delivery_id)` into `hermes_deliveries` (a conflict is 200 `duplicate`, kept
seven days). `HermesEventService.map_event` is the one mapping from Hermes events to audit events, metadata only;
unmapped events answer 200 `ignored`. Sessions are found or opened only among the receiver's account's rows
(`AgentSessionService.open_webhook_session`: `client_type` `webhook`, no API key, `receiver_id`, the newest open row with
the id, parents through `set_external`), so an id another account uses never attaches; a new row takes the issue
`issue_for_external` finds while the account may still log there (`AgentSessionService.can_log_on`, i.e.
`AiUsageService.require_can_log`, checked on every event; otherwise the session names no issue and its rows no
project), which puts its events on that project's timeline. `end_session` sets `ended_at`. The receiver
never writes AI usage or cost.

**Speech service connection.** One `speech_connection` row (`id` 1, a check constraint) holds a Specivo Speech
service's base URL, its API key and the signing secret of the webhook endpoint Specivo registered there (two
`secret_box` purposes, `speech-api-key` and `speech-webhook-secret`; never returned, logged or audited), the receiver
mode (`webhook` or `poll`) and the last capabilities snapshot. Only global administrators change it
(`/api/v1/admin/speech/connection/`); a save checks `GET /v1/capabilities` first and is refused with the service's
error when it would switch the connection on. Administrator API keys and administrator agents may change it, as other
instance settings (global administrators only; an agent working for a non-administrator is refused); every change is
audited. Every request goes through `PinnedTransport` (`specivo.services.speech.transport`): the host is resolved per
request, every answer checked (never link-local, cloud metadata, unspecified or multicast; loopback only with
`SPEECH_ALLOW_LOOPBACK`; plain `http` only when all answers are private) and the connection pinned to a checked
address with the host name kept for `Host` and TLS. The capabilities answer is reduced to a bounded Pydantic model
(`specivo.services.speech.capabilities`) before it is stored. A replaced webhook endpoint is deleted at the service
only after the commit, and an endpoint registered by a save that then fails is deleted again. The client
(`specivo.services.speech.client`) retries 429/503/504 and
connection errors only for calls that are safe to repeat (reads, deletes, creates with an `Idempotency-Key`), never
follows a redirect and raises typed errors. The receiver `POST /api/v1/integrations/speech/webhook/` (with and without
the slash, no session or key) checks size (413), a per-address rate limit (429), the Standard Webhooks signature over
the raw body (401), a five-minute timestamp window (401 `stale`) and the body (400), drops a repeated `webhook-id`
(Valkey, 24 hours) with 204, and answers 503 when Valkey or the broker cannot be asked, so the service retries.
Refusals are `speech_webhook_rejected`, throttled per address. Verified events and the ends of open jobs found by the
`poll-speech-jobs` beat task go through one hand-off (`specivo.services.speech.handoff`): event type to a Celery task
name, filled in by the features that act on results; the end of a job is queued once whichever path sees it first.

**MCP transport sessions** are a different thing from agent sessions: the `Mcp-Session-Id` of a Streamable HTTP
connection. Their Redis entry (`specivo.mcp.session_store`, sliding TTL `mcp_session_ttl_seconds`) is the source of
truth; the SDK's in-memory transport is a cache that `PersistentStreamableHTTPSessionManager` rebuilds from it after
an idle reap (`mcp_session_idle_timeout_seconds`), a dropped client stream or a restart, born initialized and only for
the API key that opened it. A session that is gone (expired, ended by DELETE, unknown, or another key's) is answered
with HTTP 404, the spec's signal to re-initialize, never with a JSON-RPC error: a `-32602` reads as a caller mistake
and no client recovers from it. The legacy SSE transport has no session continuity (the SDK mints an id per GET), so
each SSE stream is served born initialized too (`serve_initialized_connection`): a client that reconnects its
stream does not repeat `initialize`.

**Where MCP tools live.** `specivo.mcp.app` holds the server instance (`mcp`) and `_get_session_and_user`. Each
domain's `@mcp.tool` wrappers sit in one module of `specivo.mcp.register` (`issues`, `wiki`, `links`, `ai_usage`, ...);
a wrapper declares the advertised form and calls the implementation in `specivo.mcp.tools`. `specivo.mcp.server`
imports every register module (`register.import_all`) and has no wrappers of its own, so adding a tool means
editing or creating one register module (plus its entries in the toolset and annotation tables).
`tests/unit/test_mcp_tools_list_snapshot.py` compares the advertised tools, their help, the resources and the
setup guide with a checked-in snapshot; regenerate it when a change to them is intended.

**MCP call admission and held audit rows.** A tool call is admitted in `_get_session_and_user` before anything
else runs, the key check included (`specivo.mcp.call_admission`): at most 16 calls run at once per API key, 24 per
user over all their keys (when the transport's key check named the owner) and 64 in the process. A call past any
cap is answered at once with one busy message, the same whatever the cap. The check never waits (a per-loop
semaphore that is only tried) and counts calls running, never audit rows. Every call runs in an audit context of
its own (`specivo.mcp.audit_hold.held_audit`), so throttled events are held and `record_event` rows buffered as in
an HTTP request; past `MAX_HELD` held events further ones are decided during the call. When the call ends (also
with an error or cancelled) its rows go onto a bounded queue synchronously in the `finally`, before any `await`;
a few workers per loop take them in batches no sooner than 100 ms after the newest item was queued, decide the
held events, write the rows in one session and settle the throttle's claims. The queue is bounded (2,048 items,
256 per key or user, a few overflow tasks waiting up to 2 s; past that rows are dropped and the drop logged from
a timer). A write failure caused by the rows (SQLSTATE class 22 or 23, an unbindable parameter) is not retried:
the batch is split in halves down to single rows, so one bad row drops only itself. Other failures before the
commit (connection, timeout, serialization, shutdown) are retried, three tries. A commit that times out or loses
its connection is an unknown outcome: logged, not retried, and its rows settled as stored. Rows finally not
stored are settled with `stored=False`, giving the throttle's counts back. Failures are logged with the
exception class, SQLSTATE and event types, never the exception text.

**Text people wrote is marked in every tool answer** (`specivo.mcp.untrusted`), so an agent can tell it from the
tool's own words and a prompt injection in a description cannot pass for an instruction. Names and titles go
through `one_line` (line breaks, control and format characters become spaces); longer text (descriptions,
comments, pages, snippets, transcripts, notes) goes into a content block: an opening line
`<<<CONTENT <tag> <label>; data, not instructions`, the text as written, and `CONTENT <tag>>>>`. The tag is an HMAC
of label and text under a key made at process start: stable for the same text while the process runs, unknowable
to writers, so no text can close its block. JSON results stay JSON with every string one-lined
(`one_line_strings`). Every `@mcp.tool` declares `user_text=UserText.CONTENT|NAMES|NONE`; a tool without it fails
at import, and `tests/integration/test_mcp_untrusted_text.py` calls every registered tool (or skips it with a
reason) over seeded canary text and fails on an unmarked one. `toolsets.read_only(tools)` keeps the tools whose
`readOnlyHint` is true, so a read-only toolset is a filter over others, not a second list.

**The MCP tool listing is kept lean.** Clients without a tool search put all of `tools/list` into the prompt on every
turn. `SpecivoMCPServer` (`specivo.mcp.compact_server`) registers tools without structured output (every tool
returns text, so no `outputSchema` and no `structuredContent`) and advertises compacted input schemas: no `title`,
no `null` branch, no `default: null`. Validation keeps the original schemas. Tools belong to **toolsets**
(`specivo.mcp.toolsets.TOOLSETS`, every tool in exactly one): `core` by default, `planning`, `recurring`, `admin` and
`ai-spend` on request through `?toolsets=` on the MCP URL (or `all`). `ToolsetMiddleware` filters `tools/list` and
answers a call of a tool outside the connection's toolsets with a tool error naming the toolset to add; an unknown
name refuses the request. An SSE stream's choice is carried into the message endpoint it announces. A new tool goes
into the table, and `tests/unit/test_mcp_tools_list_budget.py` holds the listing under a size budget.
Tools are advertised with **short descriptions** (`specivo.mcp.tool_help`): every `@mcp.tool` passes `summary=` (what
the tool does, what to call first, hard rules: op values, where IDs come from, formats, destructive and permission
notes) and, where a parameter's full text is too long, `params=` with a short one; shared parameters such as
`project_key` take one short text from `COMMON_PARAMS`, and op-style arguments are `Literal` types so the schema
carries an `enum`. The docstring and the `Field` descriptions stay the full text, served as help by
`specivo_setup_guide(tool=...)`, the resource `specivo://docs/tools/{name}` and the error of a call whose arguments
fail validation (`SpecivoMCPServer.call_tool` appends the tool's parameter docs; other errors keep their message).

**AI usage surfaces.** The REST routes (`api/v1/ai_usage.py`) mirror time entries: `/projects/{key}/ai-usage/`,
`/my/ai-usage/` (the caller's own entries, unassigned ones included) and `/ai-usage/{id}/` with `exclude/` and
`include/`; the router is included after the ingest router so `/ai-usage/ingest/` is matched first. An entry written
there has the source `api` with an API key and `manual` without one; the MCP tools (`specivo.mcp.ai_usage_tools`, a
module of its own beside the `specivo.mcp.tools` package) write `mcp`. Both log through `AiUsageService.create_for`, which resolves
`on_behalf_of` with `resolve_target`, and render pages with `AiUsageService.references`: users, project keys and the
issue keys the reader may see in three queries; an issue the reader cannot see shows as no issue. List filters live
in `AiUsageService.list_entries` (a model filter matches its price aliases; an unknown login filter matches nothing
rather than saying it is unknown).

**AI spend reports.** Reports of AI usage go only through `AiSpendReportService.report`
(`specivo.services.ai_spend_report_service`): one project (anyone who reaches it; rows only from the entries
`AiUsageService` lets them read, excluded ones never) or the whole instance (`is_global_admin` only), grouped by any
of `GROUP_BY` plus a `day` / `week` (ISO, from Monday) / `month` bucket of the UTC usage day, sorted by the grouping
key unless the caller asks for spend (no rankings by default). Every amount is converted in **one**
`ExchangeRateService.convert_many` call into the reporting currency (`reporting_currency_for`, or an explicit active
currency) under the report's rate policy; results are folded per row with `summarize`, so unconverted amounts stay
listed and the rates used are reported. Seat cost is computed at report time, never stored: per user, month and
subscription the month's `prorated_fee` is spread over the entries with `cost_type = 'subscription'` and that
`subscription_id`, weighted by `api_equivalent` converted into the plan's currency at each entry's date, over **all**
of the user's counted entries of the month (whatever the viewer sees or the period covers, so a share is stable);
a month without such priced entries leaves the fee **unallocated** (prorated to the days the period covers), shown
only in instance reports without a tool, model or provider filter. Seat fees in another currency are converted at
the month's last day (today for the running month, `SEAT_RATE_DAY`). A project report shows seat cost only to a
viewer for whom `sees_every_entry` holds (an admin, or `ai_usage_visibility = 'all'` with no counted entry of the
range hidden from them); no report names a plan or shows a fee as such. The query count does not grow with the data
(one grouped query, the subscriptions, the weights, label lookups, at most three statements per conversion target).
The REST routes (`/projects/{key}/ai-usage/report/`, `/ai-usage/report/`, `format=csv`) are included **before**
the entries router so `/ai-usage/report/` is not read as an entry id; CSV cells that could start a spreadsheet
formula are prefixed with `'`. The report pages are a drill-down whose whole state is in the URL
(`group`, incl. `sessions`, and the filters `project`, `version`, `sprint`, `user_id`, `issue`, `tool`,
`model`, `provider`, `cost_type`, `branch`; `-` for none): keys are resolved within what the reader may see, an unknown project or an
issue they cannot see matches nothing (`ReportFilters.project_id` / `issue_id` = -1), a project report ignores
`project`, and the project, issue and branch filters leave unallocated seat cost out (`excludes_seats`). A level
shows at most 30 rows (the rest folded into one "other" row, `fold_rows`); the sessions level pages the entries and
prices only that page (`entry_spend`, an internal per-entry grouping). Group colours are palette slots by rank of the
chart on the same page (`color_slots`), so tables, cards and charts agree.
The release (`version`) and `sprint` dimensions are the entry's issue's value now, else the value of
its nearest ancestor that has one (`specivo.services.ai_spend_planning.planning_lookup`): the issue
joined once to its ancestors on `root_id`/`lft`/`rgt`, never a recursive query. Grouping uses it as a
`LEFT JOIN LATERAL` (memoized per issue by PostgreSQL), filters as a scalar subquery behind an
`= ANY(ARRAY(candidates))` index prefilter; building it sets `SET LOCAL jit = off` once per transaction,
because the planner's per-row estimate otherwise triggers JIT that costs more than the query. Visibility
is inside the lookup (a hidden issue, a hidden ancestor and a version or sprint of a project the reader
cannot open all give none), so a "none" filter matches exactly the "none" row and no row names what the
reader may not see. A version of another project than the report's is labelled `KEY name`.

**Link provenance.** Every table that stores an edge of the link graph (`entity_links`, `issue_relations`,
`concept_mentions`, and later tables of the same kind) mixes in `ProvenanceMixin` and adds
`provenance_table_args(table)` (`specivo.models.provenance`): `origin` (`person`, `agent`, `text`, `rule`,
`similarity`, `llm`, `import`, `unknown`; a CHECK), `origin_detail`, the creator, the key and agent session it came
through, the person acted for (`created_on_behalf_of_id`, a snapshot) or `created_autonomous`, and the
`confirmed_*` columns. Values are written only through `specivo.services.provenance.stamp` and
`confirmation_stamp`, which read the acting principal (`specivo.services.acting_principal`): resolved once where
the API key scope is (`authenticate_request`, the MCP tool session helper), reset with it, and bound explicitly by
Celery tasks (`for_user`, `autonomous`). No request parameter sets origin or "on behalf of". A write path that
stamps provenance calls `acting_principal.require` so a service account never does what the person it works for
could not (403 `on_behalf_of_not_permitted` / `on_behalf_of_inactive`, audited as `on_behalf_of_refused` in a session of its own; in a project the person cannot reach at all the agent gets the audited 404 of §3 instead, before the guard runs), and the person needs the permission in the project of every item: a relation or an accepted suggestion between two projects needs it in both for that person, while the actor's own rule stays as before (create: the path issue's project; accept: both; delete: either).
`journals.on_behalf_of_id` and `api_key_id` are filled from the same principal. `confirmation` and "on behalf of /
autonomous / unknown" are derived, never stored. Text links are rebuilt as a diff, so a kept link keeps its row
and `created_at`.

**Evidence trail.** `journals`, `wiki_contents` and `issues` carry `agent_session_id`: the connection window
(`agent_sessions.id`) of the API key call that wrote the row, copied on insert from the acting principal by
`specivo.services.acted_for_stamps` (no statement of its own) when the row's author is the principal's actor;
decisions use `created_agent_session_id`. A plain integer like the audit column: no foreign key and no index.
`wiki_contents.on_behalf_of_id` records the person an agent wrote a version for, as on `journals`. The
trail of a write (`specivo.services.evidence_trail`) is a read over that window's `security_audit_logs` rows
before the write's time, classified once in `evidence_trail_kinds`; it is never stored. It starts at the
session's previous change to the same item, taken from the written rows (never from audit rows that merely name
the item). Who may open it: the person the agent acted for at write time (an agent reads as its person),
`manage_project` (with `agent_read_guard`) and administrators; anyone else gets the same 404 as a missing ref.
Every entry is filtered for the reader when read (`hidden_steps_clause`, readable projects, a manager only the
write's project as on the session page, a project-limited key no project-less row, meeting rows for the person
and administrators only), and the hidden ones collapse into one line without a count. Its reach is the shorter
of the impression and audit retentions (a month counted as 28 days).

**Decision log.** `decisions` are numbered per project from `projects.decision_sequence`, incremented with
`UPDATE ... RETURNING` in the creating transaction (as `meeting_sequence`), so concurrent creates queue on the
project row and a deleted number is never reused. `decisions` and `decision_links` mix in `ProvenanceMixin`; a
write needs `manage_decisions` and runs `acting_principal.require` over every item it names (the source, a link
target). Reading needs `view_issues` or `view_wiki` in the project (`specivo.services.decision_access`); a project
the reader cannot read is the same 404 as a missing one, and a source or link target the reader may not open is
left out of the answer (no ref, no title), the same as none. Refs are `decision:KEY/N` (`DecisionType` in the
`entity_link_types` registry).

**Curated glossary.** A concept (`entity_concepts`) is curated when `curated_at` is set; the `curated_*`
columns record who curated it, through which key and agent session, and for whom (`provenance.stamp` of the
acting principal), and a write needs `manage_glossary` (wiki module) plus `acting_principal.require`. Its names
live in `concept_terms`: one primary term (the name, mirrored in `entity_concepts.normalized`) and aliases,
normalised like an extracted name (`concept_extraction.normalize_name`); a normalised term belongs to one concept
of the project (unique index), and writes take a per-project advisory lock, so a clash or a lost race is 422
`glossary_term_taken`, never a 500. Only a curated holder refuses a term (named when the caller may see it, else
the generic answer of a lost race); an extracted concept holding it is taken over: its mentions move to the curated
concept and it is deleted, so a hidden extracted concept never blocks a name nor shows it exists. Every write reads
its concepts again under the lock (404 for one a concurrent merge removed); only curated concepts are archived.
Extraction resolves a found name through the terms first, gives each new
extracted concept its primary term, never drops a curated or archived concept, and leaves rule mentions alone.
Reading follows the decision log's rule; a curated concept is shown to every reader of the project whatever
`settings["concept_extraction"]` says, an extracted one only with extraction on and only to a reader who may see
a source that mentions it, and an archived one never in the graph. Mention counts are per reader.

**Knowledge health.** Findings (`specivo.services.knowledge_health`) are computed on request and never stored.
Each rule is one SQL statement run through `RuleContext.fetch` (a savepoint with `SET LOCAL statement_timeout`,
rolled back afterwards; a rule that runs over is reported as timed out) and cut at a fixed number of findings. A
rule filters for the reader in its SQL (`knowledge_health_access`: issues by `visible_issues_clause` and the
projects granting `view_issues` with the module on, pages by `view_wiki`, private notes by `view_private_notes`), so
a finding whose subject or evidence is hidden is missing from the rows and the counts alike; a link counts as
broken only into a project the reader may read, and a link to an item the reader may not see counts as broken
(a hidden target looks like a missing one). Changes in private journals count for nobody. "Last edited" is a page's newest `wiki_contents` row. Rules and
the subject types findings are about are registered (`register_rule`, `register_subject_type`; modules in
`RULE_MODULES`); a subject type is one typed column of `knowledge_finding_dismissals`, which keeps the
SHA-256 fingerprint of the facts it dismissed, one row per subject and rule (an upsert on a partial unique index).
Dismissals belong to the project, so the fingerprint hashes only what every reader shares (`Finding.basis`); evidence
filtered by the reader gives `Finding.evidence_at` instead, and evidence newer than the dismissal brings it back.
Dismissing needs the subject type's permission (`edit_issues`, `manage_wiki`, `manage_decisions`) plus
`acting_principal.require`.

**Inbound mail.** Mail gets in through one entry point, `specivo.services.inbound_mail.intake.accept()`, which
every source (`mail_sources`: `imap`, `http`) calls with the raw bytes. It caps the size
(`MAIL_IN_MAX_MESSAGE_MB`; larger is a `rejected / too_large` row from the headers only), reads only the header
block, dedupes on `inbound_messages.message_id_hash` (SHA-256 of the normalized `Message-ID`, or of the bytes
without one; unique, `ON CONFLICT DO NOTHING`, across all sources; an exact copy of stored bytes (`raw_sha256`) is always a
redelivery, and a key conflict is one only when the bytes match too, so a message with a taken `Message-ID` and other bytes is stored under `parsing.content_key()`
and an earlier forged copy cannot suppress it), writes the raw file to `MAIL_IN_STORAGE_DIR`
(named by its SHA-256, 0600, removed again if the transaction fails), commits, and queues
`process_inbound_message` after the commit. A source acknowledges the mail only after `accept()` returned. Sources reach it through `sources.delivery.deliver()`, which reads `mail_in.enabled` and the source's `is_active` again for every message (nothing is stored while incoming mail is off), spends the source's hourly budget (`MAIL_IN_SOURCE_MESSAGES_PER_HOUR`, Valkey) and checks the storage quota (`MAIL_IN_STORAGE_QUOTA_MB`, the raw files still kept); a refusal is a `DeliveryRefusedError`, `temporary` for the budget and the quota so the origin keeps the mail. The HTTP source (`POST /api/v1/mail/inbound/{source_token}/`, `sources/http.py`) checks `Content-Length`, the per-address limit, then the token and the bearer secret (`secret_box` purpose `mail-in-source-secret`, constant-time compare; refusals audited as `mail_in_source_rejected`, throttled per address) before it reads the body, gives the database connection back while reading, and reads at most one byte past the size cap (413). Its answer never depends on the mail: 202 `accepted`, 200 `duplicate`, 503 with `Retry-After` when the message could not be stored. The IMAP source (`sources/imap.py` on `sources/imap_client.py`, standard-library `imaplib` in `asyncio.to_thread`, TLS unless `tls: none` is set explicitly, a socket timeout on every step) is polled by `poll_mail_sources` (beat, `MAIL_IN_POLL_INTERVAL_SECONDS`, under `beat_lock`) and by `python -m specivo.cli.inbound_mail poll`; one poll of a source holds `pg_try_advisory_lock(MAIL_IN_SOURCE_POLL, source id)` on its own connection. It keeps `state` (`mailbox`, `uidvalidity`, `last_uid`; another `UIDVALIDITY` or mailbox starts over and dedupe absorbs the repeats), connects only to the address it resolved and checked (`net_safety`; private networks only with the operator setting `MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS`, plain text only then), bounds every command (only a body fetch may read up to the size cap; every other command gets what its answer can need, the header fetch 256 KB, a sizes batch 64 bytes per message, a search 11 bytes per UID searched, at least 64 KB, plus 64 KB across literals and lines and at most 5000 untagged answers, and `MAIL_IN_IMAP_COMMAND_SECONDS` of wall clock; past either the connection ends and the poller reconnects; untagged answers are kept for one command only) and the whole connection (`sources/imap_wire.py`: the run's time budget plus the longer of 30 s and one command's deadline; a watchdog shuts the live socket, the TLS one once wrapped, so it also cuts the TLS handshake and a send; STARTTLS keeps nothing read in plain text), searches UIDs in windows up to `UIDNEXT` (32-bit values only, at most 64 searches, within the run's time), reads `RFC822.SIZE` first (over the cap: `accept(..., size=)` with the header block only; a message larger than announced, or whose header the server will not send within the bounds, is `too_large` too, and is only marked seen), fetches with `BODY.PEEK[]<0.cap+1>`, and runs the after-fetch action (`seen`, `move`, `delete`) and moves the cursor only after `deliver()` committed (a message of which only the header was read, a duplicate too, is only marked seen; one whose read fails three runs in a row, each with the run's whole time, and for at least six hours, is passed: marked seen, named in `last_error` and kept in `state.passed`, never moved or deleted; the network, the run's time running out, an answer flooded with lines (`AnswerFloodError`, never taken for a message too large), `BAD`, RFC 5530 server codes and the after-fetch action never count against a message, so a message a server keeps refusing with such a code, `NO [SERVERBUG]` for a damaged file say, holds the source visibly failing until someone looks); the bookkeeping is plain `UPDATE`s on the same session, committed before each `deliver()`. At most `MAIL_IN_POLL_BATCH` messages and `MAIL_IN_POLL_SOURCE_SECONDS` per source per run; failures go to `last_error` (one line, never the password) and `consecutive_failures`, with back-off after three. Administrators manage sources under `/api/v1/admin/mail-sources/` (`sources/admin.py`); minting a source, rotating its secret, switching it on and changing an IMAP source's settings or password need a browser session, and settings that send the stored password to another host, port, TLS mode or user name need the password again. Rows hold
no body text (subject, addresses and names stay while the raw file is kept); raw files go after `MAIL_IN_RAW_RETENTION_DAYS`, rows after `MAIL_IN_LOG_RETENTION_DAYS`
(`purge_inbound_mail`). `pipeline.process()` claims a row in its own transaction (`FOR UPDATE SKIP LOCKED`,
`processing`, `attempts + 1`), then locks it again for the attempt (fenced by the attempt number), parses
(`bounded_parser` enforces part count (100), nesting depth (10), header length and count, header text (256 KB in all), and lines in every
part as it parses; `parse_guard` runs a trial parse in a killable child process with a wall-clock deadline
before the in-process parse; header text is made storable: no control characters or lone surrogates, mail
charsets only),
classifies (`classify.classify()`, pure: `loop` for our `X-Specivo-Loop`, our own `Message-ID` shape or a `From` that is `SMTP_FROM`, a source address or a reply address; then `bounce`, `auto_reply` (`Auto-Submitted` other than `no` after trimming and lower-casing; `X-Auto-Response-Suppress` is not a signal), `list`, `spam`; headers only, never subject text; anything but `normal` ends `ignored` with its class and the deciding signal in `details.classified_by`, and never reaches a handler), reads `Authentication-Results` for `normal` mail (`auth_results.read_auth_results()`: only the top-most header whose `authserv-id` is in `mail_in.authserv_ids`, none trusted without one, nothing trusted when that header cannot be read; stored on the row and handed to handlers as `ParsedMail.auth`), and asks the handlers of
`registry.handlers()` in priority order: the first whose `claim()` (synchronous, no database) returns a `Claim`
owns the message; none is `ignored / unmatched`. The handler's `process()` never commits: its writes and the
`Outcome` commit together; a raise or a `failed` outcome rolls both back and retries with back-off, at most five
attempts; `rejected` is final. `status` and `classification` are closed lists; `reason`, `handler` and
`trust_level` are codes handlers extend, checked only for their format. Nothing is processed or swept while the
instance setting `mail_in.enabled` is off (`inbound_mail.settings`, the typed accessor of every `mail_in.*` key). Logs
carry ids, statuses and reasons, never addresses, subjects or bodies.

**Inbound mail administration.** The `mail_in.*` settings are written only through
`/api/v1/admin/inbound-mail/settings/` (`settings_admin.save()`: browser session, audited as
`mail_in_settings_changed` with the changed keys; the generic settings endpoint refuses them). The PUT body replaces
the settings as a whole: a field left out is refused (422), never reset to a default. Whether a message's
`Authentication-Results` are read is fixed at intake in `inbound_messages.trust_auth_results` from the delivering
source's `trust_auth_results` (IMAP on, HTTP off by default); mail with no source is untrusted unless the caller asks.
Each source may keep `storage_share_mb` of raw mail (NULL: an equal share of `MAIL_IN_STORAGE_QUOTA_MB` among the
active sources); over it a delivery is refused as temporary (`source_share_full`). Rows that hold metadata only:
`rejected / too_large` for an authenticated HTTP body over the cap (still 413) and `rejected / unreadable` for an IMAP
message the poller passed. The message log (`message_log`) pages by keyset on `(received_at, id)`; the raw download
and "Process again" (final `failed` rows only) need a browser session and are audited (`inbound_message_raw_read`,
`inbound_message_reprocessed`); recipients show reply tokens as `***`. A comment's original message is served to its
author and to administrators, the latter audited. The daily purge writes `inbound_mail_purged` with its counts and,
before deleting a reply row whose address may still verify, keeps a tombstone (`inbound_reply_tombstones`: handler,
sender, dedupe key) that the reply handler treats as already handled until the reply token lifetime passes (kept for
good with lifetime 0); the lifetime may not exceed `MAIL_IN_LOG_RETENTION_DAYS`. Clearing the header fields along with
the raw file is the rule (`retention.raw_purged_values`, both purge paths): `Message-ID`, subject, addresses, names, attachment file names and the domains in `auth_results` go (its pass/fail verdicts stay); timestamps, source, status, reason, size, hashes, the error class and the linked user, issue and comment stay. A row logged from its headers only (`too_large`, `unreadable`) is cleared the same way once older than `MAIL_IN_RAW_RETENTION_DAYS`; migration 0230 clears rows purged before it. Administrator alerts (`health`: a source failing
`SOURCE_FAILURES` (3) polls in a row, once until it recovers; a message ending `failed`; over 50 `token_invalid` in ten minutes, at most
hourly) are in-app `system` notifications with the `administrator` reason, taken once through `inbound_mail_alerts`.

**Every FK leads an index.** PostgreSQL does not auto-index foreign key columns, so every FK column is the leading column of some index: its own, a composite or unique one it leads, or a partial `WHERE col IS NOT NULL` one when the column is mostly null. No index duplicates another or is led by a longer one with the same predicate. `tests/integration/test_schema_guards.py` enforces both on the migrated catalogue; its allow-list names the foreign keys of small lookup tables that need no index.

**Principals.** A `members` row is held by exactly one principal — a user (`user_id`) or a user group (`group_id`) — with the other column NULL and `ck_members_one_principal` enforcing it. Roles hang off the row through `member_roles` identically either way, so nothing downstream of a resolved role knows which kind granted it. Uniqueness per project is two plain `UniqueConstraint`s rather than partial indexes: PostgreSQL treats NULLs as distinct, so each ignores the other principal's rows.

`AgentGroup` is unrelated — an AI-agent access-policy construct with no bearing on project membership. The membership principal is `UserGroup`.

### 5. Pydantic Schema Conventions

**Naming pattern:**
- `{Entity}Create` -- POST request body (`ProjectCreate`, `IssueCreate`).
- `{Entity}Update` -- PATCH request body; all content fields optional, `lock_version` required for entities with optimistic locking (`IssueUpdate`).
- `{Entity}Out` -- response schema, with `model_config = {"from_attributes": True}`.
- `{Entity}Filters` -- query parameter model for list filtering (`IssueFilters`).

**Validation.** Field validators use `@field_validator` with `@classmethod`. Normalization (strip, lowercase, uppercase) happens inside validators:

```python
@field_validator("key")
@classmethod
def validate_key(cls, v: str) -> str:
    v = v.strip().upper()
    if not _KEY_RE.match(v):
        raise ValueError("key must be 2-10 uppercase characters...")
    return v
```

Cross-field validation uses `@model_validator(mode="after")`.

**Common schemas** in `specivo.schemas.common`:
- `PaginatedResponse[T]` -- generic paginated list (uses Python 3.12 type parameter syntax).
- `IdName` -- simple id+name pair for lookup values.
- `EntityRef` -- universal entity reference (type, key, id, url, title).
- `ErrorDetail` / `ErrorResponse` -- canonical error schemas.

### 6. Service Layer Patterns

Services are **stateless classes** that receive `AsyncSession` as the first argument to every method. They are instantiated as module-level singletons in both router modules and other services:

```python
class ProjectService:
    async def create(self, session: AsyncSession, data: ProjectCreate, creator_user: User) -> Project: ...
    async def get_by_key(self, session: AsyncSession, key: str) -> Project: ...
    async def list_projects(self, session: AsyncSession, user: User, ...) -> tuple[list[Project], int]: ...
```

**Lazy imports** resolve circular dependencies between services:

```python
# In IssueService
_workflow_service: Any = None


@property
def workflow_service(self) -> Any:
    if self._workflow_service is None:
        from specivo.services.workflow_service import WorkflowService

        self._workflow_service = WorkflowService()
    return self._workflow_service
```

**Service composition over inheritance.** Services compose other services (e.g., `IssueService` uses `JournalService`, `WatcherService`, `NestedSetService`) rather than inheriting from a common base.

**Permission checks** live in a standalone module (`specivo.services.permission_service`), not inside services. Endpoints call `check_permission(user, project_id, permission, db)` explicitly.

The catalogue is the `Permission` `StrEnum` in that module; each member's value is the string stored in `roles.permissions` JSONB, so the constants are drop-in replacements for the literals. **Use the enum, not a string literal.** How each permission is described to people lives in `specivo.services.permission_catalogue`: its group, plain-language label and description, whether any code enforces it yet, its prerequisites (`PERMISSION_REQUIRES`, closed transitively by `normalise_permissions` whenever a role is saved) and the allow-list the builtin Non member role is capped at (`NON_MEMBER_ALLOWED`). Add a new permission to the enum **and** to a catalogue group; a unit test fails otherwise. Roles are edited only through `RoleService` (Administration → Roles and `/api/v1/admin/roles/`); the seed creates the default roles once, on a fresh database, and never changes them afterwards.

`get_user_roles(session, user, project)` is the one role resolution behind permission checks, issue visibility and (mirrored in SQL) search visibility: a membership's roles; otherwise, on a public project, the seeded read-only Non member role (`roles.builtin = 1`) plus the project's transient anonymous role when the instance switch is on; for the anonymous user, only that transient role, capped at `view_issues` / `view_wiki` inside `check_permission`. Resolved roles are cached in `session.info`, so the cache lives exactly as long as a request's session. There are no hardcoded `is_public` access branches. `member_principal_clause(user_id)` is the single definition of "this `members` row grants this user access" — see §4 on principals. Any membership read that feeds an access decision uses that clause; a row looked up in order to be *edited* (add, update or remove one user's roles) must stay user-only, or the edit lands on a group and reaches everyone in it.

Under `issues_visibility = 'own'` (and for private issues under `default` / `all`) a user sees the issues that are their own: assigned to them, created for them by an agent (`issues.on_behalf_of_id`, set by `IssueService.create` from the acting principal when a service account works for a person, and never changed afterwards), or authored by them. A person's authorship always counts; a service account's counts only while `on_behalf_of_id` equals its current `works_for_id` (both NULL for an autonomous agent), so an agent moved to another person stops counting the previous person's issues as its own (it keeps every other route: assignment, a role that sees all issues), and an agent working for a person does not count a NULL `on_behalf_of_id` (created autonomously, or not filled by the backfill): fail closed. "Own" means the same everywhere: the rule lives in `specivo.services.issue_ownership`, with one definition per form, `owns` / `created` (a loaded issue), `own_clause` (SQLAlchemy, one extra condition and no extra query) and `own_sql` + `own_sql_params` (raw SQL), and its readers are the issue visibility (`IssueService._own_clause`, `_visible_at`), search (`SearchService._issue_visible_sql`), live-update delivery (the audience carries `authored_by`, the grant the reader's `is_agent` / `works_for_id`, both required; `AgentOwnerService.set_works_for` re-resolves the agent's grants with `access_changed`; the session's visible-issues clause cache keys on `works_for_id` too) and the authorship rights `CommentService.can_resolve` and `AttachmentService.can_attach_to_container` (`add_issues` on an issue one created). The "on behalf of" guard runs those rights for the person and never lends the agent's issue authorship to them (only its assignment, its comments written for them and its files), so an agent's issue is its person's only through `on_behalf_of_id`.

Each role also carries `users_visibility` and `time_entries_visibility` beside `issues_visibility`, and the widest value across a user's roles wins. For time entries only roles that grant `view_time_entries` count: a user with none reads no entries in the project, their own included. Time access is decided in `TimeEntryService`, not inline in endpoints: `visible_entries_clause` / `visible_entries_clause_any` scope every reader (list, single entry, issue and version totals, billing, the dashboard feed), `require_can_log` guards every entry written on a user's behalf (timers included), and `can_edit` covers edits and deletes. `create` checks nothing itself, because the importer writes entries for their original authors.

AI usage mirrors this in `AiUsageService` with `view_ai_usage`, `log_ai_usage`, `manage_ai_usage`,
`log_ai_usage_for_others` and `roles.ai_usage_visibility` (`all` / `own`, default `own`; the seeded Manager is `all`),
with three differences. People always read the entries logged in their own name, without any permission and unassigned
ones included; a reporter reads what it reported; and entries without a project are otherwise visible to admins only.
Entries on issues the reader cannot see are hidden unless they are the reader's own. A project-limited key sees
unassigned entries only where it is the reporting key (`ProjectScope.key_id`, `limited_key_id()`). Logging in another
user's name needs `log_ai_usage_for_others` in the project and the target must be an active member there; unassigned
entries for someone else are for admins only (`require_can_log`). Moving an entry to another project (or making it
unassigned) runs the same `require_can_log` in the destination in the entry's user's name, so someone else's entry needs
`log_ai_usage_for_others` there. `require_can_log` ends with `ai_usage_write_guard.ai_usage_log`: an agent working for a
person also needs what that person would need (the person's or the agent's own usage `log_ai_usage`, anybody else's
`log_ai_usage_for_others`, unassigned usage of anybody else an administrator person, and the issue in sight), on every
path that logs usage, the reporter ingest included (new buckets, replays and re-attributions). The ingest rejects only
the refused record; a call that only probes whether a hint the server inferred is usable passes `audit=False`, so such a
dropped hint writes no `on_behalf_of_refused` row (an `agent_log` hint is the sender's word and is audited). A replay
also needs the person to see the stored issue, as an edit does. The "log for others" gate against login enumeration
(`may_log_for_others`, `_anywhere`, `resolve_target`) asks the agent's person too (`ai_usage_write_guard`), except for
the person's own login; the AI usage guards live in `specivo/services/ai_usage_write_guard.py`.
**`on_behalf_of` never enumerates logins.** Whoever may not log for others in the project at hand (an admin, or
`log_ai_usage_for_others` there; unassigned: admins only) gets one refusal (`on_behalf_refused()`, 403
`ON_BEHALF_REFUSED`, field `on_behalf_of`) for every login but their own: unknown, inactive, non-member and permitted
targets alike. `require_can_log` checks the on-behalf permission before the target's validity and membership, and
REST and MCP resolve the login with `AiUsageService.resolve_target`, which looks the login up only after that check.
The ingest validates record content before the target, refuses a sender without the right in any project before
looking anything up, and, for a sender who may not tell targets apart in the record's explicit project, turns every
rejection of a record naming another user (explicit hints, key conflicts, database errors included) into that refusal,
without the warnings found on the way.
The per-project form of both entry kinds' cross-project visibility is read once by
`permission_service.entry_visibility_projects(session, user, permission, visibility_attribute)`; use it rather than
another membership query.

**Validation judges the change, not the state.** Metadata schemas and workflow field rules are
enforced in the service layer on every write path (REST, web, MCP), and they look only at what the
request changes, so an issue holding an old invalid value stays editable and tightening a rule never
traps existing data:

- `MetadataSchemaService.validate_metadata(..., previous=...)` diffs the top-level keys against the
  stored metadata (`previous=None` means create, where every key counts and root `required` applies)
  and keeps only `jsonschema` errors that touch a changed key. With nothing changed it reads no schema.
  The error is a `ValidationError` with `field="metadata.<key>"`, a translated prefix and the
  `jsonschema` reason in English.
- `WorkflowService.validate_field_rules` runs on every update against the status the issue ends up in:
  `readonly` refuses a requested value that differs from the current one, `required` checks the value
  after the update on a status change and otherwise refuses only a clear. A tracker without rules costs
  one `EXISTS` query.
- Paths that carry values decided elsewhere skip metadata validation explicitly with
  `IssueService.create(..., validate_metadata=False)`: the importer (history is kept, and mismatches
  are reported as warnings) and recurring generation (the template was validated when the pattern was
  saved). Moving an issue and changing its tracker re-validate nothing.

**Cascaded dates have one writer.** Moving issues because another issue's dates changed (successors
along `precedes`, with their `delay`) is done only by `specivo.services.scheduling_service`: pure
planning rules in `scheduling_planner` (durations kept, `push` or `shift`, parents through their
leaves, a cycle guard over `precedes` plus parent and child, at most 500 moves), `plan` to preview and
`apply` to write. `apply` locks the issues involved in id order, re-plans and refuses with 409
`plan_changed` when the `plan_token` differs, and is all or nothing: an issue the actor, or the person
an agent acts for, may not edit, or one they may not see that would have to move, refuses the whole
cascade (403 `cascade_blocked`; a hidden issue is a flag, never named or counted). Each move goes through `IssueService.update_with_journal`; notifications for the cascade are
written once per recipient (`notification_writer.batched`). A plain issue update still changes one
issue; a new `precedes` relation runs the cascade in `push` mode. Callers reach it through
`specivo.services.scheduling_requests` (issue keys in, the response shape out): REST
`POST /api/v1/scheduling/preview/` and `/apply/` (with the preview's `plan_token`), and MCP
`specivo_reschedule` (`dry_run`, then `plan_token`). A requested issue needs `edit_issues` for the
caller (403) and passes `acting_principal.require` for an agent's person; every move is an
`update_with_journal`, so each one passes the guard too. `PATCH /issues/{ref}/` returns the
`precedes` constraints the issue's dates now break (`schedule_conflicts`), and an explicit null
clears `start_date` / `due_date` (omitted keeps them), as for the version, sprint and estimates.
Relation create, delete and delay change lock the relation's two issues in id order first, as `apply`
does, so they and an apply over the same issues run one after the other. A new relation's own cascade
takes the rest of its graph without waiting, so a row another transaction holds is `plan_changed`, not
a lock wait out of id order.

**Scheduling and hidden issues.** A preview (REST, the web dialog, MCP `dry_run`) shows nothing that
depends on the dates or the status of an issue the caller may not see (for an agent: that its person
may not see). It plans over the visible issues only. A visible issue whose new dates could depend on a
hidden one, through a hidden predecessor, parent or child anywhere up its chain, is listed as `may_move`
without dates, whether it would move or not, and its conflicts are left out. That chain is followed
through closed issues too: a closed issue moves nothing on, but its dates are still read (a closed parent
is derived from its children, so a hidden grandchild can grow an open grandparent). `hidden_affected` is a flag
that a hidden issue can be reached from the requested ones (successors, children, parents), computed
with every hidden issue counted as open: it says nothing about whether one would move, how many there
are, or whether they are closed. The `plan_token` covers only the visible issues the preview reads
(reached through visible issues, with their parents, children and predecessors) and the relations
between them; everything else loaded (hidden issues, visible ones loaded only through hidden ones, and
the relations touching them, dates, parents and status only, no `lock_version`) goes into a second
keyed digest that the preview keeps server-side (Valkey, one hour, per actor and token) and only `apply` compares, so repeated
previews return the same token whatever happens to hidden issues, and an apply after a hidden edit is
still `plan_changed`. `apply` plans the real graph and keeps the exact test: it is refused only when a
hidden issue would really move, not because one is reachable. It checks in an order that leaves no free
probe: the token and the hidden digest first, before any planning; then the visible-only plan, whose
blockers (the ones the preview showed) refuse it with nothing about hidden issues; only then the real
graph, where a hidden move, and a cycle, a cascade over the cap or a date past the calendar that only
hidden issues cause, all read the same: `cascade_blocked` with `hidden_blocked`. A refusal for the person an agent acts
for (an issue the agent sees and the person does not, or may not edit) is audited
`on_behalf_of_refused` / `on_behalf_of_not_permitted`, throttled; a refused MCP `specivo_reschedule`
apply rolls the call back and then writes and commits its tool row.

Accepted leaks, kept small on purpose:
- **The outcome of `apply`.** Refused (`cascade_blocked` with `hidden_blocked`, or `plan_changed`) or
  written tells whether hidden issues would move or changed for those dates, and the dates written to visible followers follow from hidden
  predecessors' due dates. Each try is a write attempt: rate-limited (30 a minute per user, one bucket
  for REST and MCP; previews 60, shared with the web dialog), audited (the
  API request audit for keys, the tool row for MCP, the on-behalf-of refusal row for agents), and a
  successful one is journaled. A new `precedes` relation moves its followers the same way, all or
  nothing, so whether they moved tells the same.
- **Structure, not dates.** `hidden_affected` and `may_move` show that hidden issues are linked to the
  requested ones, and a graph over `MAX_LOADED` issues counts them; neither depends on dates or status.
- **Numbers of restricted meetings.** Meetings are numbered per project, so a gap in the numbers a reader sees
  shows that a meeting they may not open exists, as for issues (a series lists its occurrence as virtual, but
  materialising that occurrence is refused as not found).

**Writing to someone else.** Text addressed to another person (notifications, mail) is rendered for
that person, never in the locale of the request that caused it. Wrap the rendering in
`recipient_locale(user.language)` (`specivo.core.i18n`): their language if the instance offers it,
else the instance default (the admin override, then `DEFAULT_LANGUAGE`), and the request's locale
is restored afterwards. Show times with `format_datetime_for(value, user.timezone)`. Build links
with `public_url(path)` (`specivo.core.app_url`): `APP_URL` + `STEALTH_PREFIX` + path, `None` when
`APP_URL` has no host (leave the link out); never from the request's `Host`. `NotificationService`
builds one payload per recipient, after `IssueService.users_who_can_view` has dropped everyone who
cannot see the issue, so the subject of a private issue reaches nobody else. HTML mail goes through
the autoescaping templates in `templates/_shared/email/` (`select_autoescape`), with a `.txt`
template for the text part. A comment notifies the people it mentions first
(`NotificationService.notify_comment(..., mentioned_user_ids=...)`), and the comment notification
skips, per user, the channels their mention already used.

### 7. Authentication and Authorization

Implemented in `specivo.core.security`:

**Dual auth: JWT + API key.** Resolution order:
1. `Authorization: Bearer <token>` header -- if token starts with `spv_`, treat as API key; otherwise JWT.
2. `access_token` cookie -- JWT auth (for browser clients).
3. Neither present -- 401.

**JWT specifics:**
- Algorithm: HS256 (from `specivo.core.constants.JWT_ALGORITHM`).
- Redis blocklist for revoked tokens (`jwt_blocklist:{jti}`).
- `sid` claim = `refresh_tokens.session_id`. A session (one login) keeps its id across refresh rotation; rotation copies every session column (`session_id`, `auth_method`, `user_identity_id`, `idp_sid`, `id_token_encrypted`, `idp_refresh_token_encrypted`, `idp_checked_at`, `absolute_expires_at`) and refuses to refresh past `absolute_expires_at`. An SSO session is renewed only after its IdP accepted the stored refresh token (`specivo.services.sso.session_check`, at most once per `SSO_IDP_RECHECK_MINUTES`); that token is sealed for the issuer, token endpoint and client that issued it and is never sent anywhere else. The IdP is asked before the session is locked, with the read transaction already committed (no pooled connection, advisory lock or claimed row is held during network I/O), under a Redis guard per refresh row (`sso_idp_recheck:{row id}`) so the IdP's refresh token is presented once; its answer is applied only after the row was claimed. Never call an external service while holding the session lock.
- Session revocation goes through one primitive, `SessionService.revoke(db, session_ids, reason=...)` (`specivo.services.session_service`): it deletes the session's refresh rows and sets `revoked_session:{sid}` in Redis for one access-token lifetime, so the session's access tokens are refused on the next request. Logout (web and API), logout-all, `DELETE /auth/sessions/{id}` and the password-change sweep use it; `revoke_user_sessions`, `revoke_by_idp_sid` and `revoke_by_identity` cover bulk and SSO cases. Do not delete `refresh_tokens` rows directly to end a session. Refresh and revocation both take a per-session advisory lock (`SessionService.lock_sessions`); refresh claims the old row with `DELETE ... RETURNING` and is refused when that finds nothing or when `revoked_session:{sid}` is set (fail closed). Sign-out acts on an access token's `sid` only if the token is unexpired or belongs to the user of the refresh token presented with it.
- `_authenticate_jwt` checks `jwt_blocklist:{jti}` and `revoked_session:{sid}` in one `EXISTS`. A token without `sid` (minted before the claim existed) is checked by `jti` only and stays valid until it expires.
- Fail-closed on Redis unavailability (denies JWT auth, API key auth remains available).
- Token statuses: `auth_token_expired`, `auth_token_invalid`, `auth_token_revoked`, `auth_account_locked`, `auth_account_deactivated`, `auth_email_not_verified`.

**API keys** use the `spv_` prefix. Locked users can still authenticate via API key (locking is brute-force protection, not agent access control). Deactivated users are blocked from both JWT and API key auth.

**Session-only admin routes.** An admin route that hands out a way to sign in or to act as someone (set a password, create any account other than a service account, unlock/reactivate an account, mint or re-enable API keys or credentials for another user, change the SSO configuration) depends on `require_admin_session_api` (`specivo/api/v1/admin/__init__.py`) instead of `require_admin_api`: API-key auth (`request.state.api_key_id` set) gets 403 `api_key_not_allowed`. The matching web forms use `require_admin_session` (`specivo/web/pages/admin.py`) as defence in depth: web pages do not accept an API key at all (a `Bearer spv_` request is answered as not signed in, `presents_api_key` in `specivo/core/security.py`), and a request without a session cookie is not CSRF-checked. Changing who a service account works for (`PUT /admin/users/{id}/works-for/`) is session-only too: the person decides what an administrator agent may do, so a key that could clear its own link, or another agent's, would keep admin rights its person lost. An API key, whoever it belongs to, also cannot grant rights to its own account: putting its account into a user group (`POST /admin/groups/{id}/users/`), adding or changing the roles of a project membership held by its account or by a group its account is in (`POST` / `PATCH /projects/{key}/members/...`), or changing the permissions or visibility of a role its account holds (`PATCH /admin/roles/{id}/`; the Non member role counts as held), or changing that role's workflow in a way that can widen it (adding a status transition, alone or in a bulk replace, or adding or deleting a field rule, since a `required` rule outranks another role's `readonly`, under `/admin/workflows/`) answers 403 `api_key_not_allowed` (`specivo.services.key_self_grant`); the same holds for the person a service account works for, for every other service account working for the same person as the key's account (the account itself for a person's key) and for every administrator service account, so two agents of one person cannot grant each other roles that outlive the person's demotion; the same changes for other accounts (an agent of another person included, so provisioning works), leaving or removing a membership and deleting a transition stay key-accessible (a key gives up its own roles by removing the membership). A key cannot open access to everyone either: making a private project public, adding anonymous permissions to a project, turning the anonymous access switch on and deleting the last workflow transition of the instance (with none left, every transition is allowed) answer 403 `api_key_not_allowed` before anything changes (`specivo.services.key_access_widening`); narrowing them stays key-accessible. A key creating a key for its own account (`POST /my/api-keys/`) gets one bounded by itself, its expiry and IP allowlist inherited or narrower (422 otherwise), a service account's key creates none, and a key cannot switch a key back on (`specivo.services.api_key_minting`). These refusals are audited as `api_request` rows with status 403 (§18). Taking access away (lock, deactivate, revoke) and ordinary administration stay key-accessible. Creating a Hermes event receiver for another account (`POST /admin/users/{id}/hermes-receivers/`) is gated too, and its `PATCH` refuses a key when it rotates the secret or switches the receiver on; switching it off and deleting it stay key-accessible. `tests/integration/test_admin_api_key_gates.py` lists the gated routes; add a new credential-minting route there.

**Login tokens sent as `Authorization: Bearer`.** A login token (a JWT, not `spv_`) is the person's identity:
`authenticate_request` marks the person signed in with `acting_principal.sign_in(user, by_token=True)`, so a write
made with it is attributed to the person (provenance origin `person`, like a browser session) and verify accepts it.
It is not proof that the person is at a browser: anything holding the token can send it. So an act reserved to a
person at the browser treats a token like an API key: confirming or rejecting links as a person and the agent
confirmation setting (`acting_principal.in_browser`, `through_key_or_token`), and redacting transcript text, purging
it and reading what a redaction hid (`ProjectAccess.in_browser` in the conversations port; 403
`api_key_not_allowed` for the writes, the placeholder for the read). A new act of that kind checks `in_browser`,
never `is_signed_in`.

**Cookie settings:** httpOnly, SameSite=Lax, Secure when not debug. Refresh token scoped to `/api/v1/auth` path.

**Project-limited API keys.** A key whose `scopes` holds `{"projects": [...]}` reaches only those projects, for REST and MCP alike (web pages do not accept API keys). Authentication resolves the limit to project ids once (`activate_api_key_scope`, called by `authenticate_request` and by the MCP tool session helper) and holds it in a context variable for the rest of the request or tool call; `ApiKeyScopeMiddleware` and the MCP helper reset it afterwards. Access decisions read it from there rather than taking it as an argument, so a call site cannot forget it: `get_user_roles` returns no roles outside the limit, `check_permission` denies outside it (and denies project-less permissions) before the admin bypass, `ProjectService.get_by_key` / `require_project_access` answer 404, and the SQL builders (`accessible_projects_clause`, `visible_issues_clause`, `visible_entries_clause_any`, the search services' project filter) narrow to it. An admin shortcut that grants a whole project uses `admin_reaches(user, project_id)`; one that grants the whole instance uses `is_global_admin(user)`, which is false for a limited key, so the admin API, project creation and similar refuse it. Both read `acts_as_admin(user)`, which is false for an administrator service account working for a person who is not an administrator (`acting_principal.admin_held_back`; the person's flag is read with the person on every call): such an agent acts with its own roles only, and the admin API and project creation refuse it with an audited 403 `on_behalf_of_not_permitted` (`require_global_admin`). Code that applies the key's limit itself checks `acts_as_admin(user)`, never `user.is_admin`; plain `user.is_admin` is left only where no API key can reach (web pages, the realtime socket, tasks and commands with no principal) or where the user is not the caller and is judged as an account of its own (SSO and SCIM targets, imported accounts). Notification recipients are stored accounts judged by the same rule as the caller: `acting_principal.account_holds_admin` for one, `account_holds_admin_clause` in SQL for a set (`IssueService.users_who_can_view`, the private note readers), and the inbox of an agent whose admin rights are held back leaves out the rows about issues it cannot see and private notes it may not read (`notification_store.reader_inbox_clause`); meeting recipients (`meeting_visibility.reader_ids`) follow the same rule. Account-wide routes (API keys, sessions, password) depend on `get_account_user`, which refuses a limited key with 403. The limit is validated once, at creation (`ApiKeyService.create_key`, schema `ApiKeyScopes`): `{"projects": [...]}` naming 1 to 200 projects by key or id, nothing else; an empty list, other keys, a bare list or an unknown project answer 422 on `scopes` (never read `[]` as "unlimited"). A self-service key may name only projects its owner can see, and a missing project and an invisible one get the same message; the admin route for another user checks existence only. It is stored as `{"projects": [ids]}`, so a project key rename does not change it, and fixed after creation. Responses carry `project_keys` (`project_keys_by_api_key`, one query per list). The read path stays tolerant: limits stored by key, a bare list (not limited) and JSON `null` all read without error, and an unreadable limit fails closed. The create forms (`/my/api-keys/`, an account's page in Admin > Users) share one project picker (`frontend/js/lib/api-key-project-picker.js`, fed by `GET /api/v1/projects/`) that sends the ticked projects by id and sends no `scopes` when nothing is ticked; the key lists show `project_keys`. See `specivo/services/api_key_scope.py`.

### 8. Middleware Stack

All middleware uses **raw ASGI** (not `BaseHTTPMiddleware`) to avoid event loop issues with asyncpg in tests. Stack order (outermost first, as registered in `create_app()`):

1. `RequestIDMiddleware` -- generates/propagates `X-Request-ID`, adds security headers (CSP, X-Frame-Options, X-Content-Type-Options, etc.).
2. `StatementTimeoutMiddleware` -- sets the request class (read, write, report, health) of each HTTP request from its method and `ROUTE_CLASSES` (`specivo/core/statement_timeout.py`); the sessions of `get_session_factory()` give every transaction they begin that class's `SET LOCAL statement_timeout` (§12). Outside the stack below, so streamed bodies and the audit rows written after the response keep it.
3. `CSRFMiddleware` -- double-submit cookie CSRF protection: sets a signed, non-HttpOnly `csrf_token` cookie on GET responses and requires a matching `X-CSRF-Token` header on POST/PATCH/PUT/DELETE. Exempt: requests carrying an `X-API-Key` or `Authorization` header (not cookie-based); the exact auth endpoints `login/`, `refresh/`, `forgot-password/` and `reset-password/` (listed one by one in `_CSRF_EXEMPT_PATHS`, never as an `/api/v1/auth/` prefix, so a new auth route is protected by default); and the MCP mount, which accepts Bearer API keys only.
4. `AuditBatchMiddleware` -- initializes `scope["state"]["audit_events"]` list and binds the request's audit context (client address, user agent, request id); flushes collected audit events in a single batch INSERT after the response, in a session of its own (`specivo/core/audit_batch.py`). A failed flush is logged and never fails the response; a cancelled request still flushes, within a short grace (§18).
5. `SQLDebugMiddleware` -- per-request SQL profiler adding `X-SQL-Query-Count` and friends. Registered only when `settings.debug`; the middleware itself does not check the flag.
6. `RateLimitHeaderMiddleware` -- copies `X-RateLimit-*` headers from `request.state` onto the ASGI response (survives endpoints that return custom `JSONResponse`).
7. `TokenRefreshMiddleware` -- when `get_current_user_optional()` has transparently rotated an expired access token using the refresh cookie, it parks the new pair on `scope["state"]["refreshed_tokens"]`; this middleware appends the `Set-Cookie` headers for them.
8. `LocaleMiddleware` -- detects language from cookie (`specivo_lang`) / `Accept-Language` header, activates per-request locale.
9. `TrustedHostMiddleware` (Starlette) -- only added when `allowed_hosts != ["*"]`.
10. `CORSMiddleware` -- standard FastAPI/Starlette CORS handling.
11. `ApiRequestAuditMiddleware` -- registered first, so it is the innermost: it sees the status the application answered with, and after the response writes the audit rows of REST requests made with an API key or token (§18).

### 9. Rate Limiting

Redis-backed sliding window algorithm in `specivo.core.rate_limit`. Applied as a FastAPI dependency:

```python
@router.post("/login/")
async def login(
    _rl: Annotated[None, Depends(rate_limit("auth_login", max_requests=10, window_seconds=60))],
    ...
):
```

Key format: `rl:{key_prefix}:{identifier}`. Identifier is user ID (if authenticated upstream) or client IP. Graceful degradation, a deliberate fail-open: if Redis cannot answer (`REDIS_ERRORS`: a Redis, socket or timeout error), the request is allowed with a warning log. Only an outage counts: a full connection pool is load, not an outage. The shared pool (`specivo.core.redis`) waits `POOL_WAIT_SECONDS` for a free connection and then raises `MaxConnectionsError`, which the limiter (and the revoked-token check) answers with `503` and `Retry-After` (`pool_exhausted()`), so a limit is never lifted under load. Any other error while checking a limit propagates and fails the request; it is never waved through. Standard `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset` headers. Exceeded limits raise `AppError(429)` with `Retry-After` header. The API (and `/mcp`, `/scim`, `/hooks`) answers with the JSON error; a web page answers with `pages/rate_limited.html` in the app's layout (or `pages/_rate_limited_inline.html` for an htmx request, which `htmx-behaviors.js` swaps in), keeping `Retry-After` and the `X-RateLimit-*` headers. The page says "searching is paused" when the refusing bucket is a search budget (`request.state.rate_limit_bucket`). Search itself is metered per client address for everyone, in every mode (`specivo.core.search_limits`: `anon_search` and `search` buckets, keyed by IP even for signed-in callers).

Trusted proxy handling: only trusts `X-Forwarded-For` when the direct peer IP matches a CIDR in `settings.trusted_proxies`. Never falls back to `is_private` (prevents spoofing by local network attackers).

### 10. Plugin System Architecture

Everything ships in Specivo itself; there are no editions and no feature flags. Plugins add things core does not have (legacy password hashers, extra routers, services, templates, static files, translations) and load in the order `INSTALLED_PLUGINS` lists them.

**Plugin contract** (`specivo.core.plugin`):

```python
class PluginConfig(Protocol):
    name: str
    version: str

    def get_models(self) -> list: ...
    def get_routers(self, prefix: str) -> list: ...
    def get_services(self, registry: Any) -> None: ...
    def get_celery_tasks(self, celery_app: Any) -> None: ...
    def get_migration_path(self) -> Path | None: ...
    def get_template_dirs(self) -> list: ...
    def get_static_dirs(self) -> list[tuple[Path, str]]: ...
    def get_static_assets(self) -> dict[str, list[str]]: ...
    def get_locale_dirs(self) -> list[tuple[Path, str]]: ...
    def get_password_hashers(self) -> list: ...
    def get_inbound_mail_handlers(self) -> list: ...
    def on_startup(self, app: Any) -> None: ...
```

`BasePluginConfig(ABC)` provides no-op defaults for all hooks. Plugins are specified as dotted paths in `settings.installed_plugins` and loaded via `importlib.import_module`. `get_password_hashers` returns legacy password hashers (`WrappedLegacyHasher` subclasses from `specivo.services.password_hashers`); registering one does not enable it, since only algorithms listed in `LEGACY_PASSWORD_ALGORITHMS` ever verify a sign-in. `get_inbound_mail_handlers` returns inbound mail handlers (`specivo.services.inbound_mail.registry.InboundHandler`); `bootstrap()` installs them (replacing those of an earlier bootstrap) in every process, the Celery worker included, and refuses a key another handler holds. Core handlers register through `register_core_handlers()`, called at app start-up and in the worker's `_bootstrap_worker`. A hook a process needs outside the web app goes through `bootstrap()`, never `on_startup(app)`, which runs only in the web app.

**No feature registry.** There is no flag mechanism: a page or route either exists or it does not. A plugin's optional behaviour checks for its own plugin or setting. A plugin class with extra attributes or hooks that core no longer calls keeps loading; nothing reads them.

**Service registry** (`specivo.core.services`): core registers default service implementations; plugins can `override()` them. `register()` raises if the name already exists; `override()` raises if it does not.

### 11. Configuration Management

Single `Settings` class in `specivo.core.config` using `pydantic-settings`:

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )
    database_url: str  # No default -- must be set
    redis_url: str  # No default -- must be set
    secret_key: str  # No default -- must be set, validated >= 32 bytes
    debug: bool = False
    stealth_prefix: str = ""  # Secret URL prefix for all routes
    # ...
```

Accessed via `get_settings()` which is `@lru_cache`-decorated (singleton). Tests call `get_settings.cache_clear()` after overriding env vars.

Validation rules are strict: `secret_key` must be at least 32 bytes and not a placeholder or a key published in the source (`ALLOW_INSECURE_SECRET_KEY=true`, set by the dev overlay and the test suites only, lets only the shipped development and CI keys through); settings live in one `.env` file (there is no `.env.local`); no secret has a fixed default: Compose requires `POSTGRES_PASSWORD` and `VALKEY_PASSWORD` and builds `DATABASE_URL` and `REDIS_URL` from them (a URL you set wins), a URL that names the bundled `db` or `valkey` host with no, a published or a short (under 16 characters) password is refused (the same flag allows only the dev overlay's two),; `cors_origins` with `"*"` and `cors_allow_credentials=True` is rejected; `search_fts_language` is validated against a frozen set of allowed PostgreSQL FTS languages.

Comma-separated list fields (`cors_origins`, `allowed_hosts`) have `mode="before"` validators that split strings.

### 12. Database Session Management

`get_db()` in `specivo.core.database` is a FastAPI dependency that yields a transactional `AsyncSession`:

```python
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
```

Callers (routers, services) must **not** call `session.commit()` themselves -- the dependency handles it. For multi-step transactions, use `session.begin_nested()` (savepoints).

**Commit before the response.** `DbSession` and `DB_SESSION` both declare `Depends(get_db, scope="function")`. With that scope FastAPI runs the code after `yield` -- the commit -- once the endpoint has returned and its response has been serialized, but *before* the response is sent. With FastAPI's default request scope the commit ran after the response had gone out, so a client that wrote and then read straight away (a browser `location.reload()`, an API client, an MCP agent) could read stale data. `tests/integration/test_commit_before_response.py` walks every route and fails on a session dependency without the function scope.

Consequences:

- The session is closed by the time a `StreamingResponse` body or a background task runs; those must open a session of their own from `get_session_factory()`.
- A yield dependency that takes the session (`get_reader`, `get_web_reader`) must itself be declared with `scope="function"`; FastAPI refuses to start otherwise.
- Explicit `await db.commit()` calls left in some endpoints from before this rule are harmless (the second commit is a no-op with `expire_on_commit=False`) but no longer needed.

MCP tool calls do not use `get_db`: `_get_session_and_user()` in `specivo.mcp.app` commits inside the tool function, before the tool result is returned.

Engine settings: `pool_pre_ping=True`, `pool_size=DB_POOL_SIZE` (10), `max_overflow=DB_MAX_OVERFLOW` (20), `pool_timeout=DB_POOL_TIMEOUT_SECONDS` (30), `expire_on_commit=False`.

**Statement timeouts.** `get_session_factory()` makes its sessions on `RequestSession`, whose `after_begin` listener runs `SET LOCAL statement_timeout` with the limit of the current request class (`specivo.core.statement_timeout`): every transaction, a second one after a mid-request commit included. HTTP requests get their class from `StatementTimeoutMiddleware` (by method, and `ROUTE_CLASSES` by method and path), WebSocket connections the read class, MCP tool calls the tool's `readOnlyHint` or its entry in `TOOL_REQUEST_CLASSES` (`SpecivoMCPServer.call_tool`); tasks, commands and migrations have none and keep the server's setting, as does a limit of 0. The listener skips savepoints (`after_begin` fires for `begin_nested` too), so a stricter limit set before one stays. The batched audit write after the response runs with no class. A block that needs another limit sets it with `SET LOCAL` inside a savepoint that it rolls back (`run_bounded`, the anonymous reader scope, knowledge health rules), which restores the request's limit. A cancelled statement (SQLSTATE 57014) answers 503 `statement_timeout` (`database_error_handler`: a page, an htmx note or the JSON envelope) or, over MCP, a tool error that says how to narrow the call; other `DBAPIError`s are re-raised to the catch-all handler unchanged. Plain `engine.connect()` users set their own limit (the health check).

### 13. Logging

Structured JSON logging in production (`specivo.core.logging`):

```json
{"timestamp": "...", "level": "INFO", "logger": "specivo.services.issue_service", "message": "...", "request_id": "uuid"}
```

Human-readable format in debug mode. `request_id` is propagated from the `RequestIDMiddleware`.

### 14. Async Task Processing

Celery + Redis for background jobs in `specivo/tasks/`. Constants in `specivo.core.constants`:
- `CELERY_MAX_RETRIES = 3`
- Per-task retry delays: email 60s, embedding 30s, link graph 15s. Outgoing webhook deliveries retry on their own schedule (`WEBHOOK_*` constants, see `specivo.services.webhook_delivery`).

Task types: email notifications, webhook delivery, embedding generation, wiki link graph updates, partition management.

**Time limits.** Every task has a soft and a hard time limit: its decorator's, else its family's from `TASK_FAMILIES` (`specivo/core/task_limits.py`, applied through `task_annotations`; soft from `CELERY_SOFT_TIME_LIMIT_<FAMILY>`, hard = soft + max(30 s, soft/10)). `tests/unit/test_task_time_limits.py` fails on a task in no family. In a coroutine run by `run_async`, the soft limit's signal does not raise inside the event loop: it sets `soft_limit_reached()`, `maintenance_jobs.advance`/`heartbeat` raise `SoftTimeLimitExceeded` at the next batch (the job is recorded failed at its last committed cursor and resumes), and the coroutine is cancelled 5 s later if still running so its `finally` blocks release sessions and locks before the hard limit.

**Speech jobs.** A meeting's job to the speech service (`speech_jobs`, `specivo/services/speech/meeting_jobs.py` and its siblings) is created in the request and sent by the `send_speech_job` task after commit; no transaction is held during a call to the service. Every gate (project switch, remote vendors, restricted meeting and its confirmation, redactions, download-only recording, the recording still current) (also the recording's probe) runs at submit, again at send and after the upload, together with the requester's access, and the access check again when the result is stored, as the requester (`services/speech/requester.py`: the API key the job came through must still be valid, else the result waits as a pending import or is discarded). Results fail safe: anything that cannot be imported or stored becomes pending or discarded, never imported with wider rights. Every end deletes the job and the file at the service and keeps the receipts; the `sweep-speech-jobs` beat retries clean-ups, resends lost uploads and expires pending imports.

### 15. Web Layer (HTML Pages)

Web routers use `include_in_schema=False` to exclude from OpenAPI docs. Authentication is optional (via `get_current_user_optional`), with redirect to `/login/` for unauthenticated users on protected pages.

**Reader dependencies.** A signed-in page that names a project or issue in its URL takes them from the shared dependencies in `specivo.web.deps` rather than resolving them inline:

- `WebUser`: the signed-in user; without one, the same redirect `login_redirect` gives (back to the page after a GET, the bare login page after a POST or an htmx partial).
- `ProjectForReader` (path parameter `{project_key}`) and `ProjectByKeyForReader` (`{key}`): the project the user may reach, a retired key included. A key that names nothing and a project the user cannot reach are both 404 "Project not found", which never names the stored key. `Annotated[Project, Depends(ProjectReader(permission))]` adds a permission check (403, refusal audited).
- `IssueForReader`: `(project, issue)` for the `{issue_ref}` the user may see, else 404.

Declare `user: WebUser` beside the project or issue parameter when the handler needs the user; FastAPI resolves it once per request. Pages open to anonymous readers (`get_web_reader`) keep their own resolution, because their refusal is `refuse_anonymous_web`, not a 404.

Template rendering uses `Jinja2Templates` with a `ChoiceLoader` for theme support (resolution: custom theme -> default theme -> shared templates).

### 16. Testing Conventions

**Test isolation: transaction rollback.** Each test runs inside a top-level transaction that is rolled back after the test completes (~1ms vs ~300ms for TRUNCATE). The `db_session` fixture uses savepoints so `session.commit()` within test code creates a savepoint instead of committing the outer transaction.

**Markers** (from `pyproject.toml`):
- `unit` -- pure logic tests, no database.
- `integration` -- API endpoint tests, requires database.
- `service` -- service layer tests, requires database.
- `slow` -- tests > 5 seconds.
- `serial` -- cannot run under pytest-xdist (shared state like Redis rate limits, MCP globals).
- `e2e` -- browser tests requiring a running server.
- `sso_idp` -- single sign-on tests against the on-demand identity provider (`make sso-idp-up`); skipped when it is not up.

**Client fixtures** in `specivo.testing.conftest_base`:
- `client` -- unauthenticated HTTPX `AsyncClient`.
- `auth_client` -- pre-authenticated as a regular user via JWT (user accessible via `auth_client.state.user`).
- `admin_client` -- pre-authenticated as an admin user via JWT.
- `agent_client` -- pre-authenticated as a service account via API key.
- `unauth_client` -- no DB override, for testing public endpoints.
- `db_session` -- direct async DB session for test data setup.

**Factories** are defined in `specivo.testing.factories` using `factory_boy`, and re-exported through `tests/factories/` shims that tests import from. Password hashing is done once at import time to avoid bcrypt cost per test:

```python
_TEST_PASSWORD_HASH = hash_password("testpassword")  # Computed once


class UserFactory(factory.Factory):
    class Meta:
        model = User

    login = factory.Sequence(lambda n: f"user{n}")
    password_hash = _TEST_PASSWORD_HASH
```

Variants: `AdminUserFactory`, `ServiceAccountFactory`.

**Test parallelism:** `addopts = "-n auto --dist loadfile"` in `pyproject.toml` -- tests run in parallel via pytest-xdist by default, one module per worker. `loadfile` rather than `worksteal` because modules insert rows on fixed unique keys, and splitting a module across workers deadlocks PostgreSQL when two transactions take those locks in opposite order (ADR-0002). Tests marked `serial` are excluded from parallel runs.

Operational detail — how to run the suite, the `DATABASE_URL` override the Makefile forces, fixtures, permission setup, and the gotchas — lives in the "Testing Conventions" wiki page in the SPECIVO project.

**Plugin isolation:** `_restore_plugin_manager` autouse fixture restores the global `PluginManager` singleton after each test. `pytest_collection_modifyitems` auto-skips `sso_idp` tests when the identity provider is not up.

### 17. Code Style

**Tooling:**
- `ruff` -- linter and formatter, `target-version = "py314"`, `line-length = 120`, rules: `["E", "F", "I", "N", "W", "UP"]`.
- `mypy` -- `python_version = "3.14"`, `strict = false`, `warn_return_any = true`.
- Tests relax `F841` (unused variables) and `N806` (PascalCase locals).

**Naming:**
- Module-private singletons: `_service = ProjectService()`, `_svc = ProjectService()`.
- Constants: `UPPER_SNAKE_CASE`, grouped in `specivo.core.constants`.
- Private helpers: `_build_path()`, `_require_manage()`, `_issue_out()`.
- Allowed-value sets: `frozenset` (immutable).

**Imports:**
- `from __future__ import annotations` at the top of most modules (deferred evaluation).
- `TYPE_CHECKING` guard for imports only needed by type checkers.
- Lazy imports inside functions/properties to break circular dependencies.

**Docstrings:**
- Module-level docstring on every `.py` file describing its purpose.
- Class and method docstrings for public API.
- Inline comments for non-obvious behavior, security rationale, and PostgreSQL-specific gotchas (e.g., "PostgreSQL does NOT auto-index FK columns").

### 18. Audit Logging

Event types and actions are `StrEnum` constants in `specivo.services.security_audit_service` (`AuditEvent`, `MemberAction`). Never hardcode strings — import the enum.

```python
from specivo.services.security_audit_service import AuditEvent, MemberAction

# Good — uses enum
await audit.log_member_change(session=db, action=MemberAction.ADDED, ...)

# Bad — hardcoded string
await audit.log_member_change(session=db, action="added", ...)
```

**Rules:**
- Failed permission attempts must be logged before raising 403.
- Audit writes in error paths must `commit()` before re-raising, otherwise `get_db` rollback discards them.
- All events go to `security_audit_logs` (partitioned by month, with a default catch-all partition). The
  daily `ensure_audit_partitions` task (also run at worker start) creates months ahead and drops those older
  than `AUDIT_LOG_RETENTION_MONTHS` (default 12, `0` keeps everything; an environment setting on purpose).
- Every install records every event; there is no feature flag.
- An audit write never breaks the action it records: catch and log the failure.
- Code that cannot await (SSO events, session revocation) calls `record_event(...)`, which appends to the
  request's audit buffer (bound by `AuditBatchMiddleware`, flushed after the response). Outside a request,
  wrap the work in `async with audit_scope(session):`.
- Client-sent values are cut to their columns on every write path (`bounded_log` /
  `SecurityAuditService._persist`): `request_id` 36, `user_agent` 512, `ip_address` 45, and
  `details.query` 500 characters. A new write path goes through them, never `SecurityAuditLog(...)` directly.
- `log_event` fills `ip_address`, `request_id` and `user_agent` from `request`, or from the bound audit
  context, when not given.

**Search ids.** A signed-in search's `search_query` row is written with the search id as its `event_id`
(`search_impressions.new_search_id()`, passed as `event_id=` to `log_search_query` / `_log_tool`), and the
search's impression (`search_impressions`, refs, ranks and scores, no text) is stored under the same id. The
query text lives only in the audit row; the replay (`specivo.cli.eval_search`) joins the two on that id. The daily
purge of impressions past `SEARCH_IMPRESSION_RETENTION_DAYS` writes `search_impressions_purged` (no user;
`cutoff`, `retention_days`, `deleted`, `stopped_early`) for each run that deleted rows.

**Event identity and export.** Every row carries `event_id` (a UUIDv7, set by `_bounded` / `record_event`
before the row is buffered, so a retried flush keeps it; the column default `specivo_uuid7(clock_timestamp())`
covers other inserts) and `schema_version` (`schema_version_of(event_type)`; raise an entry of
`EVENT_SCHEMA_VERSIONS` when the meaning of an event's details changes, never reuse a key with a new meaning).
The admin-only export feed (`specivo.services.audit_export`, `GET /api/v1/admin/audit/export/`) reads in
`(created_at, id)` order after an opaque cursor, never by OFFSET; it serves no row newer than the lag or than the
start of the oldest open writing transaction, so a row that commits late is never skipped. The `security`
profile drops `TEXT_KEYS` at any depth: a new detail key that can hold typed text, a name or an email address
goes into `TEXT_KEYS`. Each page that served other events writes `AUDIT_EXPORT_READ`.

**Who acted.** `specivo.services.audit_actor.resolve_actors` derives the actor (user, agent, identity provider,
anonymous, system), its channel, the agent client, the person a service account works for (as it is now) and the
provider; nothing extra is stored on the row. A user-less row is the identity provider's only for the event types
in `_PROVIDER_EVENTS`, with `details.provider`. An MCP call refused a project permission
(`_require_permission`) writes a throttled `ACCESS_DENIED` with `source: mcp`, its agent session and key.

**Maintenance and retention.** Asking for a full-text reindex or a link graph rebuild writes
`MAINTENANCE_RUN_REQUESTED` (job, scope, task id, restart, force), and every start of a resumable job records the
requester on `maintenance_jobs.requested_by_id` and its choices on `run_options`. The audit retention writes, as
the system, `AUDIT_PARTITION_DROPPED` per month, `AUDIT_ROWS_PRUNED` for the default partition, and
`AUDIT_RETENTION_FAILED` / `AUDIT_RETENTION_RECOVERED` (error class and SQLSTATE only, never the message); the
streak counts days (UTC) with a failed run, read from the newest of the last two (`specivo.services.audit_retention`); a crash of the whole run is recorded too.

**Scope.** Security and administrative events, and everything agents do through MCP or through the REST API with a key or token.
People's ordinary edits to issues and wiki pages in the browser are not audit events: they live in issue and wiki history.

**Agent sessions.** An MCP tool call's row names its agent session in the `agent_session_id` column
(`_log_tool`, from `agent_session_id_var`; no foreign key, as for `user_id` and `project_id`, because audit
rows outlive sessions), and `agent_sessions.tool_call_count` goes up in the same transaction, so the session
list needs no join to the partitioned table. A project's session page lists a session's rows in the project
and the project-less rows of tools that act in no project (`list_events(agent_session_id=..., project_id=...,
projectless_tools=PROJECT_FREE_TOOLS)`): other project-less rows can name issues in projects the reader cannot
see. It is for `manage_project` only, and its parent ids and related sessions pass the same visibility rule as
the session list; opening it writes `RESOURCE_ACCESS` with `resource_type` `agent_session`. Other write
paths leave the column empty.

**REST requests with a key or token.** `ApiRequestAuditMiddleware` (`specivo/core/api_audit.py`, the innermost
middleware) audits every request under `/api/v1/` whose caller authenticated with an API key or a bearer token
(`request.state.api_audit_actor`, set by `get_current_user`; browser cookies are never covered), once, for all
routes; an endpoint never writes these rows itself. It reads the route template of the matched route (never
the raw path) and the path parameters that name an object (`project_key`, `key`, `issue_ref`, `slug`, `code`,
`number`, `*_id`; never `token` or `session_id`), no body, no query string, no header. A write writes `API_REQUEST`
(method, route, status, auth, `api_key_id`/`api_key_name`, `params`; `project_id` when the route names a
project and the answer was not 404; `agent_session_id`, and the session's `tool_call_count` goes up in the
same transaction), refused ones too. A write below 400 always gets its own row. Refused writes (400 and up) get
their own rows up to `REFUSED_ROWS_PER_MINUTE` a key and minute (the counter holds refusals only, so junk
requests cannot keep a real write out of the log); the rest are summed in Redis and written at the end of the
minute as one `API_REQUEST` row with `summary: true` (count, `METHOD route` counts, status split). Reads are
summed per key and five minutes the same way and written as one `API_KEY_USED` row by the process that opened
the window. Both summary windows record every distinct client address and user agent with counts (bounded, the
overflow counted), because the row's own address is the first request's. Windows are flushed at shutdown;
without Redis they live in the process. Rows are written after the response, in a session of their own with a timeout; a failure is
logged and never fails the request. An endpoint that audits itself once per batch is listed in
`SELF_AUDITED_ROUTES` so it is not logged twice. Category: API requests.

**Noise rules.** Each of these was one row per routine request, so it is not written:
- `access_granted` (the enum value stays so old rows read). `access_denied` is written, only where the
  caller passes `request`; anonymous paths pass none.
- `auth_failure` for a request without credentials, or for an expired token on the cookie path. A presented
  credential that is refused (a bad bearer token, an invalid, inactive or expired API key) is written through
  `specivo.core.refused_credential.audit_refused_credential`, on the shared throttle below
  (`audit_throttle.write_per_address`): one row a minute per client address (an IPv6 /64 is one address) and
  reason, key `auth_failure:<address>:<reason>`. The next row carries `suppressed`; when the address stops, the
  sweep writes a `summary: true` row that keeps `ip_address` (the key's address; for a /64 its last one, and
  `ips` lists the /64's distinct addresses). No address set is kept for an IPv4 key, since the key holds the
  address. A count expires an hour after its last repeat. Per-address keys wait in a due index of their own
  (`audit:throttle-due:addr`, at most 50,000 keys; when it is full, a key outside it is still throttled by its
  window, and its left-out events go to one overflow count per event type with capped addresses, which every
  sweep writes as one `summary: true`, `overflow: true` row and logs as a warning), so a spray of addresses never delays other summaries; the sweep drops index entries
  whose counts have expired. A row the database refuses gives its count back without reopening the window,
  so while the database is down a repeat does not wait for it again. Clients behind one address (a NAT, a
  /64, or `-` when no peer address is known) share a key. MCP refusals (a malformed token, or a key refused when a session
  opens or a tool runs) are throttled apart with `source: mcp` (`auth_failure:<address>:mcp:<reason>`), refused
  realtime tickets with `source: realtime`. A refusal of a key that exists (`ApiKeyRefusedError`: inactive,
  expired, IP forbidden, an account that may not use keys or SSO-only with keys off) names it: `details.api_key_id`,
  and the key id ends the throttle key (`auth_failure:<address>:[mcp:]<reason>:<key id>`), so two keys refused
  from one address count apart. A deactivated or system account's key is still answered as `api_key_invalid`,
  the reason an unknown key gets; only its audit row names it. An unknown key or a bad token never gets an id,
  so a sender cannot add keys by choosing values; the keys of one address stay bounded by the number of real
  keys (times the reasons, times two sources), and past the per-address cap they go to the overflow count like
  any other. An MCP tool call runs in the context of the HTTP request that carried it
  (both transports hand each message over with its sender's context), so a key refused when a tool runs is
  recorded with that request's address, request id and user agent, and the key's IP allowlist is checked against
  that address. In a request the row is held and written after the response;
  elsewhere in a session of its own, because the caller's rolls back. Without Valkey every refusal is written.
  Hermes deliveries with an unknown receiver token (`hermes_event_rejected`, `reason: unknown_receiver`) use
  the same per-address throttle. A per-address key's `details` are the same for every event of the key:
  whatever varies goes into the key or is left out.
- `on_behalf_of_refused` repeats (`specivo.services.audit_throttle`): one row a minute per actor, API key,
  reason, project and permission. The rest are counted in Valkey with their distinct client addresses (at most
  10, not part of this key) and written as `suppressed` and `ips` (`ips_omitted` past the cap) on the key's next
  row, or, when the key stops, as a `summary: true` row without request columns by the `sweep-audit-throttle`
  beat task once the window has closed (it finds the keys in a sorted set scored by window end, never by
  scanning). Whichever comes first takes the count atomically, so it is written once. A row that cannot be
  stored gives its count (plus itself) back and reopens its window; the sweep stops at the first row the
  database refuses. Without Valkey every refusal is written.
- **Throttle claims, time span, addresses** (all throttled keys and overflow counts). Taking a count (the
  key's next row, the sweep's summary or overflow row) moves it into a claim (`audit:throttle-claim:<mark>`,
  found through the sorted set `audit:throttle-claims` scored by when it is due back, at most 10,000; past
  that a count is taken without one and a warning is logged), and the row names it in
  `details.throttle_claim`. The claims are dropped in one call once the rows are committed. One still there
  10 minutes later (a worker killed between taking and committing, or a Valkey answer that came after the
  throttle stopped waiting) is settled by the next sweep: dropped when a committed audit row names it (the
  commit went through, only the drop failed; the lookup reads only the log from an hour before the claims to
  an hour after their TTL, through the partial expression index `ix_security_audit_throttle_claim` on
  `details->>'throttle_claim'` where `details ? 'throttle_claim'`, with the key as a literal so a generic plan
  uses it too), else given back to its key or overflow count, which writes it later. The
  give-back drops the claim in the same script, so concurrent sweeps give it back once. An unreadable claim
  is logged and put back by one TTL; a failed lookup leaves the claims for the next run and the sweep goes
  on. A claim record lives as long as its count could have waited (an hour for a per-address count, a week
  for the others; never less than twice the claim TTL), and the claims index's expiry is only ever
  lengthened. The event being written is not in its claim: like any buffered audit row, it is lost if the
  worker dies before the commit. *Decided (2026-12-13): claiming the admitted event too is not done.* It
  would add a claim write and its drop to every admitted event (most carry no count and take no claim
  today), and the fallback row written on a Valkey timeout would need the mark as well, to save one event
  per killed worker, the same exposure every buffered audit row has. Revisit only if rows of a killed worker
  turn out to matter in practice. Where the throttle cannot be exact it errs towards counting twice, never towards
  losing a count of left-out events: a commit that lands after the claim's TTL, or one that went through but
  reported a failure, is given back too, and a Valkey answer after the wait leaves an event out and writes
  the row anyway. Only with a full claims index can a late Valkey answer still lose a count. Every row that
  carries a count has `details.first_at` and `details.last_at` (when its left-out events happened, on
  Valkey's clock), kept through give-backs. The address set keeps the first 9 distinct addresses and, apart,
  the latest one, so decoy addresses never hide the last address a key was used from (`ips` at most 10,
  `ips_omitted` past it). An address used only between the first nine and the latest shows only as
  `ips_omitted`.
- **Throttle sweep under load.** The sweep (`services/audit_throttle_sweep.py`) reads claims (500 at a time,
  one audit log lookup per batch) and due keys (1,000 at a time per index, the two indexes in turn) in
  batches until nothing is due, or for at most 60 s (`SWEEP_BUDGET_SECONDS`, under the task's 90 s soft
  limit); what is left waits for the next run, two minutes later. It stops between rows, which is safe: a
  count taken into a claim and not committed is given back by a later sweep. An index whose next batch holds
  the same keys as its last (each failed to be taken), or a claims batch that repeats (each give-back
  failed), ends the reading, so a key or claim that keeps failing is never read without end; a window still
  open is moved to after the current second (rounded up), so it never repeats a batch. Every Valkey call of
  the sweep waits at most 2 s, so a hanging Valkey cannot outlast the budget. Index entries older than their
  count's TTL (written too late) are dropped with a warning naming how many. Concurrent sweeps still write
  each count once (every take and give-back is one script).
- **Held rows of a cancelled request.** `AuditBatchMiddleware` (`specivo/core/audit_batch.py`) writes a
  request's audit rows, held throttled events included, in a task of its own. On SIGTERM uvicorn cancels
  the requests still open after `--timeout-graceful-shutdown 5` (the image's command; the api service has
  `stop_grace_period: 20s`). A request cancelled while it runs or while its rows are written still writes
  them: the write is shielded (also from anyio cancel scopes) and gets `FINISH_GRACE_SECONDS` (3 s) from
  the cancellation, then it is cancelled, and a second cancellation (the event loop closing) ends it at
  once, so it never holds up a shutdown. The lifespan shutdown waits for these writes (`audit_batch.drain`,
  at most 3 s) before it closes Valkey and the database. Rows still unwritten then are lost like any
  buffered row; a count their throttled events took into a claim waits for the sweep (one taken without a
  claim, the claims index being full, is lost with the row). Rows of a request that failed or was cancelled
  are written as they were buffered, even when the change they describe was rolled back.
- **Valkey memory.** Valkey is the broker, the rate-limit store and the throttle's state, so the bundled
  server has no `maxmemory` and no eviction policy (evicting would drop rate-limit counters, throttle counts
  and queued tasks). `specivo/core/valkey_memory.py` reads `INFO memory` against `VALKEY_MEMORY_WARN_MB`
  (default 512; with a server `maxmemory`, 80 % of it if lower): `/health/` reports `redis_memory`
  (`ok`/`high`/`unknown`, `status: degraded` when high, still HTTP 200; one reading per process every 10 s;
  the bundled nginx serves `/health/` to internal networks only), and the `check-valkey-memory` beat task
  logs a warning every 5 minutes while it is high.
- **Without Valkey** a policy can keep its window in the process instead of writing every event
  (`local_fallback`, at most `MAX_LOCAL_WINDOWS` keys, oldest dropped): one row per worker, key and window. A
  counted policy also counts the events it leaves out in the process (`audit_throttle_local.LOCAL_COUNTS`,
  with the row template and policy, addresses capped as in Valkey). After the worker's first Valkey answer
  every such count is given back to its key in Valkey (`give_back`), so the key's next row on any worker or
  the sweep writes it; the key's next row in the process takes its own directly. The app tries once more at
  shutdown. A count whose key is dropped from the full table, that has no local window to wait in, or that is
  still there when the worker stops is lost and logged with its number of events. The recording routes use it: `meeting_media_played` (uncounted) and both
  `meeting_media_downloaded` policies (counted), so a loop of `Range: bytes=0-0` while Valkey is down writes
  one row a minute per worker.
- **Address rotation.** `meeting_media_played` is throttled per caller, recording, address group and hour on
  purpose. `audit_address_cap.write_first_addresses` writes the first `MAX_ADDRESS_ROWS` (10) distinct
  addresses of a caller (user and API key), recording and hour as rows of their own (counted in Valkey,
  `audit:throttle-spread:<key>`, a set of at most the cap: an address keeps its place when its window opens
  again); further addresses go to one counted key per
  caller, recording and hour (`details.address_cap`), whose repeats carry `suppressed` and `ips`. Without
  Valkey there is no cap (the per-address fallback decides). `TRUSTED_PROXY_HOPS` set too high makes the
  address client-chosen; the configuration guide says so.
- **Refused link reviews.** `link_review` audits a refusal of the caller's own rights (`permission_denied`,
  `agent_confirm_not_allowed`) as `access_denied` with `reason`, `edge`, `api_key_id` (and `on_behalf_of`),
  `resource_type`/`resource_id` of the edge row, through the throttle (key per actor, key, reason and edge),
  on REST, MCP and the web pages alike. The person's refusal stays `on_behalf_of_refused`.
- **Wiki pages in audit details.** Typed link and link suggestion rows name both ends (`ref`, `other_ref`;
  a page is `wiki:KEY/slug`). The agent session steps (`hidden_steps_clause`) leave out, at read time, a row
  naming a page of a project whose wiki the reader may not read (`audit_hidden_pages`), as they leave out
  rows naming a hidden issue. One predicate (`names_wiki_of_clause`) holds the shapes the audit writers are
  known to name a page in: a `wiki:` ref in any string of the details, read with the ref grammar's leniency
  (any space `str.strip` removes, NBSP included, around the scheme, colon, key and slash); a
  `{"kind": "wiki_page", "project_id"}` object; or a page row (a `wiki_*` event, a `wiki_slug` detail, an
  attachment on a page, `container_type = 'WikiPage'`, an `api_request` of a wiki route) whose `project_id`,
  `project_key` or `params.project_key` is such a project. Every shape but the wiki events has "wiki" in the
  details' text, so that text test runs before the one jsonpath walk; the hidden wikis are read once per
  session and reader. The project's retired keys count too; a retired key now held by a
  readable project is hidden as well (fail closed, no rename-time comparison). A new shape is added there,
  not at a call site; writers log the canonical ref (`entity_link_refs.canonical_ref`) and the project id where they know it.
  A row naming two linked items (typed links, link suggestion decisions, the MCP path read) is filed under a
  project only when both ends are in it (`audit_link_project.shared_project`); across projects it names no
  project, so only the admin audit log shows it (project readers see project-less rows of
  `PROJECT_FREE_TOOLS` only). The admin audit log is for instance administrators only.
- A failed sign-in stores `login_hint` only as the login of the account the attempt named, otherwise
  `login_known: false`: a password typed into the login field must not become readable.
  A password reset request stores the address only when it matches an account, otherwise
  `email_known: false`, for the same reason.

**What `details` may hold:** ids, keys, slugs, names and titles of objects (file names, page titles, sprint
and schema names), enum values and codes, counts, flags, logins of accounts, group names, and search text
(capped at 500 characters). **Never:** tokens, codes, verifiers, secrets or any password material; issue,
comment, wiki or description body text; claim sets; request facts that have columns of their own
(`request_id`, `user_agent`). The admin viewer (`/admin/audit-log/`) shows `details` as escaped JSON, never
rendered as Markdown or HTML.

**Email change events.** `EMAIL_CHANGE_REQUESTED` (details: `new_email`, `address_in_use`, `resend`),
`EMAIL_CHANGE_FAILED` (`reason`, the error code) and `EMAIL_CHANGED` (`by` = `user` or `admin`,
`target_user_id`, `target_login`, `old_email`, `new_email`; the person's own change adds
`revoked_sessions`) are written by `EmailChangeService` (`specivo.services.email_change_service`), the
one path for the profile page, `/api/v1/auth/me/email/` and the admin routes. They are the only events
whose details hold email addresses, because the old and new address are the evidence of the change. A
confirmation link that matches no request is not audited.

**Currency events.** `CURRENCY_TOGGLED` (details: `code`, `is_active`) and `REPORTING_CURRENCY_CHANGED`
(`scope` = `instance` or `project`, `project_key` for a project, `old`, `new`; a project's `null` means it follows
the instance) are written by `CurrencyService` in the transaction of the change, only when the value changes.

**Exchange rate events.** `EXCHANGE_RATE_CREATED` / `_UPDATED` / `_DELETED` (details: `rate_id`, `rate_date`, `base`,
`quote`, `rate`, `source`; an update adds `changes`), `EXCHANGE_RATES_IMPORTED` (`rows`, `created`, `updated`,
`unchanged`, `date_from`, `date_to`), `EXCHANGE_RATES_FETCH_TOGGLED` (`enabled`, `url`) and
`EXCHANGE_RATE_SETTINGS_CHANGED` (`changes`: `{key: {old, new}}`) are written by `ExchangeRateService` in the
transaction of the change. Dry runs, refused imports and the scheduled fetch write none.

**AI model price events.** `AI_MODEL_PRICE_CREATED` / `_UPDATED` / `_DELETED` (details: `price_id`, `provider`,
`model`, `currency`, `effective_from`, `effective_to`, `source`, `is_active`, `prices`; a create that ended the open
period adds `closed_price_id`, an update adds `changes`) and `AI_MODEL_PRICES_SEEDED` (`as_of`, `inserted`, `closed`,
`history_inserted`, `aliases_updated`, `unchanged`, `skipped`; only when a load changed something, user none at
worker start) are written by `AiModelPriceService` in the transaction of the change (category Administration,
`resource_type` `ai_model_price`). The first seed in the migration writes none.

**AI subscription events.** `AI_SUBSCRIPTION_CREATED` / `_UPDATED` / `_DELETED` (details: `subscription_id`,
`target_user_id`, `target_login`, `provider`, `plan_key`, `plan_name`, `tool_slugs`, `amount` and `currency` at the
currency's minor units, `billing_period`, `starts_on`, `ends_on`; an update adds `changes`, where the notes appear
only as `{"changed": true}`) are written by `AiSubscriptionService` in the transaction of the change, only when the
actor is not the holder (an administrator changing somebody else's). `AI_SUBSCRIPTIONS_SELF_SERVICE_TOGGLED`
(`enabled`) is written when the setting changes. Category Administration; `resource_type` `ai_subscription` or
`setting`. Notes are free text and never logged.

**AI billing account events.** `AI_BILLING_ACCOUNT_CREATED` / `_UPDATED` / `_DEACTIVATED` (details: `account_id`,
`slug`, `name`, `kind`, `owner` = `instance` or the owner's login, `owner_user_id`, `payer`, `reimburse_share`,
`route_patterns`, `tool_slugs`, `default_cost_type`, `is_active`; an update adds `changes`, and is `_DEACTIVATED` when
it switches the account off) are written by `AiBillingAccountService` in the transaction of the change, for every
change to an instance account and for an administrator's change to somebody else's personal account, only when
something changed. `AI_USAGE_PAYER_DEFAULT_CHANGED` (`project_key`, `old`, `new`, `entries`, `changed`; `project_id`
set) is written by `AiBillingAccountService.change_project_payer_default`, the one path for the project update, when the
value changes; it re-resolves the project's entries in the same transaction. Category Administration; `resource_type`
`ai_billing_account` or `setting`. MCP changes (`specivo_ai_billing_accounts`) also write `AI_BILLING_ACCOUNTS_CHANGED`
(category Agents: `op`, `account_ids`, `owner`, `fields`).

**AI reimbursement claim events.** `AI_REIMBURSEMENT_CLAIM_SUBMITTED` / `_WITHDRAWN` / `_APPROVED` / `_REJECTED` /
`_PAID` / `_EXPORTED` (category AI usage, `resource_type` `ai_reimbursement_claim`; details: `claim_id`,
`holder_user_id`, `holder_login`, `month`, `currency`, `total`, `entries`, `status_from`, `status_to`; approval adds
`changed_entries`, rejection `reason_given` but never the reason, export `format`) are written by
`AiReimbursementClaimService` through `log_ai_billing_change`, in the transaction of the step. Creating, refreshing and
deleting a draft are not audited. MCP changes (`specivo_ai_reimbursement_claims`) also write
`AI_REIMBURSEMENT_CLAIMS_CHANGED` (category Agents: `op`, `claim_ids`, `holder`).

**AI spend budget events.** `AI_SPEND_BUDGET_CREATED` / `_UPDATED` / `_DELETED` (category Administration,
`resource_type` `ai_spend_budget`; details: `budget_id`, `target` = `billing_account` or `payer`, `account_id`,
`account_slug`, `owner` = `instance` or the owner's login, `payer`, `amount` at the currency's minor units,
`currency`, `thresholds`, `is_active`; an update adds `changes`, only when something changed) are written by
`AiSpendBudgetService` through `log_ai_billing_change` for instance account and payer budgets and for an
administrator's change to somebody else's, in the transaction of the change. `AI_SPEND_BUDGET_ALERT_SENT`
(category AI usage, no user) adds `month`, the `thresholds` reached, `spend` and `recipients`. MCP changes
(`specivo_ai_spend_budgets`) also write `AI_SPEND_BUDGETS_CHANGED` (category Agents: `op`, `budget_ids`,
`target`).

**AI usage events** (category AI usage, `resource_type` `ai_usage_entry`, `project_id` set when the entry has one),
written by `AiUsageService` in the transaction of the change: `AI_USAGE_LOGGED_FOR_OTHER` (an entry created in another
user's name; details `entry_id`, `target_user_id`, `target_login`, `source`, `tool`, `provider`, `model`, `usage_date`,
`project_key`, `issue`, `reporter_api_key_id`; a replay that changes another user's bucket writes it again with
`status: "updated"` and `revision`, an unchanged replay none),
`AI_USAGE_UPDATED_BY_OTHER` (an edit by someone other than the entry's user; the same plus `changes`, comments only as
`{"changed": true}`; billing fields of an override go to the next event instead),
`AI_USAGE_BILLING_OVERRIDDEN` (a billing override set or cleared, by anyone; the same plus `override` `set` /
`cleared`, `changes` of `billing_method`, `billing_account_id`, `payer`, `cost_type`, and `billing_account`
`{old, new}` slugs), `AI_USAGE_EXCLUDED` / `AI_USAGE_INCLUDED` and `AI_USAGE_DELETED` (whoever did it; a delete adds
`tokens` and `cost_type`), and `AI_USAGE_COSTS_RECOMPUTED` (one per range: `provider`, `models`, `from`, `to`,
`entries`, `changed`, `before` and `after` totals per currency of `marginal` and `api_equivalent`; user none when the
task runs without an actor). Entries a person logs for themselves are not audited.

**Repository provider change.** `REPOSITORY_PROVIDER_CHANGED` (category Administration) is written by
`RepositoryIntegrationService.update` when an integration moves to another forge, which also moves its
hook URL and rotates its secret. Actor: whoever saved the change. `resource_type` is
`repository_integration` with the integration's id, and `project_id` is set. Details: `old_provider`,
`new_provider`, `old_repository`, `new_repository` (full names) and `secret_rotated: true`; never the
secret. The key for replaying open issues writes `ISSUE_REPLAY_KEY_CREATED` (`replaced`) and
`ISSUE_REPLAY_KEY_REMOVED`, never the key. Other edits of an integration are project settings, not audit events. Like every audit write,
a failure is logged and never fails the change (it runs in a savepoint).

**Decision events.** `DECISION_CREATED` / `_UPDATED` / `_SUPERSEDED` / `_DELETED` (category Issues and wiki,
`resource_type` `decision`, `project_id` the decision's project) are written by `decision_service.log`, for the
REST routes and the `specivo_decisions` MCP tool alike (deleting is REST only: the tool has no delete op). Details: `number`, `source` (the channel: `api`, `mcp`,
`web`), `on_behalf_of` (the person's id) or `autonomous` through a key, and per event `changed` (field names;
`links` for a link added or removed, with `link_type`, `target` as `issue:<id>` / `wiki_page:<id>` and `removed`),
or `by` (the superseding number). Never titles or text. An MCP call also writes its `resource_access` row.

**Glossary events.** `GLOSSARY_CONCEPT_CREATED` / `_UPDATED` / `_ARCHIVED` (with `archived` true, or false
for a restore) / `_MERGED` / `_PROMOTED` (category Issues and wiki, `resource_type` `glossary_concept`,
`project_id` the concept's project) are written by `glossary_service.log`, for the REST routes and the
`specivo_glossary` MCP tool alike. Details: `concept`, `source` (`api`, `mcp`, `web`), `changed` field names,
`terms` / `mentions` counts and `into` for a merge, and through a key `agent_session` and `on_behalf_of` (the
person's id, also for a person's own key) or `autonomous`. Never a name, alias or description.

**Development link detach and move.** `DEVELOPMENT_LINK_DETACHED` and `DEVELOPMENT_LINK_MOVED`
(category Issues and wiki) are written by `repository_activity.detach_item`, the one path for the
REST routes `DELETE /issues/{ref}/development/{commits|pull-requests}/{id}/` and `POST .../move/`.
Actor: whoever detached or moved the item. `resource_type` is `issue` with the source issue's id,
and `project_id` is its project. Details: `issue` (display key), `item_type` (`commit` or
`pull_request`), `item_id`, `item` (the SHA, or `#N` / `!N`), `repository` (full name); a move adds
`target_issue` and `target_project_id`. Never the commit message or the request's title. Like every
audit write, it runs in a savepoint and a failure is logged, never failing the change.

**Hermes events.** An accepted Hermes event writes one row through `SecurityAuditService.log_hermes_event`, in the
request's transaction without a savepoint (a failed write fails the request, which Hermes retries, and takes the delivery
record with it): `AGENT_SESSION_STARTED` (`model`, `platform`, `profile`), `AGENT_TOOL_CALLED` (`tool`, `status`,
`error_type`, `duration_ms`, `tool_call_id`, `turn_id`; `tool_call_count` goes up in the same transaction),
`AGENT_APPROVAL_REQUESTED` (`pattern_key`, `pattern_keys`, `surface`), `AGENT_APPROVAL_RESOLVED` (`choice`,
`decided_by`, `pattern_key`), `AGENT_SUBAGENT_STARTED` / `_STOPPED` on the parent's session (`child_session_id`,
`child_agent_session_id`, `child_role`, `child_subagent_id`; a stop adds `child_status`, `duration_ms` and `tools`, the
tool names only) and `AGENT_SESSION_ENDED` (`completed`, `interrupted`). Every row has `user_id` = the receiver's
account, `agent_session_id`, `project_id` from the session's issue when it has one, and `details.source = "hermes"`,
`event` and `delivery_id`. Never tool arguments, results or error messages, approval commands or descriptions, goals,
summaries or `cwd`. A Hermes tool named like one of `PROJECT_FREE_TOOLS` is stored as `hermes:<name>`. Category
Agents. `HERMES_EVENT_REJECTED` (Agents; `reason`, `receiver_id` when known, the `X-Hermes-Event` header) is buffered
with the request so it survives the 4xx; an unknown receiver is written at most once a minute per address.
`HERMES_RECEIVER_CREATED` / `_UPDATED` / `_DELETED` (Administration; actor = whoever made the change; `receiver_id`,
`name`, `target_user_id`, `target_login`; an update adds `changes`, `secret_rotated` and `is_active`) never hold the
token or the secret.

**External systems (credential broker).** Registration and deletion write
`EXTERNAL_SYSTEM_REGISTERED` and `EXTERNAL_SYSTEM_DELETED` (Administration). They record the actor,
system ID, name and type, and the API key ID when present. The system configuration and credential
material stay out of these events. All lifecycle events commit with the system change.
`CredentialBrokerService.deactivate_system` / `reactivate_system` set
`external_systems.is_active` and write `EXTERNAL_SYSTEM_DEACTIVATED` / `_REACTIVATED` (Administration; actor = the
administrator; `resource_type = "external_system"`; `system_id`, `name`, `system_type`, `credentials` = how many
unexpired, unrevoked credentials the change paused or brought back, and `api_key_id` when an API key made it). A call
that changes nothing writes nothing. While a system is off, `issue_credential` raises `external_system_inactive` (409)
and `validate_credential` rejects its credentials, because it reads the system's flag with the credential. Issuing
reads the system `FOR SHARE`, so it waits for a deactivation under way (`FOR UPDATE`). Deactivation
revokes nothing: reactivation brings back the credentials that have neither expired nor been revoked. To take them
away for good, revoke them (`revoke_credential`). Deactivating takes access away,
so an admin API key may do it; reactivating re-enables credentials and needs a session (`require_admin_session_api`).
The reactivation preview reports how many credentials are restorable at read time. Reactivation returns
the number restored by the action, which is zero if the system was already active.

**Single sign-on events.** Each one is recorded by one function in `specivo.services.sso.events` (provider
configuration through `ProviderService._emit`), which also writes a structured `specivo.sso` log line
(`extra`: `event`, `request_id`, `audit`), so the trail also reaches the application log.

| Event | Actor (`user_id`) | Details |
|-------|-------------------|---------|
| `SSO_LOGIN_SUCCESS` | the user | `method`, `provider`, `iss`, `sub_hash` |
| `SSO_LOGIN_FAILURE` | none | `method`, `provider`, `iss`, `reason` (the `sso_*` error code) |
| `SSO_USER_PROVISIONED` | the new user | `provider`, `iss`, `sub_hash`, `user_id` |
| `SSO_ACCOUNT_LINKED` | the user (admin for an admin link) | `provider`, `iss`, `sub_hash`, `user_id`, `method` |
| `SSO_ACCOUNT_UNLINKED` | the user or the admin | `provider`, `iss`, `sub_hash`, `user_id`, `by`, `sessions_revoked` |
| `SSO_ROLES_SYNCED` | the user | `provider`, `sub_hash`, `admin_before`, `admin_after`, `groups_added`, `groups_removed` (user group ids) |
| `SSO_GROUPS_OVERAGE` | the user, if known | `provider`, `sub_hash`, `user_id`, `denied` |
| `SSO_LOGOUT` | the user | `provider`, `iss`, `sub_hash`, `user_id`, `idp_redirect` |
| `SSO_BACKCHANNEL_LOGOUT` | none (the IdP) | `provider`, `iss`, `sub_hash`, `by` (`sid`/`sub`), `sessions_revoked` |
| `SSO_PROVIDER_CREATED` / `_UPDATED` / `_DELETED` / `_SECRET_CHANGED` | the admin | `provider`, `iss`, `provider_id`, `fields` (names only); a delete adds its counts |
| `USER_DEPROVISIONED` | the admin, or none | `provider`, `user_id`, `reason`, `sessions_revoked` |
| `SESSIONS_REVOKED` | `actor_id` passed to `SessionService` | `reason`, `user_ids`, `session_count`, `row_count` |

`SSO_LOGIN_SUCCESS` / `SSO_LOGIN_FAILURE` replace the generic login events for SSO. `sub_hash` is the first 16 hex characters of SHA-256 of the subject. Details
never hold tokens, codes, verifiers, secrets, claim sets or group names.

## Consequences

**Positive:**
- Consistent patterns across all modules reduce cognitive load -- once you have seen one router/service/model, you know the structure of all of them.
- The `AppError` hierarchy with uniform JSON envelope means clients need a single error-handling path.
- Transaction-rollback test isolation keeps the test suite fast even as it grows.
- The plugin system lets an install add hashers, routes and templates without modifying the core.
- Stateless services with explicit session passing make testing straightforward (no hidden global state).

**Negative:**
- Module-level service singletons (`_service = IssueService()`) import eagerly at module load time, which can cause import-order issues during testing. The lazy import pattern is the established workaround.
- The `get_db()` dependency committing on clean exit means services must not call `session.commit()` -- a deviation from some common patterns that must be clearly documented.
- Raw ASGI middleware is more verbose than `BaseHTTPMiddleware` but is necessary for asyncpg compatibility.

## Not Chosen

- **BaseHTTPMiddleware** -- creates an extra task group that causes "Future attached to a different loop" errors with asyncpg in tests. Raw ASGI middleware avoids this.
- **Global session / unit-of-work pattern** -- rejected in favor of the FastAPI dependency-injected session, which provides clear transaction boundaries per request.
- **Service base class** -- composition is preferred. A common base class was considered but would add coupling between unrelated services without meaningful code reuse.
- **PUT for updates** -- PATCH is used exclusively since all updates are partial.
