"""The meetings and chats side of a search: what core knows of it, around ``specivo.conversations.search``.

The passages live in their own schema and are searched by the conversations
package, which checks who may open what. This module turns the caller's
filters into the package's (:func:`parse_filters`), gives it the query's words
with the search languages of the reader's projects and the query's vector,
all as values, and makes result rows of its hits (:class:`PassageSearch`).

A meeting's title is core's, read under the meeting's own visibility rule; a
hit whose meeting that rule hides is left out.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.constants import (
    SEARCH_FTS_HEADLINE_OPTIONS,
    SEARCH_HYBRID_PREFETCH_LIMIT,
    SEARCH_SNIPPET_MAX_CHARS,
    SEMANTIC_EXACT_MAX_CHUNKS,
    SEMANTIC_MAX_INDEX_CANDIDATES,
)
from specivo.core.exceptions import ValidationError
from specivo.core.sql_ids import id_in
from specivo.core.time_window import parse_time_bound
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.schemas.search import SearchResult, SearchResultType
from specivo.search import vectors
from specivo.services import search_keyword, search_trace
from specivo.services.api_key_scope import current_project_scope
from specivo.services.entity_link_types import MEETING, RefError, meeting_ref, parse_item_ref
from specivo.services.meeting_visibility import visible_meetings_clause
from specivo.services.project_keys import resolve_project_keys
from specivo.services.search_module_gate import CONVERSATIONS_GATE, MEETINGS_GATE
from specivo.services.search_service import _clean_snippet, _ParsedQuery, _query_vector_literal
from specivo.services.similarity_threshold import min_similarity_for

#: The search scopes that find passages (``all`` does too), and the kinds of conversation each reads.
KINDS_OF_SCOPE: dict[str, frozenset[str]] = {
    "conversations": frozenset({conversations.KIND_MEETING, conversations.KIND_CHAT, conversations.KIND_EMAIL}),
    "meetings": frozenset({conversations.KIND_MEETING}),
    "chats": frozenset({conversations.KIND_CHAT}),
}
#: The count shown for each kind.
COUNT_KEYS = {conversations.KIND_MEETING: "meetings", conversations.KIND_CHAT: "chats"}
_MODULES = {conversations.KIND_MEETING: MEETINGS_GATE, conversations.KIND_CHAT: CONVERSATIONS_GATE}

Kind = Literal["meeting", "chat"]
_NAME_MAX = 200

_LIMITS = conversations.SearchLimits(
    candidates=search_keyword.RANK_CANDIDATES,
    exact=SEMANTIC_EXACT_MAX_CHUNKS,
    rounds=(SEMANTIC_MAX_INDEX_CANDIDATES // 5, SEMANTIC_MAX_INDEX_CANDIDATES),
)


@dataclass(frozen=True, slots=True)
class PassageFilters:
    """What narrows a search to some passages; any of them leaves only passages in the results."""

    kind: str | None = None
    speaker: str | None = None
    client: str | None = None
    #: Scheme and project key as given, and the number.
    conversation: tuple[str, str, int] | None = None
    thread: int | None = None
    since: datetime | None = None
    until: datetime | None = None

    def names(self) -> list[str]:
        """The filters in use, by name."""
        values = {
            "kind": self.kind,
            "speaker": self.speaker,
            "client": self.client,
            "conversation": self.conversation,
            "thread": self.thread,
            "date_from": self.since,
            "date_to": self.until,
        }
        return [name for name, value in values.items() if value is not None]


def parse_filters(
    *,
    kind: str | None = None,
    speaker: str | None = None,
    client: str | None = None,
    conversation: str | None = None,
    thread: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    time_zone: str | None = None,
) -> PassageFilters:
    """The filters as given; ``ValidationError`` for a ref or a date that is none. Dates are read in *time_zone*."""
    since = parse_time_bound(date_from, field="date_from", tz=time_zone)
    until = parse_time_bound(date_to, field="date_to", end_of_day=True, tz=time_zone)
    if since is not None and until is not None and since >= until:
        raise ValidationError("date_from must be before date_to", field="date_from")
    return PassageFilters(
        kind=kind or None,
        speaker=_name(speaker),
        client=_name(client),
        conversation=_conversation(conversation) if conversation and conversation.strip() else None,
        thread=thread,
        since=since,
        until=until,
    )


def _name(value: str | None) -> str | None:
    # PostgreSQL takes no NUL in a text.
    return (value or "").replace("\x00", "").strip()[:_NAME_MAX] or None


def _conversation(ref: str) -> tuple[str, str, int]:
    try:
        if ref.strip().lower().startswith(f"{MEETING}:"):
            meeting = parse_item_ref(ref)
            return conversations.KIND_MEETING, str(meeting.project_key), int(meeting.key)
        found = conversations.parse_ref(ref)
        return found.kind, found.project_key, found.number
    except RefError, ValueError:
        raise ValidationError(
            "conversation is a ref such as chat:ACME/7 or meeting:ACME/12", field="conversation"
        ) from None


@dataclass(frozen=True, slots=True)
class RankedPassages:
    """One ranked list, by the key of each hit, with the count per count key."""

    hits: list[conversations.SearchHit]
    counts: dict[str, int]
    is_lower_bound: bool = False


class PassageSearch:
    """One reader's search over passages. Made by :meth:`of`; its lists are ranked keys, its rows come last."""

    def __init__(self, user: User, words: conversations.SearchWords, scope: conversations.SearchScope) -> None:
        self._user = user
        self._words = words
        self._scope = scope
        self.default_window = scope.default_window

    @classmethod
    async def of(
        cls,
        session: AsyncSession,
        user: User,
        query: str,
        scope: str,
        filters: PassageFilters,
        project_ids: Sequence[int] | None,
    ) -> PassageSearch | None:
        """The search, or None when *user* has no conversations to search (or a filter names none).

        An anonymous visitor has none: transcripts and chats are for signed-in people.
        """
        if user.is_anonymous:
            return None
        kinds = KINDS_OF_SCOPE.get(scope, KINDS_OF_SCOPE["conversations"])
        if filters.kind is not None:
            kinds &= {filters.kind}
        wanted = await cls._filters(session, kinds, filters, project_ids)
        if wanted is None:
            return None
        async with search_keyword.bounded(session):
            resolved = await conversations.resolve_search(session, user, wanted)
        if resolved is None:
            return None
        parsed = _ParsedQuery.parse(query)
        branches = await search_keyword.language_branches(session, parsed, list(resolved.project_ids))
        languages = tuple(
            conversations.SearchLanguage(b.cfg_oid, tuple(b.project_ids) if b.project_ids is not None else None)
            for b in branches
        )
        identifiers = parsed.bind_params()["identifier_query"]
        return cls(user, conversations.SearchWords(parsed.text, identifiers, languages), resolved)

    @staticmethod
    async def _filters(
        session: AsyncSession, kinds: frozenset[str], filters: PassageFilters, project_ids: Sequence[int] | None
    ) -> conversations.SearchFilters | None:
        kinds = await _with_module(session, kinds)
        limit = current_project_scope()
        projects = None if project_ids is None else frozenset(project_ids)
        if limit is not None:
            projects = limit.project_ids if projects is None else projects & limit.project_ids
        conversation = None
        if filters.conversation is not None:
            kind, key, number = filters.conversation
            project = (await resolve_project_keys(session, [key])).get(key.upper())
            # No project has the id 0: an unknown key goes the way of one the reader may not see.
            conversation = (kind, project.id if project is not None else 0, number)
        if not kinds:
            return None
        return conversations.SearchFilters(
            kinds=kinds,
            project_ids=projects,
            speaker=filters.speaker,
            client=filters.client,
            conversation=conversation,
            thread_id=filters.thread,
            since=filters.since,
            until=filters.until,
        )

    async def by_words(self, session: AsyncSession, limit: int) -> RankedPassages:
        """The best *limit* passages that have the words; the counts stop at the candidate cap."""
        async with search_keyword.bounded(session):
            found = await conversations.search_by_words(session, self._scope, self._words, _LIMITS, limit)
        return _ranked(found)

    async def by_meaning(
        self, session: AsyncSession, query: str, limit: int, *, counted: bool = True
    ) -> RankedPassages:
        """The best *limit* passages near the query in meaning; none, and no embedder asked, without a model.

        Not *counted*: the caller has no use for the counts, so none are made for their own sake.
        """
        model, vector = await _query_vector(session, query)
        if model is None or vector is None:
            return RankedPassages([], {})
        meaning = conversations.SearchMeaning(model.id, model.dimensions, vector, min_similarity_for(model.model_name))
        async with search_keyword.bounded(session):
            limits = _LIMITS
            if not await vectors.prepare_index_scan(session):
                limits = conversations.SearchLimits(_LIMITS.candidates, _LIMITS.exact, rounds=())
            found = await conversations.search_by_meaning(session, self._scope, meaning, limits, limit, counted=counted)
        return _ranked(found)

    async def rows(
        self, session: AsyncSession, keys: Sequence[conversations.ChunkKey]
    ) -> dict[conversations.ChunkKey, SearchResult]:
        """The result rows of *keys*, without score; what the reader may no longer open is left out."""
        async with search_keyword.bounded(session):
            found = await conversations.search_hit_details(
                session,
                self._user,
                keys,
                self._words,
                headline=SEARCH_FTS_HEADLINE_OPTIONS,
                snippet_chars=SEARCH_SNIPPET_MAX_CHARS,
            )
        project_keys = await _project_keys(session, {hit.project_id for hit in found.values()})
        meetings = await _meeting_titles(
            session, self._user, {hit.conversation_id for hit in found.values() if hit.kind == "meeting"}
        )
        rows: dict[conversations.ChunkKey, SearchResult] = {}
        for key, hit in found.items():
            title = meetings.get(hit.conversation_id) if hit.kind == "meeting" else (hit.title or "")
            if title is not None and hit.project_id in project_keys:
                rows[key] = _row(hit, title, project_keys[hit.project_id])
        return rows


