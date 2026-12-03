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
reader may not see is left out, uncounted.

People in provenance are named as the reader may list them
(``meeting_participants.people_out``: "Someone" otherwise).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import Select, func, literal, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.models.meeting import TRANSCRIPT_VERIFIED, ExternalParticipant, Meeting
from specivo.models.passage import MeetingSpeaker, Passage
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.meeting import ParticipantUserOut
from specivo.schemas.passage_link import LinkProvenanceOut, MeetingQuoteOut, PassageLinkOut
from specivo.services import meeting_participants, provenance
from specivo.services.entity_link_types import ISSUE
from specivo.services.meeting_link_service import describe_items, target_of, visible_items
from specivo.services.meeting_visibility import meeting_ref, visible_meetings_clause
from specivo.services.speaker_service import speaker_names
from specivo.services.transcript_text import BadSplitPointError, safe_split_point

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


async def links_for_reader(
    session: AsyncSession,
    meeting: Meeting,
    reader: User,
    passage_number: int | None = None,
    *,
    offset: int = 0,
    limit: int = 200,
) -> list[PassageLinkOut]:
    """A page of the meeting's links (of one passage, when given), in reading order; see :func:`links_out`.

    *offset* and *limit* page the stored links; a link to a target *reader*
    may not see is then left out, so a page may hold fewer than *limit*.
    """
    start, end = aliased(Passage), aliased(Passage)
    stmt = (
        select(PassageLink, start.number, end.number)
        .join(start, start.id == PassageLink.passage_id)
        .outerjoin(end, end.id == PassageLink.end_passage_id)
        .where(PassageLink.meeting_id == meeting.id)
        .order_by(start.position, PassageLink.id)
    )
    if passage_number is not None:
        stmt = stmt.where(start.number == passage_number)
    rows = (await session.execute(stmt.offset(offset).limit(limit))).all()
    return await links_out(session, reader, [(link, number, end_number) for link, number, end_number in rows])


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
            rng.meeting_id == PassageLink.meeting_id,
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
            end.number,
            range_text,
            Meeting.number,
            Meeting.title,
            Meeting.starts_at,
            Meeting.transcript_status,
            Project.key,
        )
        .join(start, start.id == PassageLink.passage_id)
        .outerjoin(end, end.id == PassageLink.end_passage_id)
        .join(Meeting, Meeting.id == PassageLink.meeting_id)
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
        select(MeetingSpeaker.id, MeetingSpeaker.label, MeetingSpeaker.user_id, ExternalParticipant.name)
        .outerjoin(ExternalParticipant, ExternalParticipant.id == MeetingSpeaker.external_participant_id)
        .where(MeetingSpeaker.id.in_(speaker_ids))
    )
    return await speaker_names(session, reader, [(sid, label, uid, name) for sid, label, uid, name in rows])


async def link_out(session: AsyncSession, link: PassageLink, reader: User) -> PassageLinkOut | None:
    """One link as *reader* sees it; None when they may not see its target."""
    numbers = dict(
        (
            await session.execute(
                select(Passage.id, Passage.number).where(
                    Passage.id.in_([pid for pid in (link.passage_id, link.end_passage_id) if pid is not None])
                )
            )
        ).all()
    )
    end = numbers.get(link.end_passage_id) if link.end_passage_id is not None else None
    out = await links_out(session, reader, [(link, numbers.get(link.passage_id, 0), end)])
    return out[0] if out else None
