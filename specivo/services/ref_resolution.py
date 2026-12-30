"""Are these refs still good for this reader? :func:`resolve_refs`, the citation check.

An agent that cites ``ACME-12``, ``wiki:ACME/release-process`` or
``meeting:ACME/12#p41`` checks before it answers that the reader may still
open each one and whether it changed since a given time. For each ref the
answer says:

- ``visible``: the reader may open it now, by the same rules as everywhere
  else (issues: ``IssueService.visible_issues_clause``; wiki pages:
  ``view_wiki`` with the wiki module on; meetings:
  ``meeting_visibility.visible_meetings_clause``, which binds an agent to the
  person it works for; chats: ``conversations.access``, likewise; a comment anchor also needs the note to be readable,
  a passage anchor the passage to exist; decisions: ``view_issues`` or
  ``view_wiki`` in their project, ``decision_access``; attachments, commits
  and pull requests through the item they belong to, see below);
- ``current``: the ref of the item now, when that differs from what was
  written: a renamed project's old key, an issue moved to another project, a
  renamed wiki page (only for a visible item);
- ``url``, ``updated_at`` and ``changed`` (``updated_at`` after *since*). A
  meeting changes with its transcript too: its ``updated_at`` is the later of
  the meeting's own and its transcript's newest revision, so ``changed``
  turns true after a passage is edited, split, merged, deleted or redacted.

Attachments, commits and pull requests are leaves: each is visible through
the item it belongs to, by the rules of the attachment download and the link
graph, and is never more visible than that item.

- ``attachment:N``: a file on an issue (the issue is visible), on a comment
  of an issue (the issue is visible; a private note's file only for an
  administrator who reaches the project), on a wiki page (the page is live
  and its wiki readable) or on a wiki comment (administrators only, under
  the same page rule; ``wiki_read_rule``, as for downloads and the link
  graph). A meeting's recording never: it is served only by the meeting's
  own routes.
  The anonymous reader sees no attachment. ``url`` is its download.
- ``commit:<sha>`` (4 to 40 hex digits, a prefix of the SHA): a repository
  commit linked to an issue the reader may see, or a SHA written into the
  ``commits`` metadata of such an issue. ``url`` is the commit on its forge,
  else the issue's page. A commit never changes: a repository commit's
  ``updated_at`` is when it was made, and a SHA known only from metadata has
  none (``changed`` is then false).
- ``pr:N`` (the pull request's id, as the link graph writes it): a pull
  request linked to an issue the reader may see. ``url`` is the pull request
  on its forge, else the issue's page.

Versions, sprints and recurring patterns (``version:ACME/1.4.0``,
``sprint:ACME/Sprint 12``, ``pattern:ACME/3``) are read by
:mod:`specivo.services.ref_resolution_plans`, under the agenda's rule.

A ref the reader may not open answers exactly like one that does not exist:
``visible`` false and nothing else, no "hidden" state, nothing counted. Both
go through the same statements: each item type is read in one statement for
the whole batch (never one per ref), with the visibility rule inside it or
decided for every project the batch names, so a hidden item does not cost a
statement a missing one would not. A text that is not a ref answers an
``error`` code (``entity_link_refs``: ``malformed``, ``unknown_type``,
``anchor_not_allowed``, ``unsupported_time``); the code depends on the text
alone, never on what exists.

At most ``RESOLVE_REFS_MAX`` refs per call. :func:`resolve_refs` reads only;
each call is logged in the security audit as ``refs_resolved`` with the number
of refs and never the refs themselves: the MCP tool through its tool log
(``source: mcp``), the REST route through :func:`audit_resolved` (``source: api``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    DateTime,
    String,
    and_,
    case,
    column,
    false,
    func,
    literal,
    literal_column,
    null,
    or_,
    select,
    true,
    tuple_,
    union_all,
    values,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.constants import RESOLVE_REFS_MAX
from specivo.core.exceptions import ValidationError
from specivo.models.attachment import Attachment
from specivo.models.decision import Decision
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.journal import Journal
from specivo.models.meeting import Meeting
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage, WikiRedirect
from specivo.services.conversation_urls import chat_url
from specivo.services.entity_link_refs import ANCHOR_COMMENT, ANCHOR_PASSAGE, ItemRef, RefError
from specivo.services.entity_link_types import (
    ATTACHMENT,
    COMMIT,
    CONVERSATION,
    DECISION,
    ISSUE,
    MEETING,
    PULL_REQUEST,
    WIKI_PAGE,
    decision_url,
    issue_url,
    meeting_url,
    parse_item_ref,
    wiki_url,
)
from specivo.services.plan_refs import PATTERN_REF, SPRINT_REF, VERSION_REF
from specivo.services.project_keys import KeyedProject, resolve_project_keys
from specivo.services.wiki_read_rule import (
    WikiFile,
    join_live_page,
    readable_wiki_files,
    readable_wiki_projects,
    wiki_on_column,
)
from specivo.services.wiki_utils import slugify

if TYPE_CHECKING:
    from starlette.requests import Request


@dataclass(frozen=True, slots=True)
class ResolvedRef:
    """The answer for one ref; see the module docstring. Everything but ``ref`` is empty unless visible."""

    ref: str
    visible: bool = False
    current: str | None = None
    url: str | None = None
    updated_at: datetime | None = None
    changed: bool | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _Found:
    """A visible item: its ref now, its page, when it last changed, and what its anchors are read by."""

    ref: ItemRef
    # None for an item without a page.
    url: str | None
    # None for an item with no change time of its own (a commit SHA known only from issue metadata).
    updated_at: datetime | None
    id: int
    # Issues and pages: the project (private notes); meetings and chats: the conversation (passages).
    home: int


type _Resolver = Callable[
    [AsyncSession, User, list[ItemRef], dict[str, KeyedProject]], Awaitable[dict[ItemRef, _Found]]
]


async def resolve_refs(
    session: AsyncSession, reader: User, refs: Sequence[str], since: datetime | None = None
) -> list[ResolvedRef]:
    """One :class:`ResolvedRef` per ref of *refs*, in order, for *reader*; see the module docstring.

    ``ValidationError`` (422) for more than ``RESOLVE_REFS_MAX`` refs.
    """
    if len(refs) > RESOLVE_REFS_MAX:
        raise ValidationError(f"At most {RESOLVE_REFS_MAX} refs per call", field="refs")
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    parsed: dict[str, ItemRef | str] = {}
    for text in dict.fromkeys(refs):
        parsed[text] = _parse(text)
    wanted = [ref for ref in parsed.values() if isinstance(ref, ItemRef)]
    found = await _find(session, reader, wanted)
    return [_answer(text, parsed[text], found, since) for text in refs]


async def audit_resolved(session: AsyncSession, reader: User, count: int, request: Request | None = None) -> None:
    """Write the ``refs_resolved`` row of a REST call: how many refs were checked, never which.

    The MCP tool writes its row through its tool log (``source: mcp``, counted
    on the agent session); this is the same row for the REST route.
    """
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    await SecurityAuditService().log_event(
        session,
        AuditEvent.REFS_RESOLVED,
        user_id=None if reader.is_anonymous else reader.id,
        details={"count": count, "source": "api"},
        request=request,
    )


def _parse(text: str) -> ItemRef | str:
    """The ref *text* is, or the error code of why it is none."""
    try:
        return parse_item_ref(text)
    except RefError as exc:
        return exc.code


def _answer(text: str, ref: ItemRef | str, found: dict[ItemRef, _Found], since: datetime | None) -> ResolvedRef:
    if isinstance(ref, str):
        return ResolvedRef(text, error=ref)
    item = found.get(ref)
    if item is None:
        return ResolvedRef(text)
    current = item.ref.text
    return ResolvedRef(
        text,
        visible=True,
        current=current if current != ref.text else None,
        url=item.url,
        updated_at=item.updated_at,
        changed=None if since is None else item.updated_at is not None and item.updated_at > since,
    )


async def _find(session: AsyncSession, reader: User, refs: list[ItemRef]) -> dict[ItemRef, _Found]:
    """The visible items and anchors of *refs*: one statement per item type, then one per anchor kind.

    An anchored ref is answered by its anchor alone: a visible meeting does not
    make a missing passage of it visible.
    """
    if not refs:
        return {}
    items = await _items(session, reader, refs)
    anchored = [ref for ref in refs if ref.anchor is not None and ref.item in items]
    comments = [ref for ref in anchored if _anchor(ref)[0] == ANCHOR_COMMENT]
    passages = [ref for ref in anchored if _anchor(ref)[0] == ANCHOR_PASSAGE]
    return items | await _comments(session, reader, comments, items) | await _passages(session, passages, items)


async def _items(session: AsyncSession, reader: User, refs: list[ItemRef]) -> dict[ItemRef, _Found]:
    """The visible items (anchors left off) of *refs*, by item ref; one resolver call per type present."""
    keys = await resolve_project_keys(session, {ref.project_key for ref in refs if ref.project_key})
    by_type: dict[str, set[ItemRef]] = defaultdict(set)
    for ref in refs:
        by_type[ref.type].add(ref.item)
    items: dict[ItemRef, _Found] = {}
    for node_type, wanted in by_type.items():
        items |= await _RESOLVERS[node_type](session, reader, sorted(wanted, key=_order), keys)
    return items


def _anchor(ref: ItemRef) -> tuple[str, int]:
    """``(kind, number)`` of an anchored ref's anchor."""
    if ref.anchor is None:  # pragma: no cover - only called for anchored refs
        raise ValueError(f"{ref.text} has no anchor")
    return ref.anchor.kind, ref.anchor.number


