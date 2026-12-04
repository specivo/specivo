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
passages of a range joined with a space, from the range's start offset in
its first passage to its end offset in its last), which holds the placeholder where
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

The passages are in schema ``conv``: their text and reading order come from
the conversations facade. The two statements that page links in the order of
their passages join ``passage_links`` to ``conv.passages`` and are on the
cross-schema allow-list (``passage_link_quotes``, ``passage_link_order``);
the conversations side builds that part (``quote_columns``, ``reading_order``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.models.issue import Issue
from specivo.models.meeting import TRANSCRIPT_VERIFIED, Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.schemas.meeting import ParticipantUserOut
from specivo.schemas.passage_link import LinkProvenanceOut, MeetingQuoteOut, PassageLinkOut
from specivo.services import meeting_participants, provenance
from specivo.services.entity_link_types import ISSUE, meeting_ref
from specivo.services.meeting_link_service import describe_items, target_of, visible_items
from specivo.services.meeting_visibility import visible_meetings_clause

#: Quotes are of meetings' passage links (the statement joins ``meetings``).
_KIND = conversations.KIND_MEETING
#: A quote is cut to this many code points; of a range, at most this many passages are joined.
QUOTE_MAX_CHARS = 600


def cut_quote(text: str, limit: int = QUOTE_MAX_CHARS) -> tuple[str, bool]:
    """*text* cut to *limit* code points at a character boundary, and whether it was cut."""
    text = text.strip()
    if len(text) <= limit:
        return text, False
    try:
        point = conversations.safe_split_point(text, limit)
    except conversations.BadSplitPointError:  # pragma: no cover - the limit lies inside any longer text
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
    conversation_id = meeting.conversation_id
    links = select(
        PassageLink.id.label("link_id"),
        PassageLink.conversation_id,
        PassageLink.passage_id,
    ).where(
        PassageLink.conversation_id == conversation_id,
        await visible_targets_clause(session, reader, conversation_id),
    )
    if passage_number is not None:
        links = links.where(PassageLink.passage_number == passage_number)
    ordered = conversations.reading_order(links.subquery("links"), _KIND).subquery("ordered")
    total = int(await session.scalar(select(func.count()).select_from(ordered)) or 0)
    if total == 0:
        return [], 0
    page = list(
        (
            await session.execute(
                select(ordered.c.link_id)
                .order_by(ordered.c.passage_position, ordered.c.link_id)
                .offset(offset)
                .limit(limit)
            )
        ).scalars()
    )
    by_id = {link.id: link for link in await _links(session, page)}
    rows = [(by_id[i], by_id[i].passage_number, by_id[i].end_passage_number) for i in page if i in by_id]
    return await links_out(session, reader, rows), total


async def _links(session: AsyncSession, ids: Sequence[int]) -> list[PassageLink]:
    if not ids:
        return []
    return list((await session.execute(select(PassageLink).where(PassageLink.id.in_(ids)))).scalars())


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
            span_dropped_at=link.span_dropped_at,
            link_type=cast("Any", link.link_type),
            target_type=cast("Any", items[link.id][0]),
            target_ref=nodes[items[link.id]].ref,
            target_title=nodes[items[link.id]].title,
            url=nodes[items[link.id]].url or "",
            provenance=proven[link.id],
        )
        for link, number, end_number in shown
    ]


def _visible_links(item: tuple[str, int], visible: ColumnElement[bool]) -> Select[*tuple[Any, ...]]:
    """The links of *item* in meetings the reader may open (*visible*), with what the quote shows of the meeting."""
    target = PassageLink.target_issue_id if item[0] == ISSUE else PassageLink.target_wiki_page_id
    return (
        select(
            PassageLink.id.label("link_id"),
            PassageLink.conversation_id,
            PassageLink.passage_id,
            PassageLink.end_passage_id,
            PassageLink.end_passage_number,
            PassageLink.span_start,
            PassageLink.span_end,
            Meeting.id.label("meeting_id"),
            Meeting.number.label("meeting_number"),
            Meeting.title.label("meeting_title"),
            Meeting.starts_at.label("meeting_starts_at"),
            Meeting.transcript_status,
            Project.key.label("project_key"),
        )
        .join(Meeting, Meeting.conversation_id == PassageLink.conversation_id)
        .join(Project, Project.id == Meeting.project_id)
        .where(target == item[1], PassageLink.rejected_at.is_(None), visible)
    )


async def quotes_for(
    session: AsyncSession, item: tuple[str, int], reader: User, *, offset: int = 0, limit: int = 50
) -> tuple[list[MeetingQuoteOut], int]:
    """The quotes of *item* (``("issue", id)`` or ``("wiki_page", id)``) *reader* may see, newest meeting first."""
    links = _visible_links(item, await visible_meetings_clause(session, reader)).subquery("links")
    quotes = conversations.quote_columns(links, _KIND, QUOTE_MAX_CHARS).subquery("quotes")
    total = int(await session.scalar(select(func.count()).select_from(quotes)) or 0)
    if total == 0:
        return [], 0
    q = quotes.c
    rows = (
        await session.execute(
            select(quotes)
            .order_by(q.meeting_starts_at.desc(), q.meeting_id, q.passage_position, q.link_id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    by_id = {link.id: link for link in await _links(session, [row.link_id for row in rows])}
    rows = [row for row in rows if row.link_id in by_id]
    names = await conversations.names_of_speakers(
        session, reader, {row.passage_speaker_id for row in rows if row.passage_speaker_id is not None}
    )
    proven = await provenance_out(session, reader, list(by_id.values()))
    return [_quote(row, by_id[row.link_id], names, proven) for row in rows], total


def _quote(row: Any, link: PassageLink, names: dict[int, str], proven: dict[int, LinkProvenanceOut]) -> MeetingQuoteOut:
    end_number = row.end_passage_number
    words = row.range_text if end_number is not None else span_text(row.passage_text, link.span_start, link.span_end)
    quoted, truncated = cut_quote(words or "")
    ref = meeting_ref(row.project_key, row.meeting_number)
    speaker_id = row.passage_speaker_id
    return MeetingQuoteOut(
        link_id=link.id,
        link_type=link.link_type,
        meeting_ref=ref,
        meeting_title=row.meeting_title,
        meeting_starts_at=row.meeting_starts_at,
        passage_number=row.passage_number_now,
        end_number=end_number,
        anchor=meeting_ref(row.project_key, row.meeting_number, row.passage_number_now),
        speaker=names.get(speaker_id) if speaker_id is not None else None,
        start_ms=row.passage_start_ms,
        text=quoted,
        truncated=truncated,
        verified=row.transcript_status == TRANSCRIPT_VERIFIED,
        provenance=proven[link.id],
    )


async def link_out(session: AsyncSession, link: PassageLink, reader: User) -> PassageLinkOut | None:
    """One link as *reader* sees it; None when they may not see its target."""
    out = await links_out(session, reader, [(link, link.passage_number, link.end_passage_number)])
    return out[0] if out else None