async def _with_module(session: AsyncSession, kinds: frozenset[str]) -> frozenset[str]:
    """*kinds* without those whose module is on in no project: nothing of them is read then."""
    open_kinds = set()
    for kind in kinds:
        gate = _MODULES.get(kind, CONVERSATIONS_GATE)
        if (await gate.params(session))[gate.param]:
            open_kinds.add(kind)
    return frozenset(open_kinds)


def _ranked(found: conversations.SearchRanked) -> RankedPassages:
    counts: dict[str, int] = {}
    for kind, count in found.counts.items():
        key = COUNT_KEYS.get(kind, "chats")
        counts[key] = counts.get(key, 0) + count
    return RankedPassages(found.hits, counts, found.is_lower_bound)


async def _query_vector(session: AsyncSession, query: str) -> tuple[EmbeddingModel | None, str | None]:
    """The model and the query's vector: those the core side of this search just used, else computed."""
    from specivo.services.embedding_service import EmbeddingService

    if (used := search_trace.query_vector(query)) is not None:
        return used
    service = EmbeddingService()
    model = search_trace.model_override() or await service.get_default_model(session)
    if model is None:
        return None, None
    vector = await _query_vector_literal(service, query, model, session)
    if vector is not None:
        search_trace.note_model(model, min_similarity_for(model.model_name))
    return model, vector


