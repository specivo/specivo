"""Passage links: link a passage (a range, a span) to an issue or a page, confirm, reject, remove; issues from passages.

The router has found the meeting as every meetings route does
(``meeting_lookup.find_meeting``: 404 for a meeting the caller may not open,
which for an agent acting for a person means both may, rule 5 of
``meeting_visibility``), with ``manage_meetings`` for link, remove, confirm
and reject (403) and ``view_meetings`` for creating an issue.

Link, remove, confirm, reject
    The target is checked like a meeting link's
    (``meeting_link_service.authorize_target``): a target the caller may not
    see is 404, like one that does not exist; without ``edit_issues`` (an
    issue) or ``manage_wiki`` (a page) in its project, 403; then the
    "on behalf of" guard for the meeting and the target (403
    ``on_behalf_of_not_permitted``), and the meeting's row lock with the
    visibility check again under it. A link to a target the caller may not
    see cannot be removed, confirmed or rejected either (404).

    - A range (``end_number``) runs from this passage to a later one of the
      same meeting (422 ``bad_passage_range`` otherwise); a span
      (``span_start``, ``span_end``) lies inside this passage's text (422
      ``bad_link_span``) and is widened to whole characters, as a redaction is.
      A range takes either offset on its own: ``span_start`` inside its first
      passage's text, ``span_end`` inside its last's (422 ``bad_link_span``),
      widened the same way; an offset at that passage's own start or end is
      stored as none (the whole passage at that end).
    - One link per passage, type and target: 422 ``link_exists``. A rejected
      rule link to the same target gives way to the new one (so if that link
      is removed later, the rule may make its suggestion again).
    - Confirm and reject apply to links nobody made on purpose (the rule, a
      model, a suggestion): 422 ``link_not_pending`` for the others, which
      are removed instead. A rejected link stays, so the rule does not make it
      again; confirming it takes the rejection back.
    - Removing by target (:meth:`PassageLinkService.unlink_target`, for
      clients that name the passage and the target rather than a link id):
      the same checks, every link starting or ending on the passage to the
      target (or of one type) except rejected ones; nothing to remove is not
      an error.

Create an issue from a passage
    Needs ``add_issues`` in the issue's project (403; the meeting's project by
    default; a project the caller may not reach is 404) and, for an agent,
    its person's ``add_issues`` and sight of the meeting. The passage text is
    copied into the description only with ``copy_quote``, which defaults to
    false for a meeting of its participants only and for an issue in another
    project: what is copied is then
    visible to every reader of the issue (wiki section 7, rule 2). The quote
    is copied as plain text (Markdown characters escaped, ``@`` names no one,
    at most :data:`COPIED_QUOTE_MAX_CHARS`), from
    ``passages.text``, so redacted words stay the placeholder. The issue gets
    a ``created_from`` link to the passage. Like any deliberate link it
    blocks deleting the passage until it is removed (by someone with
    ``manage_meetings`` and ``edit_issues`` on the issue). ``copy_quote`` defaults to true
    only for an open meeting and an issue of the meeting's own project; the
    meeting's anchor is added only there. A later redaction does not reach a
    copy (wiki section 5, redaction).

Mark a passage as a decision
    :meth:`PassageLinkService.mark_decision` records a decision of the
    meeting's project whose source is the passage (``decision_service``):
    ``manage_decisions`` there (403), the "on behalf of" guard for it and for
    the meeting (an agent's person must hold it and open the meeting), the
    meeting's row lock with the visibility check again under it. Nothing of
    the passage is copied into the decision: its title and statement are the
    writer's, and its readers (everyone who reads the decision log) see the
    source only when they may open the meeting (``decision_items``).

Every write stamps provenance (``provenance.stamp``): a person signed in,
an agent through its key (on behalf of its person, or autonomously).
"""

from __future__ import annotations

