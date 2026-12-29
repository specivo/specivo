"""The requests a reader sees: those of the chats they may open, in SQL, so no total tells of another one."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.conversation import KIND_CHAT, Conversation
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.request import ANSWERED, DISMISSED, LINKED, OPEN, Request
from specivo.conversations.models.request_suggestion import SUGGESTION_ORIGINS, RequestSuggestion
from specivo.conversations.schemas.request import RequestConversationOut, RequestIssueRef, RequestOut, SuggestionOut
from specivo.conversations.services import file_messages, request_suggestions, request_tracking
from specivo.conversations.services.chat_excerpts import ChatMessage, messages_by_number
from specivo.conversations.services.request_bursts import waits
from specivo.conversations.services.speaker_names import names_of_speakers
from specivo.core.sql_ids import id_in

if TYPE_CHECKING:
    from specivo.models.user import User

type _Requests = Select[Request, Conversation]

#: The kind of a target, as core names it.
_ISSUE = "issue"


#: The lists of the inbox: those that wait for an answer; past their time; answered, in a project that wants an
#: issue for each; and those that need nothing any more.
RequestTab = Literal["open", "overdue", "unlinked", "resolved"]


@dataclass(frozen=True, slots=True)
class RequestFilters:
    """``overdue``: past its time, without an answer or, where the project wants one, without an issue."""

    status: str | None = None
    tab: RequestTab | None = None
    overdue: bool = False
    client_id: int | None = None
    assignee_id: int | None = None
    conversation_number: int | None = None


async def list_for_project(
    session: AsyncSession, project_id: int, reader: User, filters: RequestFilters, offset: int, limit: int
) -> tuple[list[RequestOut], int]:
    """The project's requests, the one due first at the top, and how many."""
    stmt = await _of_project(session, project_id, reader, filters)
    return await _page(session, reader, stmt, filters, offset, limit) if stmt is not None else ([], 0)


async def list_for_assignee(
    session: AsyncSession, reader: User, filters: RequestFilters, offset: int, limit: int
) -> tuple[list[RequestOut], int]:
    """Those assigned to *reader* in every project, likewise."""
    stmt = await _visible(session, reader, [Request.assignee_id == reader.id])
    return await _page(session, reader, stmt, filters, offset, limit)


@dataclass(frozen=True, slots=True)
class TabCounts:
    """How many requests each list of the inbox has; ``strict``: whether answered ones may need an issue there."""

    open: int = 0
    overdue: int = 0
    unlinked: int = 0
    resolved: int = 0
    strict: bool = False


async def counts_for_project(
    session: AsyncSession, project_id: int, reader: User, filters: RequestFilters
) -> TabCounts:
    """The lists of :func:`list_for_project` with the same filters, but for ``tab`` and ``status``, counted."""
    strict = await _strict(session, [project_id])
    stmt = await _of_project(session, project_id, reader, filters)
    return await _counts(session, stmt, strict) if stmt is not None else TabCounts(strict=bool(strict))


async def counts_for_assignee(session: AsyncSession, reader: User) -> TabCounts:
    """Likewise of :func:`list_for_assignee`."""
    stmt = await _visible(session, reader, [Request.assignee_id == reader.id])
    return await _counts(session, stmt, await _strict_of(session, stmt))


async def _counts(session: AsyncSession, stmt: _Requests, strict: Collection[int]) -> TabCounts:
    tabs: tuple[RequestTab, ...] = ("open", "overdue", "unlinked", "resolved")
    counted = [func.count(Request.id).filter(_in_tab(tab, strict)) for tab in tabs]
    row = (await session.execute(stmt.with_only_columns(*counted))).one()
    return TabCounts(open=row[0], overdue=row[1], unlinked=row[2], resolved=row[3], strict=bool(strict))


