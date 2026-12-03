"""Reading passage links: a meeting's links, and the quotes an issue or a wiki page shows.

**Quotes** (:func:`quotes_for`): the passages linked to one issue or page,
for one reader, with the text, the speaker, the meeting, the time, whether
the transcript is verified, and the link's provenance. Only links of
meetings the reader may open are read: the meeting's read rule
(``meeting_visibility.visible_meetings_clause``, which binds an agent by the
person it works for too) is part of the one statement that selects them, so
a quote of any other meeting is never loaded, counted or hinted at. Rejected
links give no quote. The caller has checked that the reader may see the
issue or page.

The text is read from ``passages.text`` (a span of it, the passage, or the
passages of a range joined with a space), which holds the placeholder where
a redaction hid words (``transcript_redaction``): a quote never shows
redacted text, to administrators neither. It is cut to
:data:`QUOTE_MAX_CHARS` code points at a character boundary.

**A meeting's links** (:func:`links_for_reader`): the caller has checked
that the reader may open the meeting; a link to an issue or page the
reader may not see is left out in SQL, before paging and counting
(:func:`visible_targets_clause`), so neither a page's size nor the total
tells of it. Quotes need no such filter: their one target is the item the
reader asked for and may see, and the meeting's rule is in their SQL.

People in provenance are named as the reader may list them
(``meeting_participants.people_out``: "Someone" otherwise).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import Select, func, literal, or_, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations.models.conversation import KIND_MEETING
from specivo.conversations.models.passage import Passage, Speaker
from specivo.conversations.schemas.passage_link import LinkProvenanceOut, MeetingQuoteOut, PassageLinkOut
from specivo.conversations.services.speaker_service import speaker_names
from specivo.conversations.services.transcript_text import BadSplitPointError, safe_split_point
from specivo.models.issue import Issue
from specivo.models.meeting import TRANSCRIPT_VERIFIED, ExternalParticipant, Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.schemas.meeting import ParticipantUserOut
from specivo.services import meeting_participants, provenance
from specivo.services.entity_link_types import ISSUE
from specivo.services.meeting_link_service import describe_items, target_of, visible_items
from specivo.services.meeting_visibility import meeting_ref, visible_meetings_clause

#: Passage links are made on meeting transcripts only, so far.
_KIND = KIND_MEETING
#: A quote is cut to this many code points.
QUOTE_MAX_CHARS = 600
#: Of a range, at most this many passages, each cut to one more than a quote, are joined (enough for any quote).
_RANGE_MAX_PASSAGES = QUOTE_MAX_CHARS


def cut_quote(text: str, limit: int = QUOTE_MAX_CHARS) -> tuple[str, bool]:
    """*text* cut to *limit* code points at a character boundary, and whether it was cut."""
    text = text.strip()
    if len(text) <= limit:
        return text, False
    try:
        point = safe_split_point(text, limit)
    except BadSplitPointError:  # pragma: no cover - the limit lies inside any longer text
        point = limit
    return text[:point].rstrip(), True


def span_text(text: str, start: int | None, end: int | None) -> str:
    """The words a link quotes from one passage: its span, or the whole text."""
    if start is None or end is None:
        return text
    return text[start:end]


async def provenance_out(
    session: AsyncSession, reader: User, links: Sequence[PassageLink]
) -> dict[int, LinkProvenanceOut]:
    """The provenance of each link as *reader* sees its people."""
    ids = {
        uid
        for link in links
        for uid in (link.created_by_id, link.created_on_behalf_of_id, link.confirmed_by_id)
        if uid is not None
    }
    people = await meeting_participants.people_out(session, reader, ids)

    def person(uid: int | None) -> ParticipantUserOut | None:
        return people.get(uid) if uid is not None else None

    out: dict[int, LinkProvenanceOut] = {}
    for link in links:
        described = provenance.describe(link)
        out[link.id] = LinkProvenanceOut(
            origin=described["origin"],
            detail=described["detail"],
            acting=described["acting"],
            confirmation=described["confirmation"],
            created_by=person(link.created_by_id),
            on_behalf_of=person(link.created_on_behalf_of_id),
            via_api_key=link.created_via_api_key_id is not None,
            confirmed_by=person(link.confirmed_by_id),
            created_at=link.created_at,
        )
    return out


async def visible_targets_clause(session: AsyncSession, reader: User, conversation_id: int) -> ColumnElement[bool]:
    """A predicate over ``passage_links`` of *conversation_id*: the link's target is one *reader* may see.

    The issue's read rule (``IssueService.visible_issues_clause``) and the
    wiki's (``view_wiki`` with the module on, in the page's project, page not
    deleted), in SQL, so paging and counts see only the links the reader may
    see: no short page or total tells of a hidden target.
    """
    from specivo.services.issue_service import IssueService
    from specivo.services.permission_service import Permission, projects_granting

    issues = select(Issue.id)
    issue_rule = await IssueService().visible_issues_clause(session, reader)
    if issue_rule is not None:
        issues = issues.where(issue_rule)
    page_projects = list(
        (
            await session.execute(
                select(Project)
                .join(Wiki, Wiki.project_id == Project.id)
                .join(WikiPage, WikiPage.wiki_id == Wiki.id)
                .join(PassageLink, PassageLink.target_wiki_page_id == WikiPage.id)
                .where(PassageLink.conversation_id == conversation_id)
                .distinct()
            )
        ).scalars()
    )
    granted = await projects_granting(session, reader, page_projects, Permission.VIEW_WIKI, module=True)
    pages = (
        select(WikiPage.id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(Wiki.project_id.in_(sorted(granted)), WikiPage.deleted_at.is_(None))
    )
    return or_(PassageLink.target_issue_id.in_(issues), PassageLink.target_wiki_page_id.in_(pages))


async def links_for_reader(
    session: AsyncSession,
    meeting: Meeting,
    reader: User,
    passage_number: int | None = None,
    *,
    offset: int = 0,
    limit: int = 200,
) -> tuple[list[PassageLinkOut], int]:
    """A page of the meeting's links (of one passage, when given) in reading order, and how many there are.

    Only links to targets *reader* may see are selected, paged and counted
    (:func:`visible_targets_clause`).
    """
    start = aliased(Passage)
    conversation_id = meeting.conversation_id
    stmt = (
        select(PassageLink, PassageLink.passage_number, PassageLink.end_passage_number)
        .join(
            start,
            (start.kind == _KIND)
            & (start.id == PassageLink.passage_id)
            & (start.conversation_id == PassageLink.conversation_id),
        )
        .where(
            PassageLink.conversation_id == conversation_id,
            await visible_targets_clause(session, reader, conversation_id),
        )
    )
    if passage_number is not None:
        stmt = stmt.where(PassageLink.passage_number == passage_number)
    total = int(
        await session.scalar(select(func.count()).select_from(stmt.with_only_columns(PassageLink.id).subquery())) or 0
    )
    if total == 0:
        return [], 0
    rows = (await session.execute(stmt.order_by(start.position, PassageLink.id).offset(offset).limit(limit))).all()
    return await links_out(session, reader, [(link, number, end_number) for link, number, end_number in rows]), total


async def links_out(
    session: AsyncSession, reader: User, rows: Sequence[tuple[PassageLink, int, int | None]]
) -> list[PassageLinkOut]:
    """``(link, passage number, end number)`` rows as *reader* sees them; targets they may not see are left out."""
    if not rows:
        return []
    items = {link.id: target_of(link) for link, _n, _e in rows}
    nodes = await describe_items(session, await visible_items(session, reader, list(items.values())))
    shown = [(link, n, e) for link, n, e in rows if items[link.id] in nodes]
    proven = await provenance_out(session, reader, [link for link, _n, _e in shown])
    return [
        PassageLinkOut(
            id=link.id,
            passage_number=number,
            end_number=end_number,
            span_start=link.span_start,
            span_end=link.span_end,
            link_type=cast("Any", link.link_type),
            target_type=cast("Any", items[link.id][0]),
            target_ref=nodes[items[link.id]].ref,
            target_title=nodes[items[link.id]].title,
            url=nodes[items[link.id]].url or "",
            provenance=proven[link.id],
        )
        for link, number, end_number in shown
    ]


def _quotes_statement(item: tuple[str, int]) -> tuple[Select[Any], Any]:
    """The quotes of *item* (without the reader's rule), with the passage aliases it joins."""
    start, end, rng = aliased(Passage), aliased(Passage), aliased(Passage)
    # The passages of a range, in reading order, each cut to one more than a quote: enough for any quote.
    # Positions run 1..n without gaps, so the first passages of a range are a range of positions.
    range_text = (
        select(
            func.left(
                func.string_agg(
                    func.left(rng.text, QUOTE_MAX_CHARS + 1), aggregate_order_by(literal(" "), rng.position)
                ),
                QUOTE_MAX_CHARS + 1,
            )
        )
        .where(
            rng.kind == _KIND,
            rng.conversation_id == PassageLink.conversation_id,
            rng.position >= start.position,
            rng.position <= func.least(end.position, start.position + _RANGE_MAX_PASSAGES - 1),
        )
        .correlate(PassageLink, start, end)
        .scalar_subquery()
    )
    target = PassageLink.target_issue_id if item[0] == ISSUE else PassageLink.target_wiki_page_id
    stmt = (
        select(
            PassageLink,
            start.number,
            start.text,
            start.start_ms,
            start.speaker_id,
            PassageLink.end_passage_number,
            range_text,
            Meeting.number,
            Meeting.title,
            Meeting.starts_at,
            Meeting.transcript_status,
            Project.key,
        )
        .join(
            start,
            (start.kind == _KIND)
            & (start.id == PassageLink.passage_id)
            & (start.conversation_id == PassageLink.conversation_id),
        )
        .outerjoin(
            end,
            (end.kind == _KIND)
            & (end.id == PassageLink.end_passage_id)
            & (end.conversation_id == PassageLink.conversation_id),
        )
        .join(Meeting, Meeting.conversation_id == PassageLink.conversation_id)
        .join(Project, Project.id == Meeting.project_id)
        .where(target == item[1], PassageLink.rejected_at.is_(None))
    )
    return stmt, start


async def quotes_for(
    session: AsyncSession, item: tuple[str, int], reader: User, *, offset: int = 0, limit: int = 50
) -> tuple[list[MeetingQuoteOut], int]:
    """The quotes of *item* (``("issue", id)`` or ``("wiki_page", id)``) *reader* may see, newest meeting first."""
    stmt, start = _quotes_statement(item)
    visible = await visible_meetings_clause(session, reader)
    stmt = stmt.where(visible)
    total_stmt = select(func.count()).select_from(stmt.with_only_columns(PassageLink.id).subquery())
    total = int(await session.scalar(total_stmt) or 0)
    if total == 0:
        return [], 0
    rows = (
        await session.execute(
            stmt.order_by(Meeting.starts_at.desc(), Meeting.id, start.position, PassageLink.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    names = await _speaker_names(session, reader, {row[4] for row in rows if row[4] is not None})
    proven = await provenance_out(session, reader, [row[0] for row in rows])
    quotes = []
    for link, number, text, start_ms, speaker_id, end_number, joined, m_number, title, starts_at, status, key in rows:
        words = joined if end_number is not None else span_text(text, link.span_start, link.span_end)
        quoted, truncated = cut_quote(words or "")
        ref = meeting_ref(key, m_number)
        quotes.append(
            MeetingQuoteOut(
                link_id=link.id,
                link_type=link.link_type,
                meeting_ref=ref,
                meeting_title=title,
                meeting_starts_at=starts_at,
                passage_number=number,
                end_number=end_number,
                anchor=f"{ref}#p{number}",
                speaker=names.get(speaker_id) if speaker_id is not None else None,
                start_ms=start_ms,
                text=quoted,
                truncated=truncated,
                verified=status == TRANSCRIPT_VERIFIED,
                provenance=proven[link.id],
            )
        )
    return quotes, total


async def _speaker_names(session: AsyncSession, reader: User, speaker_ids: set[int]) -> dict[int, str]:
    if not speaker_ids:
        return {}
    rows = await session.execute(
        select(Speaker.id, Speaker.label, Speaker.user_id, ExternalParticipant.name)
        .outerjoin(ExternalParticipant, ExternalParticipant.id == Speaker.external_participant_id)
        .where(Speaker.id.in_(speaker_ids))
    )
    return await speaker_names(session, reader, [(sid, label, uid, name) for sid, label, uid, name in rows])


async def link_out(session: AsyncSession, link: PassageLink, reader: User) -> PassageLinkOut | None:
    """One link as *reader* sees it; None when they may not see its target."""
    out = await links_out(session, reader, [(link, link.passage_number, link.end_passage_number)])
    return out[0] if out else None