import re

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.api import PassageRef
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, Meeting
from specivo.models.passage_link import LINK_CREATED_FROM, PassageLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.decision import DecisionCreate
from specivo.schemas.issue import IssueCreate
from specivo.schemas.passage_link import PassageIssueCreate, PassageLinkCreate
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, meeting_ref
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.meeting_link_service import authorize_target, resolve_target, target_of, visible_items
from specivo.services.passage_link_hooks import PENDING_ORIGINS
from specivo.services.passage_link_reads import cut_quote
from specivo.services.permission_service import Permission, check_permission
from specivo.services.provenance import confirmation_stamp, stamp

CODE_LINK_EXISTS = "link_exists"
CODE_BAD_RANGE = "bad_passage_range"
CODE_BAD_SPAN = "bad_link_span"
CODE_NOT_PENDING = "link_not_pending"
#: A quote copied into an issue is cut to this many code points (a long range would not fit a description).
COPIED_QUOTE_MAX_CHARS = 20_000


_MARKDOWN = re.compile(r"([\\`*_{}\[\]()#!|<>~])")
# A list marker at the start of a line ("- ", "+ ", "1. ").
_LINE_START = re.compile(r"^(\s*)([-+]|\d+\.)(\s)")
# A line of only -, = (and the escaped * and _): a thematic break or a setext heading underline.
_RULE_LINE = re.compile(r"^[\s\\*_=-]*$")
# A word joiner after "@" keeps the text as said but no longer names a login (no mention notification).
_WORD_JOINER = "\u2060"


async def _lock_transcript(session: AsyncSession, meeting: Meeting) -> None:
    """The conversation's row lock, after the meeting's: link writes queue with edits and the issue-key rule."""
    await conversations.lock(session, await conversations.get(session, meeting.conversation_id))


def _passage_not_found() -> NotFoundError:
    return NotFoundError(_("The meeting has no passage with this number"))


def _link_not_found() -> NotFoundError:
    return NotFoundError(_("Link not found"))


def escape_markdown(text: str) -> str:
    """*text* with the Markdown punctuation escaped, so a quote renders as the words that were said."""
    escaped = _MARKDOWN.sub(r"\\\1", text).replace("@", "@" + _WORD_JOINER)
    if _RULE_LINE.match(escaped) and any(c in escaped for c in "-="):
        return re.sub(r"([-=])", r"\\\1", escaped)
    return _LINE_START.sub(lambda m: f"{m.group(1)}{m.group(2)[:-1]}\\{m.group(2)[-1]}{m.group(3)}", escaped)