async def waiting_in(
    session: AsyncSession, chat: Conversation, reader: User, most: int, numbers: Collection[int] | None = None
) -> list[RequestOut]:
    """The requests of *chat*, which *reader* may open, that still need something, the latest *most*, by time.

    With *numbers* only those whose first message is one of them.
    """
    waiting = _waiting(await _strict(session, [chat.project_id]))
    begins = [] if numbers is None else [Request.first_number.in_(numbers)]
    rows = await session.scalars(
        select(Request)
        .where(Request.conversation_id == chat.id, waiting, *begins)
        .order_by(Request.opened_at.desc(), Request.first_number.desc())
        .limit(most)
    )
    return await items_out(session, reader, [(request, chat) for request in reversed(rows.all())])


@dataclass(frozen=True, slots=True)
class FirstWords:
    """What a request begins with. ``imported``: known only from an export file somebody imported."""

    text: str
    imported: bool


async def first_words(session: AsyncSession, request_ids: Collection[int]) -> dict[int, FirstWords]:
    """The text of the first message of each request; the caller checked that the reader may open their chats."""
    if not request_ids:
        return {}
    rows = await session.execute(
        select(Request.id, Passage.text, file_messages.only_in_file())
        .join(
            Passage,
            and_(
                Passage.kind == KIND_CHAT,
                Passage.conversation_id == Request.conversation_id,
                Passage.number == Request.first_number,
            ),
        )
        .where(id_in(Request.id, request_ids))
    )
    return {request_id: FirstWords(text, imported) for request_id, text, imported in rows.tuples()}


async def open_counts(session: AsyncSession, conversation_ids: Collection[int]) -> dict[int, int]:
    """How many open requests each chat has that has some; the caller checked that the reader may open them."""
    if not conversation_ids:
        return {}
    rows = await session.execute(
        select(Request.conversation_id, func.count())
        .where(id_in(Request.conversation_id, conversation_ids), Request.status == OPEN)
        .group_by(Request.conversation_id)
    )
    return dict(rows.tuples().all())


async def _visible(session: AsyncSession, reader: User, where: Sequence[ColumnElement[bool]]) -> _Requests:
    """Requests and their chats, those *reader* may open."""
    visible = await access.visible_conversations_clause(session, reader, kinds=(KIND_CHAT,))
    return (
        select(Request, Conversation)
        .join(Conversation, Conversation.id == Request.conversation_id)
        .where(visible, *where)
    )


async def _of_project(
    session: AsyncSession, project_id: int, reader: User, filters: RequestFilters
) -> _Requests | None:
    """Those of the project by client, chat and assignee; None for a client or a person the reader is not shown."""
    where = [Request.project_id == project_id]
    if filters.client_id is not None:
        if filters.client_id not in await ports.clients().refs(session, project_id, {filters.client_id}):
            return None
        where.append(Conversation.client_id == filters.client_id)
    if filters.conversation_number is not None:
        where.append(Conversation.number == filters.conversation_number)
    if filters.assignee_id is not None:
        if not await ports.people().nameable_ids(session, reader, {filters.assignee_id}):
            return None  # shown as "Someone": the filter must not tell who it is
        where.append(Request.assignee_id == filters.assignee_id)
    return await _visible(session, reader, where)


async def _page(
    session: AsyncSession, reader: User, stmt: _Requests, filters: RequestFilters, offset: int, limit: int
) -> tuple[list[RequestOut], int]:
    if filters.status is not None:
        stmt = stmt.where(Request.status == filters.status)
    if filters.overdue or filters.tab is not None:
        strict = await _strict_of(session, stmt)
        lists = (filters.tab, "overdue" if filters.overdue else None)
        stmt = stmt.where(*(_in_tab(tab, strict) for tab in lists if tab is not None))
    total = int(await session.scalar(stmt.with_only_columns(func.count(Request.id))) or 0)
    due_first = (Request.due_at, Request.id)
    latest_first = (Request.updated_at.desc(), Request.id.desc())
    order = latest_first if filters.tab == "resolved" else due_first
    rows = (await session.execute(stmt.order_by(*order).offset(offset).limit(limit))).tuples().all()
    return await items_out(session, reader, rows), total


