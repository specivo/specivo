"""The issues, comments, wiki pages and meetings a decision names: resolving them on a write, showing them on a read.

**Writing** (:func:`resolve_source`, :func:`resolve_target`). A source is an
issue (``ACME-12``), a comment of an issue or a page (``ACME-12#3``,
``wiki:ACME/slug#2``), a wiki page (``wiki:ACME/slug``), a meeting
(``meeting:ACME/4``) or one passage of it (``meeting:ACME/4#p20``: stored as
an excerpt of that passage, made when the decision is written, under the
transcript's lock, :func:`materialize`; a decision marked from a selection
of passages names its excerpt directly); a link
target is an issue or a page. A meeting must be one the writer may open
(``meeting_visibility``, which for an agent means its person may open it
too); otherwise it is the same 422 as a missing one. The writer must be able to open it now, by the rules of
the issue and wiki pages (a private comment: their own, or ``view_private_notes``).
One that does not exist and one they may not open answer the same 422 so a write cannot probe for hidden items. An agent
acting for a person: the "on behalf of" guard checks the person sees the
item (``decision_access.require_manage``), and a private comment must be
readable by the person too.

**Reading** (:func:`load_view`). For a batch of decisions and links, what one
reader may be shown: a source or a target the reader may not open is left
out entirely (no key, no title, no hint that there was one), exactly as when
there is none. Visibility goes through the link graph's reader
(``entity_link_reader.GraphReader``), the same rules as every other read.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.journal import Journal
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, Meeting
from specivo.models.project import Project
from specivo.schemas.excerpt import parts_out
from specivo.services import acting_principal
from specivo.services.entity_link_refs import ANCHOR_COMMENT, ANCHOR_PASSAGE, ItemRef, RefError
from specivo.services.entity_link_types import (
    ISSUE,
    MEETING,
    WIKI_PAGE,
    item_ref,
    item_type,
    parse_item_ref,
    resolve_item_ref,
)
from specivo.services.permission_service import Permission, check_permission, projects_granting

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.api import PassageRef
    from specivo.models.decision import Decision, DecisionLink
    from specivo.models.user import User
    from specivo.services.entity_link_model import LinkNode, NodeKey

SOURCE_ISSUE = "issue"
SOURCE_COMMENT = "comment"
SOURCE_WIKI_PAGE = "wiki_page"
SOURCE_MEETING = "meeting"
SOURCE_PASSAGE = "passage"

CODE_SOURCE_NOT_FOUND = "source_not_found"
CODE_TARGET_NOT_FOUND = "target_not_found"
_ITEM_TYPES = (ISSUE, WIKI_PAGE)


@dataclass(frozen=True, slots=True)
class Source:
    """A decision's source as stored: one of the ids (an excerpt with its meeting), and the item the guard checks.

    ``restricted``: a meeting open to its participants only (the form warns that the statement is not).
    ``passage``: a passage named by ref that the write still has to make an excerpt of (:func:`materialize`).
    """

    issue_id: int | None = None
    journal_id: int | None = None
    wiki_page_id: int | None = None
    meeting_id: int | None = None
    excerpt_id: int | None = None
    item: acting_principal.Item | None = None
    restricted: bool = False
    passage: PassageRef | None = None

    def columns(self) -> dict[str, Any]:
        return {
            "source_issue_id": self.issue_id,
            "source_journal_id": self.journal_id,
            "source_wiki_page_id": self.wiki_page_id,
            "source_meeting_id": self.meeting_id,
            "source_excerpt_id": self.excerpt_id,
        }


NO_SOURCE = Source()


def _missing(code: str, field: str, _ref: str) -> AppError:
    """The one answer for an item that does not exist and one the writer may not open (the ref is not echoed)."""
    message = _("Source not found") if field == "source" else _("Target not found")
    return AppError(code=code, message=message, status_code=422, field=field)


async def _visible_item(session: AsyncSession, actor: User, ref: str, code: str, field: str) -> tuple[NodeKey, Any]:
    """The issue or page *ref* names if *actor* may open it, with the parsed ref; else the 422 of *code*."""
    try:
        parsed = parse_item_ref(ref)
    except RefError:
        raise _missing(code, field, ref) from None
    if parsed.type not in _ITEM_TYPES:
        raise AppError(
            code="validation_error",
            message=_("Give an issue (ACME-12) or a wiki page (wiki:ACME/slug)"),
            status_code=422,
            field=field,
        )
    try:
        node = await resolve_item_ref(session, actor, item_ref(parsed.type, parsed.project_key, parsed.key))
    except AppError as exc:
        if exc.status_code in (401, 403, 404):
            raise _missing(code, field, ref) from None
        raise
    return node, parsed


async def resolve_target(session: AsyncSession, actor: User, ref: str) -> NodeKey:
    """The issue or wiki page *ref* (no anchor) names, if *actor* may open it; else 422 ``target_not_found``."""
    node, parsed = await _visible_item(session, actor, ref, CODE_TARGET_NOT_FOUND, "target")
    if parsed.anchor is not None:
        raise AppError(
            code="validation_error",
            message=_("A link goes to an issue or a page, not to a comment"),
            status_code=422,
            field="target",
        )
    return node


async def resolve_source(session: AsyncSession, actor: User, ref: str) -> Source:
    """The source *ref* names (see the module docstring); 422 ``source_not_found`` for one *actor* may not open."""
    meeting_source = await _meeting_source(session, actor, ref)
    if meeting_source is not None:
        return meeting_source
    node, parsed = await _visible_item(session, actor, ref, CODE_SOURCE_NOT_FOUND, "source")
    item: acting_principal.Item = (node[0], int(node[1]))
    if parsed.anchor is None:
        if node[0] == ISSUE:
            return Source(issue_id=item[1], item=item)
        return Source(wiki_page_id=item[1], item=item)
    if parsed.anchor.kind != ANCHOR_COMMENT:  # pragma: no cover - the grammar gives issues and pages no other anchor
        raise _missing(CODE_SOURCE_NOT_FOUND, "source", ref)
    parent = Journal.issue_id if node[0] == ISSUE else Journal.wiki_page_id
    journal = await session.scalar(
        select(Journal).where(parent == item[1], Journal.sequence == parsed.anchor.number, Journal.notes.is_not(None))
    )
    if journal is None or not await note_readable(session, actor, journal):
        raise _missing(CODE_SOURCE_NOT_FOUND, "source", ref)
    await _person_reads_note(session, actor, journal)
    return Source(journal_id=journal.id, item=item)


def _parsed_meeting(ref: str) -> ItemRef | None:
    try:
        parsed = parse_item_ref(ref)
    except RefError:
        return None
    return parsed if parsed.type == MEETING else None


async def _meeting_source(session: AsyncSession, actor: User, ref: str) -> Source | None:
    """The meeting or passage *ref* names, if it is a meeting ref; 422 ``source_not_found`` unless *actor* opens it.

    None when *ref* is not a meeting ref (the caller tries the other kinds).
    """
    parsed = _parsed_meeting(ref)
    if parsed is None:
        return None
    from specivo.services.meeting_visibility import visible_meetings_clause

    meeting = await session.scalar(
        select(Meeting)
        .join(Project, Project.id == Meeting.project_id)
        .where(
            Project.key == (parsed.project_key or "").upper(),
            Meeting.number == int(parsed.key),
            await visible_meetings_clause(session, actor),
        )
    )
    if meeting is None:
        raise _missing(CODE_SOURCE_NOT_FOUND, "source", ref)
    anchor = parsed.anchor
    number = anchor.number if anchor is not None and anchor.kind == ANCHOR_PASSAGE else None
    return await meeting_passage_source(session, meeting, number, ref)


async def meeting_passage_source(session: AsyncSession, meeting: Meeting, number: int | None, ref: str = "") -> Source:
    """*meeting* (the caller checked it may be opened) as a source, or its passage *number* (422 when it has none).

    A passage is not stored yet: :func:`materialize` makes its excerpt when the decision is written.
    """
    restricted = meeting.visibility == VISIBILITY_PARTICIPANTS
    if number is None:
        return Source(meeting_id=meeting.id, restricted=restricted)
    passage = await conversations.passage_by_number(
        session, meeting.conversation_id, conversations.KIND_MEETING, number
    )
    if passage is None:
        raise _missing(CODE_SOURCE_NOT_FOUND, "source", ref)
    return Source(meeting_id=meeting.id, restricted=restricted, passage=passage)


def meeting_excerpt_source(meeting: Meeting, excerpt_id: int) -> Source:
    """An excerpt of *meeting* (the caller checked both) as a source."""
    return Source(
        meeting_id=meeting.id, excerpt_id=excerpt_id, restricted=meeting.visibility == VISIBILITY_PARTICIPANTS
    )


def _whole_passage(ref: conversations.ExcerptRef | None, passage_id: uuid.UUID) -> bool:
    if ref is None or len(ref.parts) != 1:
        return False
    part = ref.parts[0]
    return part.passage_id == passage_id and part.end_passage_id is None and part.span_start is None


async def materialize(
    session: AsyncSession, source: Source, actor: User, current_excerpt_id: int | None = None
) -> Source:
    """*source* with its passage stored as an excerpt of that whole passage; any other source as it is.

    Under the transcript's lock (it queues with edits that move or remove the
    passage), the passage is read again: gone since, 422 ``source_not_found``.
    A decision whose source already is the whole of that passage
    (*current_excerpt_id*) keeps its excerpt.
    """
    from dataclasses import replace

    from specivo.services.provenance import stamp

    passage = source.passage
    if passage is None or source.meeting_id is None:
        return source
    meeting = await session.get(Meeting, source.meeting_id)
    if meeting is None:  # pragma: no cover - the meeting was found a moment ago
        raise _missing(CODE_SOURCE_NOT_FOUND, "source", "")
    # The lock comes first: a delete that removes the current excerpt queues before or after this read.
    await conversations.lock(session, await conversations.get(session, meeting.conversation_id))
    if current_excerpt_id is not None:
        current = (await conversations.excerpts_by_ids(session, [current_excerpt_id])).get(current_excerpt_id)
        if _whole_passage(current, passage.id):
            return replace(source, excerpt_id=current_excerpt_id, passage=None)
    again = await conversations.passage_by_number(
        session, meeting.conversation_id, conversations.KIND_MEETING, passage.number
    )
    if again is None:
        raise _missing(CODE_SOURCE_NOT_FOUND, "source", "")
    excerpt = await conversations.create_excerpt(
        session,
        meeting.conversation_id,
        conversations.KIND_MEETING,
        [conversations.ExcerptPartIn(again.number)],
        stamp(actor).columns(),
    )
    return replace(source, excerpt_id=excerpt.id, passage=None)


async def note_readable(session: AsyncSession, user: User, journal: Journal) -> bool:
    """Whether *user* may read the comment *journal*: not private, their own, or ``view_private_notes``."""
    if not journal.is_private or journal.user_id == user.id:
        return True
    return await check_permission(user, journal.project_id, Permission.VIEW_PRIVATE_NOTES, session)


async def _person_reads_note(session: AsyncSession, actor: User, journal: Journal) -> None:
    """An agent acting for a person names a private comment only when the person may read it too (403, audited)."""
    from specivo.models.user import User as UserModel

    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else or not journal.is_private:
        return
    person = await session.get(UserModel, principal.on_behalf_of_id)
    if person is not None and await note_readable(session, person, journal):
        return
    await acting_principal.refuse(
        session,
        actor,
        principal,
        Permission.MANAGE_DECISIONS,
        journal.project_id,
        acting_principal.CODE_NOT_PERMITTED,
    )


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ItemsView:
    """What one reader may be shown of the sources and link targets of some decisions."""

    # Visible issues and pages, described.
    nodes: dict[NodeKey, LinkNode] = field(default_factory=dict)
    # Readable comments: journal id -> (its issue or page, its sequence).
    comments: dict[int, tuple[NodeKey, int]] = field(default_factory=dict)
    # Meetings the reader may open, described; the excerpts of their decisions (in their own meeting), and the
    # first passages of those excerpts.
    meetings: dict[int, LinkNode] = field(default_factory=dict)
    excerpts: dict[int, conversations.ExcerptRef] = field(default_factory=dict)
    passages: dict[uuid.UUID, PassageRef] = field(default_factory=dict)

    def source(self, decision: Decision) -> dict[str, Any] | None:
        """The source of *decision* as the reader may see it, or None (none, gone, or hidden)."""
        return self.shown(stored_source(decision))

    def shown(self, source: Source) -> dict[str, Any] | None:
        """*source* (stored or about to be) as the reader may see it, or None (none, gone, or hidden)."""
        if source.meeting_id is not None:
            return self._meeting_source(source.meeting_id, source.excerpt_id)
        if source.issue_id is not None:
            return self._item_source(SOURCE_ISSUE, (ISSUE, source.issue_id))
        if source.wiki_page_id is not None:
            return self._item_source(SOURCE_WIKI_PAGE, (WIKI_PAGE, source.wiki_page_id))
        if source.journal_id is not None and source.journal_id in self.comments:
            parent, sequence = self.comments[source.journal_id]
            node = self.nodes.get(parent)
            if node is None:
                return None
            url = f"{node.url}#journal-{source.journal_id}" if parent[0] == ISSUE else node.url
            return {"type": SOURCE_COMMENT, "ref": f"{node.ref}#{sequence}", "title": node.title, "url": url}
        return None

    def _meeting_source(self, meeting_id: int, excerpt_id: int | None) -> dict[str, Any] | None:
        """A meeting the reader may open, or the excerpt of it that is still there; else None."""
        node = self.meetings.get(meeting_id)
        if node is None:
            return None
        out: dict[str, Any] = {"type": SOURCE_MEETING, "ref": node.ref, "title": node.title, "url": node.url}
        excerpt = self.excerpts.get(excerpt_id) if excerpt_id is not None else None
        passage = self.passages.get(excerpt.parts[0].passage_id) if excerpt is not None and excerpt.parts else None
        if excerpt is None or passage is None:
            return out
        return {
            **out,
            "type": SOURCE_PASSAGE,
            "ref": f"{node.ref}#p{passage.number}",
            "url": f"{node.url}#p{passage.number}" if node.url else None,
            "passage_number": passage.number,
            "start_ms": passage.start_ms,
            "at": clock(passage.start_ms),
            "excerpt_id": excerpt.id,
            "parts": parts_out(excerpt),
        }

    def _item_source(self, kind: str, key: NodeKey) -> dict[str, Any] | None:
        node = self.nodes.get(key)
        if node is None:
            return None
        return {"type": kind, "ref": node.ref, "title": node.title, "url": node.url}

    def target(self, link: DecisionLink) -> LinkNode | None:
        """The target of *link* if the reader may see it, else None (the link is not shown)."""
        return self.nodes.get(target_of(link))


def target_of(link: DecisionLink) -> NodeKey:
    """``("issue", id)`` or ``("wiki_page", id)`` of a link's target."""
    if link.target_issue_id is not None:
        return (ISSUE, link.target_issue_id)
    return (WIKI_PAGE, link.target_wiki_page_id)