class PassageLinkService:
    """See the module docstring."""

    async def _passage(self, session: AsyncSession, meeting: Meeting, number: int) -> PassageRef:
        passage = await conversations.passage_by_number(
            session, meeting.conversation_id, conversations.KIND_MEETING, number
        )
        if passage is None:
            raise _passage_not_found()
        return passage

    async def _range_end(
        self, session: AsyncSession, meeting: Meeting, passage: PassageRef, end_number: int | None
    ) -> PassageRef | None:
        """The last passage of a range: a later passage of the same meeting (422 otherwise); None for no range."""
        if end_number is None or end_number == passage.number:
            return None
        end = await conversations.passage_by_number(
            session, meeting.conversation_id, conversations.KIND_MEETING, end_number
        )
        if end is None or (end.position or 0) <= (passage.position or 0):
            raise AppError(
                code=CODE_BAD_RANGE,
                message=_("A range ends on a later passage of the same meeting."),
                status_code=422,
                field="end_number",
            )
        return end

    @staticmethod
    def _span(
        passage: PassageRef, end: PassageRef | None, start: int | None, stop: int | None
    ) -> tuple[int | None, int | None]:
        """The offsets to store: a span of *passage*, or a range's start in it and stop in *end* (whole characters)."""
        if end is not None:
            return _range_offsets(passage.text, end.text, start, stop)
        if start is None and stop is None:
            return None, None
        if start is None or stop is None:
            raise _bad_span("span_end" if stop is None else "span_start")
        return _widened(passage.text, start, stop, "span_start")

    # ------------------------------------------------------------------
    # Link, remove, confirm, reject
    # ------------------------------------------------------------------

    async def link(
        self, session: AsyncSession, meeting: Meeting, number: int, data: PassageLinkCreate, actor: User
    ) -> PassageLink:
        """Link passage *number* (or a range, or a span of it) to ``data.target``; see the module docstring."""
        item = await resolve_target(session, actor, data.target)
        await authorize_target(session, meeting, item, actor)
        await _lock_transcript(session, meeting)
        passage = await self._passage(session, meeting, number)
        end = await self._range_end(session, meeting, passage, data.end_number)
        span = self._span(passage, end, data.span_start, data.span_end)
        return await self._insert(session, meeting, passage, end, span, data.link_type, item, actor)

    async def _insert(
        self,
        session: AsyncSession,
        meeting: Meeting,
        passage: PassageRef,
        end: PassageRef | None,
        span: tuple[int | None, int | None],
        link_type: str,
        item: tuple[str, int],
        actor: User,
    ) -> PassageLink:
        kind, target_id = item
        target = PassageLink.target_issue_id if kind == ISSUE else PassageLink.target_wiki_page_id
        existing = await session.scalar(
            select(PassageLink).where(
                PassageLink.passage_id == passage.id, PassageLink.link_type == link_type, target == target_id
            )
        )
        if existing is not None:
            if existing.rejected_at is None:
                raise _link_exists()
            await session.delete(existing)  # a rejected suggestion gives way to a deliberate link
            await session.flush()
        link = PassageLink(
            conversation_id=meeting.conversation_id,
            passage_id=passage.id,
            passage_number=passage.number,
            end_passage_id=end.id if end is not None else None,
            end_passage_number=end.number if end is not None else None,
            span_start=span[0],
            span_end=span[1],
            link_type=link_type,
            target_issue_id=target_id if kind == ISSUE else None,
            target_wiki_page_id=target_id if kind == WIKI_PAGE else None,
            **stamp(actor).columns(),
        )
        try:
            async with session.begin_nested():
                session.add(link)
                await session.flush()
        except IntegrityError as exc:  # pragma: no cover - the conversation's lock serialises link writes
            raise _link_exists() from exc
        return link

    async def _own_link(self, session: AsyncSession, meeting: Meeting, link_id: int, actor: User) -> PassageLink:
        """A link of *meeting* whose target *actor* sees, after the target check; 404 otherwise.

        The same lookups run whether the link is missing, of another meeting or
        of this one with a hidden target: the link by id *and* meeting in one
        statement, then the target's visibility (of a stand-in issue when there
        is no link), so the answer's timing does not tell them apart. Both kinds
        of target are looked up every time (the link's own and a stand-in of
        the other kind), so an issue and a page target run the same statements.
        """
        link = await session.scalar(
            select(PassageLink)
            .where(PassageLink.id == link_id, PassageLink.conversation_id == meeting.conversation_id)
            .execution_options(populate_existing=True)
        )
        item = target_of(link) if link is not None else (ISSUE, 0)
        stand_in = (WIKI_PAGE, 0) if item[0] == ISSUE else (ISSUE, 0)
        visible = item in await visible_items(session, actor, [item, stand_in])
        if link is None or not visible:
            raise _link_not_found()
        await authorize_target(session, meeting, item, actor)
        await _lock_transcript(session, meeting)
        # Read again under the meeting's lock: the rule or another reviewer may have changed it meanwhile.
        await session.refresh(link)
        return link

    async def unlink(self, session: AsyncSession, meeting: Meeting, link_id: int, actor: User) -> None:
        link = await self._own_link(session, meeting, link_id, actor)
        await session.delete(link)
        await session.flush()

    async def unlink_target(
        self,
        session: AsyncSession,
        meeting: Meeting,
        number: int,
        target: str,
        actor: User,
        link_type: str | None = None,
    ) -> int:
        """Remove passage *number*'s links to *target* (of *link_type*, else of every type); how many went.

        A link counts when it starts or ends (a range) on the passage, as for
        the delete refusal. The target checks of :meth:`link` (a hidden target
        is 404, 403 without the target's edit permission), so a caller learns
        nothing more from an unlink than from a link. Rejected suggestions stay (they keep the rule
        from making the link again). Nothing to remove is 0, not an error, so a
        repeat is harmless.
        """
        item = await resolve_target(session, actor, target)
        await authorize_target(session, meeting, item, actor)
        await _lock_transcript(session, meeting)
        passage = await self._passage(session, meeting, number)
        kind, target_id = item
        column = PassageLink.target_issue_id if kind == ISSUE else PassageLink.target_wiki_page_id
        # Either end, as the delete check counts it: a range ending on this passage blocks its delete too.
        ends = or_(PassageLink.passage_id == passage.id, PassageLink.end_passage_id == passage.id)
        stmt = select(PassageLink).where(ends, column == target_id, PassageLink.rejected_at.is_(None))
        if link_type is not None:
            stmt = stmt.where(PassageLink.link_type == link_type)
        found = list((await session.execute(stmt)).scalars())
        for link in found:
            await session.delete(link)
        if found:
            await session.flush()
        return len(found)

    async def confirm(self, session: AsyncSession, meeting: Meeting, link_id: int, actor: User) -> PassageLink:
        link = await self._own_link(session, meeting, link_id, actor)
        _require_pending(link)
        if link.confirmed_at is None or link.rejected_at is not None:
            for name, value in confirmation_stamp(actor).columns().items():
                setattr(link, name, value)
            link.rejected_at = None
            link.rejected_by_id = None
            await session.flush()
        return link

    async def reject(self, session: AsyncSession, meeting: Meeting, link_id: int, actor: User) -> PassageLink:
        link = await self._own_link(session, meeting, link_id, actor)
        _require_pending(link)
        if link.rejected_at is None:
            link.rejected_at = utcnow()
            link.rejected_by_id = actor.id
            await session.flush()
        return link

    # ------------------------------------------------------------------
    # Mark a passage as a decision
    # ------------------------------------------------------------------

    async def mark_decision(
        self, session: AsyncSession, meeting: Meeting, number: int, data: DecisionCreate, actor: User
    ) -> Decision:
        """Record a decision of the meeting's project decided in passage *number*; see the module docstring."""
        from specivo.services import decision_access
        from specivo.services.decision_items import meeting_passage_source
        from specivo.services.decision_service import DecisionService

        project = await session.get(Project, meeting.project_id)
        if project is None:  # pragma: no cover - the meeting's project is there
            raise _passage_not_found()
        await decision_access.require_manage(session, actor, project)
        await guard(session, actor, Permission.MANAGE_DECISIONS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_DECISIONS, meeting)
        await _lock_transcript(session, meeting)
        passage = await self._passage(session, meeting, number)
        source = await meeting_passage_source(session, meeting, passage.number)
        return await DecisionService().create(session, project, data, actor, source=source)

    # ------------------------------------------------------------------
    # Create an issue from a passage
    # ------------------------------------------------------------------

    async def create_issue(
        self, session: AsyncSession, meeting: Meeting, number: int, data: PassageIssueCreate, actor: User
    ) -> tuple[Issue, PassageLink, bool]:
        """Create an issue from passage *number* and link it ``created_from``; ``(issue, link, quote copied)``."""
        from specivo.services.issue_service import IssueService
        from specivo.services.project_service import ProjectService

        projects = ProjectService()
        if data.project_key:
            project = await projects.get_by_key(session, data.project_key.upper())
            await projects.require_project_access(session, project, actor)
        else:
            found = await session.get(Project, meeting.project_id)
            if found is None:  # pragma: no cover - the meeting's project is there
                raise _passage_not_found()
            project = found
        if not await check_permission(actor, project.id, Permission.ADD_ISSUES, session):
            raise PermissionDeniedError(_("You do not have permission to create issues in this project"))
        await guard(session, actor, Permission.ADD_ISSUES, project.id)
        await guard(session, actor, Permission.VIEW_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.VIEW_MEETINGS, meeting)
        await _lock_transcript(session, meeting)
        passage = await self._passage(session, meeting, number)
        end = await self._range_end(session, meeting, passage, data.end_number)
        copy = data.copy_quote if data.copy_quote is not None else _copies_by_default(meeting, project)
        description = data.description or ""
        if copy:
            quote = await self._quote_markdown(session, meeting, project, passage, end)
            description = f"{description}\n\n{quote}" if description else quote
        issue = await IssueService().create(
            session,
            project,
            IssueCreate(
                project_key=project.key,
                tracker_id=data.tracker_id,
                subject=data.subject,
                description=description or None,
                assigned_to_id=data.assigned_to_id,
                priority_id=data.priority_id,
            ),
            actor,
        )
        item = (ISSUE, issue.id)
        link = await self._insert(session, meeting, passage, end, (None, None), LINK_CREATED_FROM, item, actor)
        return issue, link, copy

    async def _quote_markdown(
        self,
        session: AsyncSession,
        meeting: Meeting,
        project: Project,
        passage: PassageRef,
        end: PassageRef | None,
    ) -> str:
        """The passage (or range) as a Markdown block quote, with the meeting's anchor; text escaped."""
        if end is None:
            texts = [passage.text]
        else:
            texts = await conversations.texts_between(
                session, meeting.conversation_id, conversations.KIND_MEETING, passage.position, end.position
            )
        quoted, cut = cut_quote(" ".join(texts), COPIED_QUOTE_MAX_CHARS)
        lines = [f"> {escape_markdown(line)}" if line else ">" for line in quoted.splitlines()]
        if cut:
            lines.append("> …")
        if project.id != meeting.project_id:
            # The anchor would name the meeting's project to the readers of another one.
            return "\n".join(lines)
        return "\n".join([*lines, ">", f"> {meeting_ref(project.key, meeting.number, passage.number)}"])


