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

A quote is the link's excerpt (``conversations.excerpt_quotes``): its parts
in time order, each with its passages, speaker and time per passage, the
parts' offsets applied. The words are read from ``passages.text``, which
holds the placeholder where a redaction hid words (``transcript_redaction``):
a quote never shows redacted text, to administrators neither. They are cut to
:data:`QUOTE_MAX_CHARS` code points over all parts, at a character boundary.

**A meeting's links** (:func:`links_for_reader`): the caller has checked
that the reader may open the meeting; a link to an issue or page the
reader may not see is left out in SQL, before paging and counting
(:func:`visible_targets_clause`), so neither a page's size nor the total
tells of it. Quotes need no such filter: their one target is the item the
reader asked for and may see, and the meeting's rule is in their SQL.

People in provenance are named by ``meeting_participants.actors_out``,
with the membership gate in private projects.

Excerpts and passages are in schema ``conv``: their text and reading order
come from the conversations facade. The statements that page links in the
order of their excerpts' first passages join ``passage_links`` to
``conv.excerpt_parts`` and ``conv.passages`` and are on the cross-schema
allow-list (``passage_link_order``); the conversations side builds that part
(``excerpt_order``). The words of a page of quotes are read afterwards, by
excerpt id.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any, cast

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.time_window import TimeWindow
from specivo.models.issue import Issue
from specivo.models.meeting import TRANSCRIPT_VERIFIED, Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.schemas.excerpt import parts_out
from specivo.schemas.meeting import ParticipantUserOut
from specivo.schemas.passage_link import (
    LinkProvenanceOut,
    MeetingQuoteOut,
    PassageLinkOut,
    QuotePartOut,
    QuotePassageOut,
)
from specivo.services import meeting_participants, provenance, quote_copies
from specivo.services.entity_link_types import ISSUE, meeting_ref
from specivo.services.meeting_link_service import describe_items, target_of, visible_items
from specivo.services.meeting_visibility import visible_meetings_clause

#: Quotes are of meetings' passage links (the statement joins ``meetings``).
_KIND = conversations.KIND_MEETING
#: A quote is cut to this many code points over all its parts.
QUOTE_MAX_CHARS = 600


cut_quote = conversations.cut_quote


async def links_by_home_project(session: AsyncSession, links: Sequence[PassageLink]) -> dict[int, list[PassageLink]]:
    """Group links by the project of their meeting or chat, whichever projects their targets belong to."""
    if not links:
        return {}
    projects = await conversations.chat_graph.project_ids(session, {link.conversation_id for link in links})
    grouped: dict[int, list[PassageLink]] = defaultdict(list)
    for link in links:
        if (project_id := projects.get(link.conversation_id)) is not None:
            grouped[project_id].append(link)
    return grouped


async def _people_by_project(
    session: AsyncSession, reader: User, links: Sequence[PassageLink]
) -> dict[int, dict[int, ParticipantUserOut]]:
    """The provenance names for each link, scoped to the project of its meeting or chat."""
    out: dict[int, dict[int, ParticipantUserOut]] = {}
    for project_id, group in (await links_by_home_project(session, links)).items():
        ids = {
            uid
            for link in group
            for uid in (link.created_by_id, link.created_on_behalf_of_id, link.confirmed_by_id)
            if uid is not None
        }
        people = await meeting_participants.actors_out(session, reader, project_id, ids, allow_public=True)
        for link in group:
            out[link.id] = people
    return out