def stored_source(decision: Decision) -> Source:
    """The source columns of *decision* as a :class:`Source` (the guard's ``item`` left out)."""
    return Source(
        issue_id=decision.source_issue_id,
        journal_id=decision.source_journal_id,
        wiki_page_id=decision.source_wiki_page_id,
        meeting_id=decision.source_meeting_id,
        excerpt_id=decision.source_excerpt_id,
    )


def _direct_nodes(sources: list[Source], links: Iterable[DecisionLink]) -> set[NodeKey]:
    """The issues and pages named directly: link targets and issue or page sources."""
    nodes: set[NodeKey] = {target_of(link) for link in links}
    nodes |= {(ISSUE, s.issue_id) for s in sources if s.issue_id is not None}
    nodes |= {(WIKI_PAGE, s.wiki_page_id) for s in sources if s.wiki_page_id is not None}
    return nodes


async def _readable_comments(
    session: AsyncSession, reader: User, journals: list[Journal], visible: set[NodeKey]
) -> dict[int, tuple[NodeKey, int]]:
    """The comments among *journals* *reader* may read, on an issue or page they see."""
    readable = await readable_notes(session, reader, journals)
    out: dict[int, tuple[NodeKey, int]] = {}
    for journal in journals:
        if journal.id in readable and _journal_parent(journal) in visible:
            out[journal.id] = (_journal_parent(journal), journal.sequence)
    return out