async def _project_keys(session: AsyncSession, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    rows = await session.execute(select(Project.id, Project.key).where(id_in(Project.id, ids)))
    return {project_id: key for project_id, key in rows}


async def _meeting_titles(session: AsyncSession, user: User, conversation_ids: set[int]) -> dict[int, str]:
    if not conversation_ids:
        return {}
    rows = await session.execute(
        select(Meeting.conversation_id, Meeting.title).where(
            id_in(Meeting.conversation_id, conversation_ids), await visible_meetings_clause(session, user)
        )
    )
    return {conversation_id: title for conversation_id, title in rows}


def _row(hit: conversations.SearchHitDetails, title: str, project_key: str) -> SearchResult:
    if hit.kind == conversations.KIND_MEETING:
        ref = meeting_ref(project_key, hit.number, hit.passage_number)
    else:
        ref = f"{conversations.format_ref(hit.kind, project_key, hit.number)}#p{hit.passage_number}"
    return SearchResult(
        result_type=SearchResultType.PASSAGE,
        id=hit.passage_number,
        title=title,
        subtitle=None,
        snippet=_clean_snippet(hit.snippet),
        score=0.0,
        project_key=project_key,
        ref=ref,
        kind=hit.kind,
        speaker=hit.speaker,
        occurred_at=hit.occurred_at,
        start_ms=hit.start_ms,
        thread=hit.thread_id,
        imported=hit.imported,
    )


#: What hybrid search reads of each list, as core does.
PREFETCH = SEARCH_HYBRID_PREFETCH_LIMIT

__all__ = [
    "KINDS_OF_SCOPE",
    "PREFETCH",
    "PassageFilters",
    "PassageSearch",
    "RankedPassages",
    "parse_filters",
]
