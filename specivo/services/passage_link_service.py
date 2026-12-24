"""Passage links: link a selection of passages to an issue or a page, confirm, reject, remove; issues and decisions.

Every write here names a **selection** of the meeting's passages: an
``excerpt_id`` of the meeting, or ``parts`` from which an excerpt is made on
the spot (``excerpt_service.resolve_selection``; the parts are sorted by
time and merged where they overlap or touch, 404 for an unknown passage,
422 ``bad_passage_range`` / ``bad_link_span`` for a bad range or offset).

The router has found the meeting as every meetings route does
(``meeting_lookup.find_meeting``: 404 for a meeting the caller may not open,
which for an agent acting for a person means both may, rule 5 of
``meeting_visibility``), with ``manage_meetings`` for link, remove, confirm
and reject (403) and ``view_meetings`` for creating an issue and marking a
decision.

Link, remove, confirm, reject
    The target is checked like a meeting link's
    (``meeting_link_service.authorize_target``): a target the caller may not
    see is 404, like one that does not exist; without ``edit_issues`` (an
    issue) or ``manage_wiki`` (a page) in its project, 403; then the
    "on behalf of" guard for the meeting and the target (403
    ``on_behalf_of_not_permitted``), and the meeting's row lock with the
    visibility check again under it, then the transcript's lock. A link to a
    target the caller may not see cannot be removed, confirmed or rejected
    either (404).

    - One link per excerpt, type and target: 422 ``link_exists``. A rejected
      rule link to the same target gives way to the new one (so if that link
      is removed later, the rule may make its suggestion again).
    - Confirm and reject apply to links nobody made on purpose (the rule, a
      model, a suggestion): 422 ``link_not_pending`` for the others, which
      are removed instead. A rejected link stays, so the rule does not make it
      again; confirming it takes the rejection back.
    - Removing by target (:meth:`PassageLinkService.unlink_target`, for
      clients that name a passage and the target rather than a link id):
      the same checks, every link to the target (or of one type) whose
      excerpt takes in the passage, except rejected ones; nothing to remove
      is not an error.

Create an issue from passages
    Needs ``add_issues`` in the issue's project (403; the meeting's project by
    default; a project the caller may not reach is 404) and, for an agent,
    its person's ``add_issues`` and sight of the meeting. The quoted words
    are copied into the description only with ``copy_quote``, which defaults
    to false for a meeting of its participants only and for an issue in
    another project: what is copied is then visible to every reader of the
    issue (wiki section 7, rule 2). The quote is copied as plain text
    (Markdown characters escaped, ``@`` names no one, at most
    :data:`COPIED_QUOTE_MAX_CHARS`, ``…`` between parts), from
    ``passages.text``, so redacted words stay the placeholder. The issue gets
    a ``created_from`` link to the excerpt. Like any deliberate link it
    blocks deleting the passages at its parts' ends until it is removed (by
    someone with ``manage_meetings`` and ``edit_issues`` on the issue).
    ``copy_quote`` defaults to true only for an open meeting and an issue of
    the meeting's own project; the meeting's anchor is added only there. A
    later redaction does not reach a copy, so the copy is recorded (in
    ``passage_quote_copies``, which outlives the link) and a redaction lists
    the issues holding it (``quote_copies``). In a
    meeting with any redaction the words are never copied, whatever
    ``copy_quote`` says: the description gets only the anchor (in the
    meeting's project), and the answer says why (``meeting_has_redactions``).

Mark a selection as a decision
    :meth:`PassageLinkService.mark_decision` records a decision of the
    meeting's project whose source is the excerpt (``decision_service``):
    ``manage_decisions`` there (403), the "on behalf of" guard for it and for
    the meeting (an agent's person must hold it and open the meeting), the
    meeting's row lock with the visibility check again under it, and the
    transcript's lock. Nothing of the passages is copied into the decision:
    its title and statement are the writer's, and its readers (everyone who
    reads the decision log) see the source only when they may open the
    meeting (``decision_items``). The dialog prefills them from the
    selection, so the decision is recorded as an ``unknown`` quote copy
    (``quote_copies.record_decision``) and a redaction of the meeting lists it.

Every write stamps provenance (``provenance.stamp``): a person signed in,
an agent through its key (on behalf of its person, or autonomously). An
excerpt made on the spot carries the same provenance as the write.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, Meeting
from specivo.models.passage_link import LINK_CREATED_FROM, PassageLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.decision import PassageDecisionCreate
from specivo.schemas.issue import IssueCreate
from specivo.schemas.passage_link import PassageIssueCreate, PassageLinkCreate, QuoteNotCopiedReason
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, meeting_ref
from specivo.services.excerpt_service import drop_unreferenced_rule_excerpts, lock_transcript, resolve_selection
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.meeting_link_service import authorize_target, resolve_target, target_of, visible_items
from specivo.services.passage_link_hooks import PENDING_ORIGINS
from specivo.services.permission_service import Permission, check_permission
from specivo.services.provenance import confirmation_stamp, stamp
from specivo.services.quote_copies import copy_forbidden
from specivo.services.quote_copies import record as record_copy

CODE_LINK_EXISTS = "link_exists"
#: Why the quote was not copied into an issue created from passages (``PassageIssueOut.quote_not_copied_reason``).
NOT_REQUESTED: QuoteNotCopiedReason = "not_requested"
MEETING_HAS_REDACTIONS: QuoteNotCopiedReason = "meeting_has_redactions"
NO_WORDS: QuoteNotCopiedReason = "no_words"
CODE_NOT_PENDING = "link_not_pending"
#: A quote copied into an issue is cut to this many code points (a long excerpt would not fit a description).
COPIED_QUOTE_MAX_CHARS = 20_000


_MARKDOWN = re.compile(r"([\\`*_{}\[\]()#!|<>~])")
# A list marker at the start of a line ("- ", "+ ", "1. ").
_LINE_START = re.compile(r"^(\s*)([-+]|\d+\.)(\s)")
# A line of only -, = (and the escaped * and _): a thematic break or a setext heading underline.
_RULE_LINE = re.compile(r"^[\s\\*_=-]*$")
# A word joiner after "@" keeps the text as said but no longer names a login (no mention notification).
_WORD_JOINER = "\u2060"


@dataclass(frozen=True, slots=True)
class CreatedIssue:
    """An issue created from passages: its ``created_from`` link, whether the quote was copied, and if not why."""

    issue: Issue
    link: PassageLink
    copied: bool
    not_copied_reason: QuoteNotCopiedReason | None


def conversations_passage_not_found() -> NotFoundError:
    return NotFoundError(_("The meeting has no passage with this number"))


async def _same_passage_links(
    session: AsyncSession,
    meeting: Meeting,
    excerpt: conversations.ExcerptRef,
    link_type: str,
    item: tuple[str, int],
) -> list[PassageLink]:
    """The links of this type and target on other excerpts quoting exactly what *excerpt* quotes."""
    kind, target_id = item
    target = PassageLink.target_issue_id if kind == ISSUE else PassageLink.target_wiki_page_id
    stmt = select(PassageLink).where(
        PassageLink.conversation_id == meeting.conversation_id,
        PassageLink.link_type == link_type,
        target == target_id,
        PassageLink.excerpt_id != excerpt.id,
    )
    rows = list((await session.execute(stmt)).scalars())
    if not rows:
        return []
    others = await conversations.excerpts_by_ids(session, {row.excerpt_id for row in rows})
    wanted = _shape(excerpt)
    return [row for row in rows if row.excerpt_id in others and _shape(others[row.excerpt_id]) == wanted]


def _shape(excerpt: conversations.ExcerptRef) -> tuple[tuple[object, ...], ...]:
    """What an excerpt quotes: its parts' passages and offsets."""
    return tuple((p.passage_id, p.end_passage_id, p.span_start, p.span_end) for p in excerpt.parts)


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

    # ------------------------------------------------------------------
    # Link, remove, confirm, reject
    # ------------------------------------------------------------------

    async def link(self, session: AsyncSession, meeting: Meeting, data: PassageLinkCreate, actor: User) -> PassageLink:
        """Link the selection of ``data`` to ``data.target``; see the module docstring."""
        item = await resolve_target(session, actor, data.target)
        await authorize_target(session, meeting, item, actor)
        await lock_transcript(session, meeting)
        excerpt = await resolve_selection(session, meeting, data, actor)
        if data.excerpt_id is None:
            await self._refuse_same_passages(session, meeting, excerpt, data.link_type, item)
        return await self._insert(session, meeting, excerpt.id, data.link_type, item, actor)

    async def _refuse_same_passages(
        self,
        session: AsyncSession,
        meeting: Meeting,
        excerpt: conversations.ExcerptRef,
        link_type: str,
        item: tuple[str, int],
    ) -> None:
        """422 ``link_exists`` when another excerpt of the same passages already has this link (a repeat).

        Parts given inline make a new excerpt each time; a repeat of the same
        selection still finds the link it made. A rejected suggestion of the
        same passages gives way to the new link.
        """
        same = await _same_passage_links(session, meeting, excerpt, link_type, item)
        if any(row.rejected_at is None for row in same):
            await conversations.delete_excerpts(session, [excerpt.id])
            raise _link_exists()
        if same:  # rejected suggestions give way
            for row in same:
                await session.delete(row)
            await session.flush()
            await drop_unreferenced_rule_excerpts(session, {row.excerpt_id for row in same})

    async def _insert(
        self,
        session: AsyncSession,
        meeting: Meeting,
        excerpt_id: int,
        link_type: str,
        item: tuple[str, int],
        actor: User,
    ) -> PassageLink:
        kind, target_id = item
        target = PassageLink.target_issue_id if kind == ISSUE else PassageLink.target_wiki_page_id
        existing = await session.scalar(
            select(PassageLink).where(
                PassageLink.excerpt_id == excerpt_id, PassageLink.link_type == link_type, target == target_id
            )
        )
        if existing is not None:
            if existing.rejected_at is None:
                raise _link_exists()
            await session.delete(existing)  # a rejected suggestion gives way to a deliberate link
            await session.flush()
        link = PassageLink(
            conversation_id=meeting.conversation_id,
            excerpt_id=excerpt_id,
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
        await lock_transcript(session, meeting)
        # Read again under the meeting's lock: the rule or another reviewer may have changed it meanwhile.
        await session.refresh(link)
        return link

    async def unlink(self, session: AsyncSession, meeting: Meeting, link_id: int, actor: User) -> None:
        link = await self._own_link(session, meeting, link_id, actor)
        excerpt_id = link.excerpt_id
        await session.delete(link)
        await session.flush()
        await drop_unreferenced_rule_excerpts(session, [excerpt_id])

    async def unlink_target(
        self,
        session: AsyncSession,
        meeting: Meeting,
        number: int,
        target: str,
        actor: User,
        link_type: str | None = None,
    ) -> int:
        """Remove the links to *target* (of *link_type*, else of every type) whose excerpt takes in passage *number*.

        How many went. The target checks of :meth:`link` (a hidden target is
        404, 403 without the target's edit permission), so a caller learns
        nothing more from an unlink than from a link. Rejected suggestions
        stay (they keep the rule from making the link again). Nothing to
        remove is 0, not an error, so a repeat is harmless.
        """
        item = await resolve_target(session, actor, target)
        await authorize_target(session, meeting, item, actor)
        await lock_transcript(session, meeting)
        if (
            await conversations.passage_by_number(session, meeting.conversation_id, conversations.KIND_MEETING, number)
            is None
        ):
            raise conversations_passage_not_found()
        covering = await conversations.excerpts_covering(
            session, meeting.conversation_id, conversations.KIND_MEETING, number
        )
        kind, target_id = item
        column = PassageLink.target_issue_id if kind == ISSUE else PassageLink.target_wiki_page_id
        stmt = select(PassageLink).where(
            PassageLink.excerpt_id.in_(sorted(covering)), column == target_id, PassageLink.rejected_at.is_(None)
        )
        if link_type is not None:
            stmt = stmt.where(PassageLink.link_type == link_type)
        found = list((await session.execute(stmt)).scalars())
        for link in found:
            await session.delete(link)
        if found:
            await session.flush()
            await drop_unreferenced_rule_excerpts(session, {link.excerpt_id for link in found})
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
    # Mark a selection as a decision
    # ------------------------------------------------------------------

    async def mark_decision(
        self, session: AsyncSession, meeting: Meeting, data: PassageDecisionCreate, actor: User
    ) -> Decision:
        """Record a decision of the meeting's project decided in the selection of ``data``; see the module."""
        from specivo.services import decision_access
        from specivo.services.decision_items import meeting_excerpt_source
        from specivo.services.decision_service import DecisionService

        project = await session.get(Project, meeting.project_id)
        if project is None:  # pragma: no cover - the meeting's project is there
            raise conversations_passage_not_found()
        await decision_access.require_manage(session, actor, project)
        await guard(session, actor, Permission.MANAGE_DECISIONS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_DECISIONS, meeting)
        await lock_transcript(session, meeting)
        excerpt = await resolve_selection(session, meeting, data, actor)
        source = meeting_excerpt_source(meeting, excerpt.id)
        return await DecisionService().create(session, project, data, actor, source=source)

    # ------------------------------------------------------------------
    # Create an issue from a selection
    # ------------------------------------------------------------------

    async def create_issue(
        self, session: AsyncSession, meeting: Meeting, data: PassageIssueCreate, actor: User
    ) -> CreatedIssue:
        """Create an issue from the selection of ``data`` and link it ``created_from``; see the module docstring."""
        from specivo.services.issue_service import IssueService

        project = await self._issue_project(session, meeting, data, actor)
        await guard(session, actor, Permission.ADD_ISSUES, project.id)
        await guard(session, actor, Permission.VIEW_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.VIEW_MEETINGS, meeting)
        await lock_transcript(session, meeting)
        excerpt = await resolve_selection(session, meeting, data, actor)
        # Read under the transcript's lock, which a redaction takes too: none can slip in before the copy.
        redacted = await copy_forbidden(session, meeting)
        wanted = data.copy_quote if data.copy_quote is not None else _copies_by_default(meeting, project)
        quote = await self._quote(session, excerpt.id)
        copy_words = quote is not None and wanted and not redacted
        added = _issue_text(meeting, project, excerpt, quote if copy_words else None, redacted=redacted)
        description = "\n\n".join(text for text in (data.description or "", added) if text)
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
        link = await self._insert(session, meeting, excerpt.id, LINK_CREATED_FROM, (ISSUE, issue.id), actor)
        # Copy or not, the issue is recorded: its subject and description are the caller's words, which may
        # hold the selection's (the dialog fills the subject from them). Every selected passage counts, also past
        # a cut quote.
        await record_copy(session, link, excerpt, quote if copy_words else None)
        await session.flush()
        if copy_words:
            return CreatedIssue(issue, link, copied=True, not_copied_reason=None)
        reason = MEETING_HAS_REDACTIONS if redacted else (NOT_REQUESTED if not wanted else NO_WORDS)
        return CreatedIssue(issue, link, copied=False, not_copied_reason=reason)

    async def _issue_project(
        self, session: AsyncSession, meeting: Meeting, data: PassageIssueCreate, actor: User
    ) -> Project:
        """The project of the new issue (the meeting's by default), where *actor* may add issues (403, 404)."""
        from specivo.services.project_service import ProjectService

        if data.project_key:
            project = await ProjectService().get_readable_by_key(session, data.project_key.upper(), actor)
        else:
            found = await session.get(Project, meeting.project_id)
            if found is None:  # pragma: no cover - the meeting's project is there
                raise conversations_passage_not_found()
            project = found
        if not await check_permission(actor, project.id, Permission.ADD_ISSUES, session):
            raise PermissionDeniedError(_("You do not have permission to create issues in this project"))
        return project

    async def _quote(self, session: AsyncSession, excerpt_id: int) -> conversations.ExcerptQuote | None:
        """The excerpt's words to copy, cut to :data:`COPIED_QUOTE_MAX_CHARS`; None when there are none."""
        quotes = await conversations.excerpt_quotes(
            session, [excerpt_id], conversations.KIND_MEETING, COPIED_QUOTE_MAX_CHARS
        )
        quote = quotes.get(excerpt_id)
        # Its first passage drifted away, or no part has words: nothing to copy.
        return quote if quote is not None and quote.parts else None


def _quote_markdown(meeting: Meeting, project: Project, quote: conversations.ExcerptQuote) -> str:
    """The quote as a Markdown block quote (``…`` between parts), with the meeting's anchor; text escaped."""
    lines = _quote_lines(quote)
    if quote.truncated:
        lines.append("> …")
    if project.id != meeting.project_id:
        # The anchor would name the meeting's project to the readers of another one.
        return "\n".join(lines)
    first = quote.parts[0].number
    return "\n".join([*lines, ">", f"> {meeting_ref(project.key, meeting.number, first)}"])


def _issue_text(
    meeting: Meeting,
    project: Project,
    excerpt: conversations.ExcerptRef,
    quote: conversations.ExcerptQuote | None,
    *,
    redacted: bool,
) -> str:
    """What the description gets: the *quote* to copy, else the anchor alone in a redacted meeting, else nothing."""
    if quote is not None:
        return _quote_markdown(meeting, project, quote)
    return _anchor(meeting, project, excerpt) if redacted else ""


def _anchor(meeting: Meeting, project: Project, excerpt: conversations.ExcerptRef) -> str:
    """The meeting's anchor at the excerpt's first passage, only in the meeting's own project (else nothing)."""
    if project.id != meeting.project_id or not excerpt.parts:
        return ""
    return meeting_ref(project.key, meeting.number, excerpt.parts[0].number)


def _quote_lines(quote: conversations.ExcerptQuote) -> list[str]:
    """The quote's parts as escaped block-quote lines, ``…`` between parts."""
    lines: list[str] = []
    for index, part in enumerate(quote.parts):
        if index:
            lines += [">", "> …", ">"]
        words = " ".join(p.text for p in part.passages if p.text)
        lines += [f"> {escape_markdown(line)}" if line else ">" for line in words.splitlines()]
    return lines


def _copies_by_default(meeting: Meeting, project: Project) -> bool:
    """Copy the quote unless asked: only for an open meeting, into an issue of its own project, not a public one.

    An issue elsewhere has readers the meeting does not know (another project,
    the visitors of a public one, who never hold ``view_meetings``), and a
    restricted meeting's readers are a few people: there the copy is only
    ever an explicit choice.
    """
    return meeting.visibility != VISIBILITY_PARTICIPANTS and project.id == meeting.project_id and not project.is_public


def _link_exists() -> AppError:
    return AppError(
        code=CODE_LINK_EXISTS,
        message=_("The excerpt is already linked to this item."),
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