async def load_view(
    session: AsyncSession, reader: User, decisions: Iterable[Decision], links: Iterable[DecisionLink] = ()
) -> ItemsView:
    """What *reader* may be shown of the sources of *decisions* and the targets of *links*, in a few queries."""
    return await load_sources_view(session, reader, [stored_source(d) for d in decisions], links)


async def describe(session: AsyncSession, reader: User, source: Source) -> dict[str, Any] | None:
    """*source* (a resolved one, not stored yet) as *reader* may see it, or None: what ``ItemsView.shown`` says."""
    return (await load_sources_view(session, reader, [source])).shown(source)


async def load_sources_view(
    session: AsyncSession, reader: User, sources: list[Source], links: Iterable[DecisionLink] = ()
) -> ItemsView:
    """What *reader* may be shown of *sources* and the targets of *links* (see :func:`load_view`)."""
    from specivo.services.entity_link_reader import GraphReader

    journal_ids = {s.journal_id for s in sources if s.journal_id is not None}
    journals = list((await session.execute(select(Journal).where(Journal.id.in_(journal_ids)))).scalars())
    nodes = _direct_nodes(sources, links) | {_journal_parent(j) for j in journals}
    view = ItemsView()
    await _load_meetings(session, reader, sources, view)
    if not nodes:
        return view
    visibility = GraphReader(session, reader)
    await visibility.load(nodes)
    visible = {node for node in nodes if visibility.visible(node)}
    view.comments = await _readable_comments(session, reader, journals, visible)
    view.nodes = await _described(session, visible)
    return view


