"""Are these refs still good for this reader? :func:`resolve_refs`, the citation check.

An agent that cites ``ACME-12``, ``wiki:ACME/release-process`` or
``meeting:ACME/12#p41`` checks before it answers that the reader may still
open each one and whether it changed since a given time. For each ref the
answer says:

- ``visible``: the reader may open it now, by the same rules as everywhere
  else (issues: ``IssueService.visible_issues_clause``; wiki pages:
  ``view_wiki`` with the wiki module on; meetings:
  ``meeting_visibility.visible_meetings_clause``, which binds an agent to the
  person it works for; a comment anchor also needs the note to be readable,
  a passage anchor the passage to exist; decisions: ``view_issues`` or
  ``view_wiki`` in their project, ``decision_access``);
- ``current``: the ref of the item now, when that differs from what was
  written: a renamed project's old key, an issue moved to another project, a
  renamed wiki page (only for a visible item);
- ``url``, ``updated_at`` and ``changed`` (``updated_at`` after *since*).

A ref the reader may not open answers exactly like one that does not exist:
``visible`` false and nothing else, no "hidden" state, nothing counted. Both
go through the same statements: each item type is read in one statement for
the whole batch (never one per ref), with the visibility rule inside it or
decided for every project the batch names, so a hidden item does not cost a
statement a missing one would not. A text that is not a ref answers an
``error`` code (``entity_link_refs``: ``malformed``, ``unknown_type``,
``anchor_not_allowed``, ``unsupported_time``) or ``unsupported_type`` for a
kind of item this check does not cover yet (attachments, commits, pull
requests); the code depends on the text alone, never on what exists.

At most ``RESOLVE_REFS_MAX`` refs per call. Read-only: nothing is written here
(the MCP tool logs its call in the security audit; the REST route does not).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, case, func, literal, or_, select, true, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import RESOLVE_REFS_MAX
from specivo.core.exceptions import ValidationError
from specivo.models.decision import Decision
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.journal import Journal
from specivo.models.meeting import Meeting
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage, WikiRedirect
from specivo.services.entity_link_refs import ANCHOR_COMMENT, ANCHOR_PASSAGE, ItemRef, RefError
from specivo.services.entity_link_types import (
    DECISION,
    ISSUE,
    MEETING,
    WIKI_PAGE,
    decision_url,
    issue_url,
    meeting_url,
    parse_item_ref,
    wiki_url,
)
from specivo.services.project_keys import KeyedProject, resolve_project_keys
from specivo.services.wiki_utils import slugify

#: The error of a ref of a kind of item this check does not cover.
UNSUPPORTED_TYPE = "unsupported_type"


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
    url: str
    updated_at: datetime
    id: int
    # Issues and pages: the project (private notes); meetings: the conversation (passages).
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


def _parse(text: str) -> ItemRef | str:
    """The ref *text* is, or the error code of why it is none (or of a type not covered)."""
    try:
        ref = parse_item_ref(text)
    except RefError as exc:
        return exc.code
    return ref if ref.type in _RESOLVERS else UNSUPPORTED_TYPE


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
        changed=None if since is None else item.updated_at > since,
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
    from specivo.services.issue_service import IssueService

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
    clause = await IssueService().visible_issues_clause(session, reader)
    visible = case((clause if clause is not None else true(), True), else_=False)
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


async def readable_wiki_projects(session: AsyncSession, reader: User, project_ids: set[int]) -> set[int]:
    """Which of *project_ids* have a wiki *reader* may read (``view_wiki``, module on), at a cost that hides them.

    A non-administrator is checked over its own and the public projects, not
    over *project_ids*, so a hidden project's id costs what an unknown one
    does. An administrator reaches every project anyway (within the key's
    limit, which ``projects_granting`` applies). Also the check behind
    ``[[KEY:Page]]`` links (``wiki_link_keys``).
    """
    from specivo.services.api_key_scope import acts_as_admin
    from specivo.services.permission_service import Permission, projects_granting, user_memberships

    if acts_as_admin(reader):
        candidates = select(Project).where(Project.id.in_(project_ids))
    else:
        member_ids = set(await user_memberships(session, reader))
        candidates = select(Project).where(or_(Project.id.in_(member_ids), Project.is_public.is_(True)))
    projects = list((await session.execute(candidates)).scalars())
    return await projects_granting(session, reader, projects, Permission.VIEW_WIKI, module=True) & project_ids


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
    out: dict[ItemRef, _Found] = {}
    for ref, (project, number) in asked.items():
        if (project.id, number) in found:
            meeting_id, updated_at, conversation_id = found[(project.id, number)]
            out[ref] = _Found(
                ItemRef(MEETING, project.key, number),
                meeting_url(project.key, number),
                updated_at,
                meeting_id,
                conversation_id,
            )
    return out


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
    allowed = await _private_note_projects(session, reader, {items[r.item].home for r in refs})
    entries = await _readable_entries(
        session,
        reader,
        allowed,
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
    reader: User,
    allowed: set[int],
    *,
    on_issue: set[tuple[int, int]],
    on_page: set[tuple[int, int]],
) -> _Entries:
    """The journal entries of ``(issue id, sequence)`` and ``(page id, sequence)`` pairs that *reader* may read.

    One statement for the entries; a private note needs *View private notes*
    in its project (*allowed*) or to be the reader's own, as on the issue page.
    """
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
                Journal.project_id,
                (Journal.is_private & (Journal.user_id != reader.id)).label("others_private"),
            ).where(or_(*conditions))
        )
    ).all()
    entries: _Entries = {}
    for row in rows:
        if not row.others_private or row.project_id in allowed:
            key = (ISSUE, row.issue_id) if row.issue_id is not None else (WIKI_PAGE, row.wiki_page_id)
            entries[(*key, row.sequence)] = (row.id, row.at)
    return entries


async def _private_note_projects(session: AsyncSession, reader: User, project_ids: set[int]) -> set[int]:
    """The projects of *project_ids* in which *reader* may read every private note."""
    from specivo.services.permission_service import Permission, projects_granting

    if not project_ids:
        return set()
    projects = (await session.execute(select(Project).where(Project.id.in_(project_ids)))).scalars()
    return await projects_granting(session, reader, list(projects), Permission.VIEW_PRIVATE_NOTES)


async def _passages(session: AsyncSession, refs: list[ItemRef], items: dict[ItemRef, _Found]) -> dict[ItemRef, _Found]:
    """Passage anchors (``meeting:ACME/12#p41``) of meetings the reader may open: the passage exists."""
    from specivo.conversations import api as conversations

    if not refs:
        return {}
    times = await conversations.passage_times_by_number(
        session,
        conversations.KIND_MEETING,
        [(items[r.item].home, _anchor(r)[1]) for r in refs],
    )
    out: dict[ItemRef, _Found] = {}
    for ref in refs:
        item = items[ref.item]
        number = _anchor(ref)[1]
        if (item.home, number) in times:
            current = ItemRef(item.ref.type, item.ref.project_key, item.ref.key, ref.anchor)
            out[ref] = _Found(current, f"{item.url}#p{number}", times[(item.home, number)], item.id, item.home)
    return out


#: The item types this check covers, and the statement that reads each for a batch.
_RESOLVERS: dict[str, _Resolver] = {
    ISSUE: _issues,
    WIKI_PAGE: _wiki_pages,
    MEETING: _meetings,
    DECISION: _decisions,
}