def _order(ref: ItemRef) -> tuple[str, str]:
    return (ref.project_key or "", str(ref.key))


async def _issues(
    session: AsyncSession, reader: User, refs: list[ItemRef], _keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Issues by ``KEY-N``: a current key, a ref from before a move, a number under a renamed project's old key.

    The lookup order is ``IssueService.get_by_display_key``'s: the first that
    names an issue decides, and the reader's visibility is then that issue's.
    """
    pairs = [(ref.project_key, ref.key) for ref in refs]
    candidates = union_all(
        select(
            Issue.project_key.label("k"),
            Issue.sequence_number.label("n"),
            Issue.id.label("issue_id"),
            literal(0).label("rank"),
        ).where(tuple_(Issue.project_key, Issue.sequence_number).in_(pairs)),
        select(
            IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number, IssueRefAlias.issue_id, literal(1)
        ).where(tuple_(IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number).in_(pairs)),
        select(ProjectKeyAlias.old_key, Issue.sequence_number, Issue.id, literal(2))
        .join(Issue, Issue.project_id == ProjectKeyAlias.project_id)
        .where(tuple_(ProjectKeyAlias.old_key, Issue.sequence_number).in_(pairs)),
    ).subquery()
    visible = await _issue_visible_column(session, reader)
    rows = await session.execute(
        select(
            candidates.c.k,
            candidates.c.n,
            Issue.id,
            Issue.project_key,
            Issue.sequence_number,
            Issue.updated_at,
            Issue.project_id,
            visible,
        )
        .join(Issue, Issue.id == candidates.c.issue_id)
        .order_by(candidates.c.k, candidates.c.n, candidates.c.rank)
    )
    out: dict[ItemRef, _Found] = {}
    decided: set[tuple[str, int]] = set()
    for key, number, issue_id, project_key, sequence, updated_at, project_id, ok in rows:
        # The first candidate the reader may open decides: a hidden one never shadows a visible one.
        if (key, number) in decided or not ok:
            continue
        decided.add((key, number))
        display = f"{project_key}-{sequence}"
        out[ItemRef(ISSUE, key, number)] = _Found(
            ItemRef(ISSUE, project_key, sequence), issue_url(display), updated_at, issue_id, project_id
        )
    return out


#: What a key that names no project resolves to: no row has id 0, so it finds nothing, at the same cost.
_NO_PROJECT = KeyedProject(0, "")


def _project_id(keys: dict[str, KeyedProject], ref: ItemRef) -> int:
    return keys.get(str(ref.project_key), _NO_PROJECT).id


async def _wiki_pages(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Pages by project and slug (or a slug the page had before a rename), in wikis the reader may read."""
    # A key that names no project still asks (under no project id), so it costs what a hidden one does.
    asked = {ref: (_project_id(keys, ref), slugify(ref.key)) for ref in refs}
    granted = await readable_wiki_projects(session, reader, {p.id for p in keys.values()})
    pairs = sorted(set(asked.values()))
    live = WikiPage.deleted_at.is_(None)
    candidates = union_all(
        select(
            Wiki.project_id.label("pid"),
            WikiPage.slug.label("asked"),
            WikiPage.id.label("page_id"),
            literal(0).label("rank"),
        )
        .join(WikiPage, and_(WikiPage.wiki_id == Wiki.id, live))
        .where(tuple_(Wiki.project_id, WikiPage.slug).in_(pairs)),
        select(Wiki.project_id, WikiRedirect.title_from, WikiPage.id, literal(1))
        .join(WikiRedirect, WikiRedirect.wiki_id == Wiki.id)
        .join(WikiPage, and_(WikiPage.wiki_id == Wiki.id, WikiPage.slug == WikiRedirect.redirected_to, live))
        .where(tuple_(Wiki.project_id, WikiRedirect.title_from).in_(pairs)),
    ).subquery()
    rows = await session.execute(
        select(candidates.c.pid, candidates.c.asked, WikiPage.id, WikiPage.slug, WikiPage.updated_at, Project.key)
        .join(WikiPage, WikiPage.id == candidates.c.page_id)
        .join(Project, Project.id == candidates.c.pid)
        .order_by(candidates.c.pid, candidates.c.asked, candidates.c.rank)
    )
    pages: dict[tuple[int, str], _Found] = {}
    for project_id, slug_asked, page_id, slug, updated_at, project_key in rows:
        if (project_id, slug_asked) in pages or project_id not in granted:
            continue
        pages[(project_id, slug_asked)] = _Found(
            ItemRef(WIKI_PAGE, project_key, slug), wiki_url(project_key, slug), updated_at, page_id, project_id
        )
    return {ref: pages[pair] for ref, pair in asked.items() if pair in pages}


async def _meetings(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Meetings by project and number that the reader (and the person an agent works for) may open."""
    from specivo.services.meeting_visibility import visible_meetings_clause

    clause = await visible_meetings_clause(session, reader)
    asked = {ref: (keys.get(str(ref.project_key), _NO_PROJECT), ref.key) for ref in refs}
    pairs = sorted({(project.id, number) for project, number in asked.values()})
    rows = await session.execute(
        select(Meeting.project_id, Meeting.number, Meeting.id, Meeting.updated_at, Meeting.conversation_id).where(
            tuple_(Meeting.project_id, Meeting.number).in_(pairs), clause
        )
    )
    found = {(project_id, number): (meeting_id, updated, cid) for project_id, number, meeting_id, updated, cid in rows}
    transcripts = await _transcript_times(session, {cid for _, _, cid in found.values()})
    out: dict[ItemRef, _Found] = {}
    for ref, (project, number) in asked.items():
        if (project.id, number) in found:
            meeting_id, updated_at, conversation_id = found[(project.id, number)]
            out[ref] = _Found(
                ItemRef(MEETING, project.key, number),
                meeting_url(project.key, number),
                max(updated_at, transcripts.get(conversation_id, updated_at)),
                meeting_id,
                conversation_id,
            )
    return out


async def _transcript_times(session: AsyncSession, conversation_ids: set[int]) -> dict[int, datetime]:
    """When the transcript of each meeting conversation of *conversation_ids* last changed, if it ever did.

    Only the visible meetings' conversations are asked, so a hidden meeting
    costs what a missing one does (nothing here).
    """
    from specivo.conversations import api as conversations

    return await conversations.transcript_changed_at(session, conversations.KIND_MEETING, conversation_ids)


async def _decisions(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Decisions by project and number, in projects whose decisions the reader may read."""
    from specivo.services.decision_access import readable_among

    asked = {ref: (keys.get(str(ref.project_key), _NO_PROJECT), ref.key) for ref in refs}
    # A key that names no project still asks (under no project id), so it costs what a hidden one does.
    granted = await readable_among(session, reader, {p.id for p in keys.values()})
    pairs = sorted({(project.id, number) for project, number in asked.values()})
    rows = await session.execute(
        select(Decision.project_id, Decision.number, Decision.id, Decision.updated_at).where(
            tuple_(Decision.project_id, Decision.number).in_(pairs)
        )
    )
    found = {(project_id, number): (decision_id, updated) for project_id, number, decision_id, updated in rows}
    out: dict[ItemRef, _Found] = {}
    for ref, (project, number) in asked.items():
        if project.id in granted and (project.id, number) in found:
            decision_id, updated_at = found[(project.id, number)]
            out[ref] = _Found(
                ItemRef(DECISION, project.key, number),
                decision_url(project.key, number),
                updated_at,
                decision_id,
                project.id,
            )
    return out


async def _issue_visible_column(session: AsyncSession, reader: User) -> Any:
    """Whether *reader* may see the joined ``issues`` row, as a column (``IssueService.visible_issues_clause``)."""
    from specivo.services.issue_service import IssueService

    clause = await IssueService().visible_issues_clause(session, reader)
    return case((clause if clause is not None else true(), True), else_=False)


async def _attachments(
    session: AsyncSession, reader: User, refs: list[ItemRef], _keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Attachments by id, visible through their container (module docstring); one statement for the files."""
    from specivo.services.api_key_scope import admin_reaches
    from specivo.services.attachment_service import AttachmentService

    ids = sorted({int(ref.key) for ref in refs})
    issue_id = case((Attachment.container_type == "Issue", Attachment.container_id), else_=Journal.issue_id)
    # The page of a page's file or of a wiki comment's file, while it is live.
    page_id = case((Attachment.container_type == "WikiPage", Attachment.container_id), else_=Journal.wiki_page_id)
    stmt = (
        select(
            Attachment.id,
            Attachment.container_type,
            Attachment.updated_at,
            Journal.issue_id.label("journal_issue_id"),
            Journal.project_id.label("journal_project_id"),
            func.coalesce(Journal.is_private, false()).label("is_private"),
            Wiki.project_id.label("wiki_project_id"),
            wiki_on_column().label("wiki_on"),
            func.coalesce(await _issue_visible_column(session, reader), false()).label("issue_visible"),
        )
        .outerjoin(Journal, and_(Attachment.container_type == "Journal", Journal.id == Attachment.container_id))
        .outerjoin(Issue, Issue.id == issue_id)
    )
    rows = (await session.execute(join_live_page(stmt, page_id).where(Attachment.id.in_(ids)))).all()
    # The wiki rule (``wiki_read_rule``): a non-administrator's check reads its own and the public projects
    # whatever the ids, and an administrator's is decided from the row, so a file on a hidden page costs what
    # a missing file does.
    wiki_files = await readable_wiki_files(
        session,
        reader,
        [
            WikiFile(row.id, row.wiki_project_id, bool(row.wiki_on), row.container_type == "Journal")
            for row in rows
            if row.container_type == "WikiPage" or (row.container_type == "Journal" and row.journal_issue_id is None)
        ],
    )

    def journal_file(row: Any) -> bool:
        if row.journal_issue_id is None:
            return row.id in wiki_files
        return bool(row.issue_visible) and (not row.is_private or admin_reaches(reader, row.journal_project_id))

    # By container; a meeting's recording (and any other container) never.
    rules: dict[str, Callable[[Any], bool]] = {
        "Issue": lambda row: bool(row.issue_visible),
        "WikiPage": lambda row: row.id in wiki_files,
        "Journal": journal_file,
    }

    def visible(row: Any) -> bool:
        rule = rules.get(row.container_type)
        return not reader.is_anonymous and rule is not None and rule(row)

    found = {row.id: row.updated_at for row in rows if visible(row)}
    return {
        ref: _Found(ref.item, AttachmentService.download_url(int(ref.key)), found[int(ref.key)], int(ref.key), 0)
        for ref in refs
        if int(ref.key) in found
    }


def _metadata_shas() -> Any:
    """The strings of each issue's ``commits`` metadata (a string or a list), lower-cased, as a lateral table."""
    raw = Issue.issue_metadata["commits"]
    as_list = case((func.jsonb_typeof(raw) == "array", raw), else_=func.jsonb_build_array(raw))
    return func.jsonb_array_elements(as_list).table_valued("value").lateral("sha")


def _matching_metadata_shas(prefixes: list[str]) -> Any:
    """Expand each metadata entry once and keep only SHAs starting with a requested prefix."""
    shas = _metadata_shas()
    sha = func.lower(shas.c.value.op("#>>")(literal_column("'{}'::text[]")))
    # The ref parser accepts only hexadecimal prefixes; this is a bound POSIX pattern.
    pattern = "^(" + "|".join(prefixes) + ")"
    return (
        select(Issue.id.label("issue_id"), sha.label("sha"))
        .select_from(Issue)
        .join(shas, true())
        .where(
            Issue.issue_metadata.has_key("commits"),
            func.jsonb_typeof(shas.c.value) == "string",
            sha.op("~")(pattern),
        )
        .cte("matching_metadata_shas")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )


def _unambiguous_sha(matches: dict[str, _Found]) -> _Found | None:
    longest = max(matches, key=len)
    if all(longest.startswith(sha) for sha in matches):
        return matches[longest]
    return None


async def _commits(
    session: AsyncSession, reader: User, refs: list[ItemRef], _keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Resolve a prefix when the visible matches are all forms of the same SHA.

    A repository result takes precedence over metadata for the same SHA.
    Multiple links to that SHA still count as one match.
    """
    from specivo.models.repository import IssueCommitLink, RepositoryCommit

    prefixes = sorted({str(ref.key) for ref in refs})
    asked = values(column("prefix", String), name="asked").data([(prefix,) for prefix in prefixes])
    metadata = _matching_metadata_shas(prefixes)
    candidates = union_all(
        select(
            asked.c.prefix.label("prefix"),
            func.lower(RepositoryCommit.sha).label("sha"),
            IssueCommitLink.issue_id.label("issue_id"),
            RepositoryCommit.url.label("url"),
            func.coalesce(RepositoryCommit.committed_at, RepositoryCommit.created_at).label("at"),
            literal(0).label("rank"),
        )
        .select_from(asked)
        .join(RepositoryCommit, RepositoryCommit.sha.startswith(asked.c.prefix))
        .join(IssueCommitLink, IssueCommitLink.commit_id == RepositoryCommit.id),
        select(
            asked.c.prefix,
            metadata.c.sha,
            metadata.c.issue_id,
            literal(""),
            null().cast(DateTime(timezone=True)),
            literal(1),
        )
        .select_from(asked)
        .join(metadata, metadata.c.sha.startswith(asked.c.prefix)),
    ).subquery()
    rows = await session.execute(
        select(candidates, Issue.project_key, Issue.sequence_number, await _issue_visible_column(session, reader))
        .join(Issue, Issue.id == candidates.c.issue_id)
        .order_by(candidates.c.prefix, candidates.c.rank, candidates.c.at.desc().nulls_last(), Issue.id)
    )
    found: dict[str, dict[str, _Found]] = {}
    for prefix, sha, issue_id, url, at, _rank, project_key, sequence, ok in rows:
        if ok:
            page = url or issue_url(f"{project_key}-{sequence}")
            found.setdefault(prefix, {}).setdefault(sha, _Found(ItemRef(COMMIT, None, prefix), page, at, issue_id, 0))
    unique = {prefix: match for prefix, matches in found.items() if (match := _unambiguous_sha(matches)) is not None}
    return {ref: unique[str(ref.key)] for ref in refs if str(ref.key) in unique}


async def _pull_requests(
    session: AsyncSession, reader: User, refs: list[ItemRef], _keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Pull requests by id, linked to an issue the reader may see; one statement."""
    from specivo.models.repository import IssuePullRequestLink, PullRequest

    ids = sorted({int(ref.key) for ref in refs})
    rows = await session.execute(
        select(
            PullRequest.id,
            PullRequest.url,
            PullRequest.updated_at,
            Issue.project_key,
            Issue.sequence_number,
            await _issue_visible_column(session, reader),
        )
        .join(IssuePullRequestLink, IssuePullRequestLink.pull_request_id == PullRequest.id)
        .join(Issue, Issue.id == IssuePullRequestLink.issue_id)
        .where(PullRequest.id.in_(ids))
        .order_by(PullRequest.id, Issue.id)
    )
    found: dict[int, _Found] = {}
    for pr_id, url, updated_at, project_key, sequence, ok in rows:
        if pr_id not in found and ok:
            page = url or issue_url(f"{project_key}-{sequence}")
            found[pr_id] = _Found(ItemRef(PULL_REQUEST, None, pr_id), page, updated_at, pr_id, 0)
    return {ref: found[int(ref.key)] for ref in refs if int(ref.key) in found}


#: A readable journal entry by ``(item type, issue or page id, sequence)``: its id and when it last changed.
type _Entries = dict[tuple[str, int, int], tuple[int, datetime]]


async def _comments(
    session: AsyncSession, reader: User, refs: list[ItemRef], items: dict[ItemRef, _Found]
) -> dict[ItemRef, _Found]:
    """Comment anchors (``ACME-12#3``) of visible issues and pages: the entry exists and its note is readable."""
    if not refs:
        return {}
    # Decided for every project of the anchored items, private notes found or not: a hidden note costs
    # what a missing one does.
    from specivo.services.private_note_access import grants_for_projects

    grants = await grants_for_projects(session, reader, {items[r.item].home for r in refs})
    entries = await _readable_entries(
        session,
        grants.clause(),
        on_issue={(items[r.item].id, _anchor(r)[1]) for r in refs if r.type == ISSUE},
        on_page={(items[r.item].id, _anchor(r)[1]) for r in refs if r.type == WIKI_PAGE},
    )
    out: dict[ItemRef, _Found] = {}
    for ref in refs:
        item = items[ref.item]
        entry = entries.get((ref.type, item.id, _anchor(ref)[1]))
        if entry is not None:
            journal_id, at = entry
            url = f"{item.url}#journal-{journal_id}" if ref.type == ISSUE else item.url
            current = ItemRef(item.ref.type, item.ref.project_key, item.ref.key, ref.anchor)
            out[ref] = _Found(current, url, at, journal_id, item.home)
    return out


async def _readable_entries(
    session: AsyncSession,
    readable: ColumnElement[bool],
    *,
    on_issue: set[tuple[int, int]],
    on_page: set[tuple[int, int]],
) -> _Entries:
    """The readable journal entries keyed by the parent item and sequence, in one statement."""
    conditions = [
        tuple_(column, Journal.sequence).in_(sorted(pairs))
        for column, pairs in ((Journal.issue_id, on_issue), (Journal.wiki_page_id, on_page))
        if pairs
    ]
    rows = (
        await session.execute(
            select(
                Journal.issue_id,
                Journal.wiki_page_id,
                Journal.sequence,
                Journal.id,
                func.coalesce(Journal.edited_at, Journal.created_at).label("at"),
            ).where(or_(*conditions), readable)
        )
    ).all()
    entries: _Entries = {}
    for row in rows:
        key = (ISSUE, row.issue_id) if row.issue_id is not None else (WIKI_PAGE, row.wiki_page_id)
        entries[(*key, row.sequence)] = (row.id, row.at)
    return entries


async def _passages(session: AsyncSession, refs: list[ItemRef], items: dict[ItemRef, _Found]) -> dict[ItemRef, _Found]:
    """Passage anchors (``meeting:ACME/12#p41``, ``chat:ACME/7#p34``) of what the reader may open: it exists."""
    from specivo.conversations import api as conversations

    if not refs:
        return {}
    times: dict[tuple[int, int], datetime] = {}
    for node_type, kind in ((MEETING, conversations.KIND_MEETING), (CONVERSATION, conversations.KIND_CHAT)):
        wanted = [(items[ref.item].home, _anchor(ref)[1]) for ref in refs if ref.type == node_type]
        times |= await conversations.passage_times_by_number(session, kind, wanted)
    out: dict[ItemRef, _Found] = {}
    for ref in refs:
        item = items[ref.item]
        number = _anchor(ref)[1]
        if (item.home, number) in times:
            current = ItemRef(item.ref.type, item.ref.project_key, item.ref.key, ref.anchor)
            url = f"{item.url}#p{number}" if item.url is not None else None
            if ref.type == CONVERSATION:
                url = chat_url(str(item.ref.project_key), int(item.ref.key), number)
            out[ref] = _Found(current, url, times[(item.home, number)], item.id, item.home)
    return out


async def _conversations(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Chats by project and number that the reader (and the person an agent works for) may open.

    A chat changes with its messages: ``updated_at`` is its latest message, or the latest edit of one.
    """
    from specivo.conversations import api as conversations

    asked = {ref: (keys.get(str(ref.project_key), _NO_PROJECT), ref.key) for ref in refs}
    pairs = {(project.id, number) for project, number in asked.values()}
    found = await conversations.chat_graph.visible_by_number(session, reader, pairs)
    edits = await conversations.transcript_changed_at(
        session, conversations.KIND_CHAT, {chat.id for chat in found.values()}
    )
    out: dict[ItemRef, _Found] = {}
    for ref, (project, number) in asked.items():
        if (chat := found.get((project.id, number))) is not None:
            updated_at = max(chat.last_message_at or chat.created_at, edits.get(chat.id, chat.created_at))
            out[ref] = _Found(
                ItemRef(CONVERSATION, project.key, number), chat_url(project.key, number), updated_at, chat.id, chat.id
            )
    return out


async def _plans(
    session: AsyncSession, reader: User, refs: list[ItemRef], keys: dict[str, KeyedProject]
) -> dict[ItemRef, _Found]:
    """Versions, sprints or patterns (one type per call): ``ref_resolution_plans``."""
    from specivo.services.ref_resolution_plans import PLAN_RESOLVERS

    return await PLAN_RESOLVERS[refs[0].type](session, reader, refs, keys)


#: The item types this check covers, and the statement that reads each for a batch.
_RESOLVERS: dict[str, _Resolver] = {
    ISSUE: _issues,
    WIKI_PAGE: _wiki_pages,
    MEETING: _meetings,
    CONVERSATION: _conversations,
    DECISION: _decisions,
    ATTACHMENT: _attachments,
    COMMIT: _commits,
    PULL_REQUEST: _pull_requests,
    VERSION_REF: _plans,
    SPRINT_REF: _plans,
    PATTERN_REF: _plans,
}