async def _strict_of(session: AsyncSession, stmt: _Requests) -> list[int]:
    return await _strict(session, set(await session.scalars(stmt.with_only_columns(Request.project_id).distinct())))


async def _strict(session: AsyncSession, project_ids: Collection[int]) -> list[int]:
    """Those of the projects that want an issue for every answered request."""
    rules = await ports.facts().request_rules(session, set(project_ids))
    return [project_id for project_id, rule in rules.items() if rule.requires_issue]


def _waiting(strict: Collection[int]) -> ColumnElement[bool]:
    """It still needs an answer or, in one of the projects *strict*, an issue (``request_bursts.waits`` in SQL)."""
    return or_(Request.status == OPEN, and_(Request.status == ANSWERED, id_in(Request.project_id, strict)))


def _in_tab(tab: str, strict: Collection[int]) -> ColumnElement[bool]:
    if tab == "open":
        return Request.status == OPEN
    if tab == "overdue":
        return and_(_waiting(strict), Request.due_at < datetime.now(UTC))
    if tab == "unlinked":
        return and_(Request.status == ANSWERED, id_in(Request.project_id, strict))
    settled = and_(Request.status == ANSWERED, ~id_in(Request.project_id, strict))
    return or_(Request.status.in_((LINKED, DISMISSED)), settled)


async def messages_of(
    session: AsyncSession, chat: Conversation, request_id: int, most: int, counted: int
) -> tuple[list[ChatMessage], int]:
    """The first *most* messages of a request of *chat* that are still there, and how many there are.

    No more than *counted* messages are looked at.
    """
    request = await session.get_one(Request, request_id)
    found = (await request_tracking.messages_by_request(session, chat, [request], most=counted))[request.id]
    return await messages_by_number(session, chat, [m.number for m in found[:most]]), len(found)


async def item_out(session: AsyncSession, reader: User, request: Request, chat: Conversation) -> RequestOut:
    """One request as *reader*, who may open its chat, sees it after a change."""
    await session.refresh(request)
    return (await items_out(session, reader, [(request, chat)]))[0]


async def items_out(
    session: AsyncSession, reader: User, rows: Sequence[tuple[Request, Conversation]]
) -> list[RequestOut]:
    """The requests as *reader*, who may open every chat of *rows*, sees them."""
    by_project: dict[int, list[tuple[Request, Conversation]]] = {}
    for request, chat in rows:
        by_project.setdefault(chat.project_id, []).append((request, chat))
    speakers = await names_of_speakers(
        session, reader, {r.requester_speaker_id for r, _chat in rows if r.requester_speaker_id is not None}
    )
    issues = await ports.targets().described(
        session, reader, sorted({(_ISSUE, r.issue_id) for r, _chat in rows if r.issue_id is not None})
    )
    seen = _Seen(
        speakers=speakers,
        issues={
            target_id: RequestIssueRef(ref=t.ref, title=t.title, url=t.url) for (_k, target_id), t in issues.items()
        },
        rules=await ports.facts().request_rules(session, by_project),
        keys={fact.id: fact.key for fact in (await ports.facts().facts(session, by_project)).values()},
        of_file=await file_messages.marked_in(session, {chat.id for _r, chat in rows}),
        now=datetime.now(UTC),
    )
    out: dict[int, RequestOut] = {}
    for project_id, group in by_project.items():
        people = await _people(session, reader, project_id, [r for r, _chat in group])
        named = {chat.client_id for _r, chat in group if chat.client_id is not None}
        clients = await ports.clients().refs(session, project_id, named) if named else {}
        for request, chat in group:
            out[request.id] = _out(request, chat, seen, people, clients)
    return [out[request.id] for request, _chat in rows]


@dataclass(frozen=True, slots=True)
class _Seen:
    speakers: Mapping[int, str]
    issues: Mapping[int, RequestIssueRef]
    rules: Mapping[int, ports.RequestRules]
    keys: Mapping[int, str]
    of_file: Collection[tuple[int, int]]
    now: datetime