async def _load_meetings(session: AsyncSession, reader: User, sources: list[Source], view: ItemsView) -> None:
    """The source meetings *reader* may open (``meeting_visibility``), and their excerpts still there."""
    from specivo.services.meeting_passages import excerpts_in_meetings
    from specivo.services.meeting_visibility import visible_ids

    wanted = {s.meeting_id for s in sources if s.meeting_id is not None}
    if not wanted:
        return
    opened = await visible_ids(session, reader, wanted)
    if not opened:
        return
    described = await item_type(MEETING).describe(session, opened)
    view.meetings = {key[1]: node for key, node in described.items()}
    view.excerpts = await excerpts_in_meetings(
        session, ((s.meeting_id, s.excerpt_id) for s in sources if s.meeting_id in opened)
    )
    view.passages = await conversations.passages_by_ids(
        session, {e.parts[0].passage_id for e in view.excerpts.values() if e.parts}
    )


def clock(ms: int | None) -> str | None:
    """``00:14:10`` for a passage time in milliseconds; None without one."""
    if ms is None:
        return None
    seconds = max(0, ms) // 1000
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


async def _described(session: AsyncSession, visible: set[NodeKey]) -> dict[NodeKey, LinkNode]:
    out: dict[NodeKey, LinkNode] = {}
    for node_type in _ITEM_TYPES:
        ids = {node_id for kind, node_id in visible if kind == node_type}
        if ids:
            out.update(await item_type(node_type).describe(session, ids))
    return out


def _journal_parent(journal: Journal) -> NodeKey:
    return (ISSUE, journal.issue_id) if journal.issue_id is not None else (WIKI_PAGE, journal.wiki_page_id)


async def readable_notes(session: AsyncSession, reader: User, journals: list[Journal]) -> set[int]:
    """The ids of the comments among *journals* *reader* may read (see :func:`note_readable`), in one query at most."""
    allowed = await _private_note_projects(session, reader, journals)
    return {j.id for j in journals if not j.is_private or j.user_id == reader.id or j.project_id in allowed}


async def _private_note_projects(session: AsyncSession, reader: User, journals: list[Journal]) -> set[int]:
    """The projects of the others' private comments among *journals* in which *reader* may read them."""
    wanted = {j.project_id for j in journals if j.is_private and j.user_id != reader.id}
    if not wanted:
        return set()
    projects = (await session.execute(select(Project).where(Project.id.in_(wanted)))).scalars()
    return await projects_granting(session, reader, list(projects), Permission.VIEW_PRIVATE_NOTES)