def _copies_by_default(meeting: Meeting, project: Project) -> bool:
    """Copy the quote unless asked: only for an open meeting, into an issue of its own project, not a public one.

    An issue elsewhere has readers the meeting does not know (another project,
    the visitors of a public one, who never hold ``view_meetings``), and a
    restricted meeting's readers are a few people: there the copy is only
    ever an explicit choice.
    """
    return meeting.visibility != VISIBILITY_PARTICIPANTS and project.id == meeting.project_id and not project.is_public


def _bad_span(field: str) -> AppError:
    return AppError(
        code=CODE_BAD_SPAN,
        message=_("The span must lie inside the passage's text."),
        status_code=422,
        field=field,
    )


def _widened(text: str, start: int, stop: int, field: str) -> tuple[int, int]:
    """``redaction_span``: *start* to *stop* of *text* on whole characters; 422 ``bad_link_span`` outside it."""
    try:
        return conversations.redaction_span(text, start, stop)
    except conversations.BadSpanError as exc:
        raise _bad_span(field) from exc


def _range_offsets(first: str, last: str, start: int | None, stop: int | None) -> tuple[int | None, int | None]:
    """A range's start in *first* and stop in *last*; one at that passage's own start or end is stored as none."""
    begin = None if start is None else _widened(first, start, len(first), "span_start")[0]
    end = None if stop is None else _widened(last, 0, stop, "span_end")[1]
    return (begin or None), (None if end == len(last) else end)


def _link_exists() -> AppError:
    return AppError(
        code=CODE_LINK_EXISTS,
        message=_("The passage is already linked to this item."),
        status_code=422,
        field="target",
    )


def _require_pending(link: PassageLink) -> None:
    if link.origin not in PENDING_ORIGINS:
        raise AppError(
            code=CODE_NOT_PENDING,
            message=_("Only a suggested link can be confirmed or rejected; remove this one instead."),
            status_code=422,
        )