@dataclass(frozen=True, slots=True)
class _People:
    assignees: Mapping[int, Any]
    actors: Mapping[int, Any]
    #: Who accepted the suggestion a request was made from, by request id.
    confirmed: Mapping[int, int]


async def _people(session: AsyncSession, reader: User, project_id: int, requests: Collection[Request]) -> _People:
    suggested = [r.id for r in requests if r.origin in SUGGESTION_ORIGINS]
    confirmed = await request_suggestions.confirmed_by(session, suggested)
    actors = {uid for r in requests for uid in (r.dismissed_by_id, r.created_by_id, r.created_on_behalf_of_id)}
    actors |= set(confirmed.values())
    assignees = {r.assignee_id for r in requests}
    people = ports.people()
    return _People(
        await people.people_out(session, reader, cast("set[int]", assignees - {None})),
        await people.actors_out(session, reader, project_id, cast("set[int]", actors - {None})),
        confirmed,
    )


def _waited_hours(request: Request, rules: ports.RequestRules, now: datetime) -> float | None:
    if not waits(request, rules):
        return None
    return round(rules.between(request.waiting_since, now).total_seconds() / 3600, 2)


def _out(request: Request, chat: Conversation, seen: _Seen, people: _People, clients: Mapping[int, Any]) -> RequestOut:
    waited = _waited_hours(request, seen.rules[chat.project_id], seen.now)
    return RequestOut(
        id=request.id,
        conversation=RequestConversationOut(
            ref=access.format_ref(chat.kind, seen.keys[chat.project_id], chat.number),
            number=chat.number,
            title=chat.title,
            client=clients.get(chat.client_id or 0),
        ),
        thread_id=request.thread_id,
        first_number=request.first_number,
        last_number=request.last_number,
        requester=seen.speakers.get(request.requester_speaker_id or 0),
        imported=(chat.id, request.first_number) in seen.of_file,
        status=cast("Any", request.status),
        opened_at=request.opened_at,
        waiting_since=request.waiting_since,
        due_at=request.due_at,
        waited_hours=waited,
        overdue=waited is not None and request.due_at < seen.now,
        answered_number=request.answered_number,
        answered_at=request.answered_at,
        issue=seen.issues.get(request.issue_id or 0),
        assignee=people.assignees.get(request.assignee_id or 0),
        dismissed_by=people.actors.get(request.dismissed_by_id or 0),
        dismiss_reason=request.dismiss_reason,
        origin=request.origin,
        created_by=people.actors.get(request.created_by_id or 0),
        on_behalf_of=people.actors.get(request.created_on_behalf_of_id or 0),
        confirmed_by=people.actors.get(people.confirmed.get(request.id, 0)),
        lock_version=request.lock_version,
        created_at=request.created_at,
        updated_at=request.updated_at,
    )


async def suggestions_out(
    session: AsyncSession, reader: User, chat: Conversation, suggestions: Sequence[RequestSuggestion]
) -> list[SuggestionOut]:
    """The suggestions as *reader*, who may open the chat, sees them."""
    named = {
        uid
        for s in suggestions
        for uid in (s.proposed_by_id, s.proposed_on_behalf_of_id, s.decided_by_id, s.decided_on_behalf_of_id)
        if uid is not None
    }
    people = await ports.people().actors_out(session, reader, chat.project_id, named)
    return [
        SuggestionOut(
            id=s.id,
            kind=cast("Any", s.kind),
            passage_numbers=s.passage_numbers,
            request_id=s.request_id,
            status=cast("Any", s.status),
            origin=cast("Any", s.origin),
            model=s.origin_detail if s.origin == "llm" else None,
            proposed_by=people.get(s.proposed_by_id or 0),
            on_behalf_of=people.get(s.proposed_on_behalf_of_id or 0),
            autonomous=s.proposed_autonomous,
            decided_by=people.get(s.decided_by_id or 0),
            decided_on_behalf_of=people.get(s.decided_on_behalf_of_id or 0),
            decided_channel=cast("Any", s.decided_channel),
            decided_at=s.decided_at,
            created_at=s.created_at,
        )
        for s in suggestions
    ]