async def provenance_out(
    session: AsyncSession, reader: User, links: Sequence[PassageLink]
) -> dict[int, LinkProvenanceOut]:
    """The provenance of each link as *reader* sees its people."""
    people_by_link = await _people_by_project(session, reader, links)
    out: dict[int, LinkProvenanceOut] = {}
    for link in links:
        people = people_by_link.get(link.id, {})
        described = provenance.describe(link)
        out[link.id] = LinkProvenanceOut(
            origin=described["origin"],
            detail=described["detail"],
            acting=described["acting"],
            confirmation=described["confirmation"],
            created_by=people.get(link.created_by_id) if link.created_by_id is not None else None,
            on_behalf_of=people.get(link.created_on_behalf_of_id) if link.created_on_behalf_of_id is not None else None,
            via_api_key=link.created_via_api_key_id is not None,
            confirmed_by=people.get(link.confirmed_by_id) if link.confirmed_by_id is not None else None,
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
    """A page of the meeting's links in reading order, and how many there are.

    *passage_number*: only the links whose excerpt takes in that passage (a
    part's end, or inside a range). Only links to targets *reader* may see
    are selected, paged and counted (:func:`visible_targets_clause`).
    """
    conversation_id = meeting.conversation_id
    links = select(
        PassageLink.id.label("link_id"),
        PassageLink.conversation_id,
        PassageLink.excerpt_id,
    ).where(
        PassageLink.conversation_id == conversation_id,
        await visible_targets_clause(session, reader, conversation_id),
    )
    if passage_number is not None:
        covering = await conversations.excerpts_covering(session, conversation_id, _KIND, passage_number)
        links = links.where(PassageLink.excerpt_id.in_(sorted(covering)))
    ordered = conversations.excerpt_order(links.subquery("links")).subquery("ordered")
    total = int(await session.scalar(select(func.count()).select_from(ordered)) or 0)
    if total == 0:
        return [], 0
    page = list(
        (
            await session.execute(
                select(ordered.c.link_id)
                .order_by(ordered.c.excerpt_position, ordered.c.link_id)
                .offset(offset)
                .limit(limit)
            )
        ).scalars()
    )
    by_id = {link.id: link for link in await _links(session, page)}
    return await links_out(session, reader, [by_id[i] for i in page if i in by_id]), total


async def _links(session: AsyncSession, ids: Sequence[int]) -> list[PassageLink]:
    if not ids:
        return []
    return list((await session.execute(select(PassageLink).where(PassageLink.id.in_(ids)))).scalars())


async def links_out(session: AsyncSession, reader: User, links: Sequence[PassageLink]) -> list[PassageLinkOut]:
    """*links* as *reader* sees them, with their excerpts' parts; targets they may not see are left out."""
    if not links:
        return []
    items = {link.id: target_of(link) for link in links}
    nodes = await describe_items(session, await visible_items(session, reader, list(items.values())))
    shown = [link for link in links if items[link.id] in nodes]
    excerpts = await conversations.excerpts_by_ids(session, {link.excerpt_id for link in shown})
    shown = [link for link in shown if link.excerpt_id in excerpts]
    proven = await provenance_out(session, reader, shown)
    copies = await quote_copies.states_of_links(session, [link.id for link in shown])
    return [
        PassageLinkOut(
            id=link.id,
            excerpt_id=link.excerpt_id,
            parts=parts_out(excerpts[link.excerpt_id]),
            link_type=cast("Any", link.link_type),
            target_type=cast("Any", items[link.id][0]),
            target_ref=nodes[items[link.id]].ref,
            target_title=nodes[items[link.id]].title,
            url=nodes[items[link.id]].url or "",
            provenance=proven[link.id],
            quote_copy=cast("Any", copies.get(link.id)),
        )
        for link in shown
    ]


def _visible_links(item: tuple[str, int], visible: ColumnElement[bool]) -> Select[*tuple[Any, ...]]:
    """The links of *item* in meetings the reader may open (*visible*), with what the quote shows of the meeting."""
    target = PassageLink.target_issue_id if item[0] == ISSUE else PassageLink.target_wiki_page_id
    return (
        select(
            PassageLink.id.label("link_id"),
            PassageLink.conversation_id,
            PassageLink.excerpt_id,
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
    session: AsyncSession,
    item: tuple[str, int],
    reader: User,
    *,
    offset: int = 0,
    limit: int = 50,
    max_chars: int = QUOTE_MAX_CHARS,
    window: TimeWindow | None = None,
) -> tuple[list[MeetingQuoteOut], int]:
    """The quotes of *item* (``("issue", id)`` or ``("wiki_page", id)``) *reader* may see, newest meeting first.

    *max_chars* is the budget of each quote's words (the API's 600; the
    Conversations block reads more and folds the rest behind "Show more").
    *window* keeps the meetings that started inside it (the context pack's).
    """
    rows, total = await quote_rows(session, item, reader, offset=offset, limit=limit, window=window)
    return await quotes_of_rows(session, reader, rows, max_chars), total


async def quote_rows(
    session: AsyncSession,
    item: tuple[str, int],
    reader: User,
    *,
    offset: int = 0,
    limit: int,
    window: TimeWindow | None = None,
) -> tuple[Sequence[Any], int]:
    """A page of the meeting quotes :func:`quotes_for` shows, without their words, and how many there are."""
    visible = await visible_meetings_clause(session, reader)
    if window is not None:
        visible = and_(visible, window.clause(Meeting.starts_at))
    links = _visible_links(item, visible).subquery("links")
    quotes = conversations.excerpt_order(links).subquery("quotes")
    total = int(await session.scalar(select(func.count()).select_from(quotes)) or 0)
    if total == 0:
        return [], 0
    q = quotes.c
    page = select(quotes).order_by(q.meeting_starts_at.desc(), q.meeting_id, q.excerpt_position, q.link_id)
    return (await session.execute(page.offset(offset).limit(limit))).all(), total


async def quotes_of_rows(
    session: AsyncSession, reader: User, rows: Sequence[Any], max_chars: int
) -> list[MeetingQuoteOut]:
    """The quotes of *rows* (:func:`quote_rows`) with their words, speakers and provenance, in their order."""
    if not rows:
        return []
    by_id = {link.id: link for link in await _links(session, [row.link_id for row in rows])}
    words = await conversations.excerpt_quotes(session, {row.excerpt_id for row in rows}, _KIND, max_chars)
    rows = _with_words(rows, by_id, words)
    names = await conversations.names_of_speakers(session, reader, speaker_ids(words[row.excerpt_id] for row in rows))
    proven = await provenance_out(session, reader, list(by_id.values()))
    return [_quote(row, by_id[row.link_id], words[row.excerpt_id], names, proven) for row in rows]


def _with_words(
    rows: Sequence[Any], links: dict[int, PassageLink], words: dict[int, conversations.ExcerptQuote]
) -> list[Any]:
    """The rows whose link is still there and whose excerpt still has words."""
    return [row for row in rows if row.link_id in links and (q := words.get(row.excerpt_id)) is not None and q.parts]


def speaker_ids(quotes: Iterable[conversations.ExcerptQuote]) -> set[int]:
    """Everyone who said something in *quotes*."""
    return {p.speaker_id for quote in quotes for part in quote.parts for p in part.passages if p.speaker_id is not None}


def parts_of(quote: conversations.ExcerptQuote, names: dict[int, str]) -> list[QuotePartOut]:
    """The parts of *quote*, each passage with its speaker as *names* has them."""
    return [
        QuotePartOut(
            first=part.number,
            last=part.end_number,
            passages=[
                QuotePassageOut(
                    number=p.number,
                    speaker=names.get(p.speaker_id) if p.speaker_id is not None else None,
                    start_ms=p.start_ms,
                    text=p.text,
                    said_at=p.said_at,
                    imported=p.imported,
                )
                for p in part.passages
            ],
        )
        for part in quote.parts
    ]


def quote_text(quote: conversations.ExcerptQuote) -> str:
    """All the words of a quote in one string: passages joined with a space, parts with `` … ``."""
    return " … ".join(" ".join(p.text for p in part.passages if p.text) for part in quote.parts)


def _quote(
    row: Any,
    link: PassageLink,
    quote: conversations.ExcerptQuote,
    names: dict[int, str],
    proven: dict[int, LinkProvenanceOut],
) -> MeetingQuoteOut:
    parts = parts_of(quote, names)
    first = parts[0].passages[0]
    return MeetingQuoteOut(
        link_id=link.id,
        link_type=cast("Any", link.link_type),
        excerpt_id=link.excerpt_id,
        meeting_ref=meeting_ref(row.project_key, row.meeting_number),
        meeting_title=row.meeting_title,
        meeting_starts_at=row.meeting_starts_at,
        passage_number=first.number,
        anchor=meeting_ref(row.project_key, row.meeting_number, first.number),
        speaker=first.speaker,
        start_ms=first.start_ms,
        parts=parts,
        text=quote_text(quote),
        truncated=quote.truncated,
        verified=row.transcript_status == TRANSCRIPT_VERIFIED,
        provenance=proven[link.id],
        span_dropped_at=quote.span_dropped_at,
    )


async def link_out(session: AsyncSession, link: PassageLink, reader: User) -> PassageLinkOut | None:
    """One link as *reader* sees it; None when they may not see its target."""
    out = await links_out(session, reader, [link])
    return out[0] if out else None
