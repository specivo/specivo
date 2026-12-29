"""The ids of core rows that ``conv`` keeps as plain columns (soft references), and what a core delete does to them.

No foreign key crosses the schema, so a core delete cannot ``CASCADE`` or
``SET NULL`` into ``conv``. Three things keep these columns honest instead:

- **The core delete paths** clear them in the same transaction
  (:func:`forget_statements`): core's listeners run them for a user, an API
  key, an agent session, an external participant or an issue deleted through the ORM
  or with an ORM ``delete()`` statement
  (``specivo.services.conversation_references``). They also clear the
  rows the database cascade removes along (a user's API keys and agent
  sessions, an API key's agent sessions).
- **The readers** treat an id that names no row as "deleted": the ``People``
  port answers nothing for it, so a speaker shows its label, a history row
  "via an API key" or nobody; nothing fails on it.
- **The nightly orphan sweep** (``orphan_sweep``) finds what slipped past (a
  raw SQL delete, or a Table-based statement such as ``delete(users_table)``
  that the ORM listeners do not see), reports it, and runs the same statements for the ids that are
  gone, limited to the conversations it reported them in.

:data:`COLUMNS` lists every column by the core row it names; :data:`ROWS`
the rows that go with the core row (a member row grants access, so it is
deleted, not left without a user). :data:`OUTSIDE` and :data:`OUTSIDE_ROWS`
list the same of tables that belong to no conversation (sources, codes, the
accounts of a source, the notice texts): a core delete clears them too, the sweep, which goes
by conversation, does not look at them. The ids of ``ingest_batches`` are in
none: a batch is a record of who sent something, like an audit row, and keeps
them.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import Executable, case, delete, exists, func, select, update
from sqlalchemy.orm import InstrumentedAttribute

from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.conversations.models.erasure import ErasureRequest
from specivo.conversations.models.excerpt import Excerpt
from specivo.conversations.models.history_import import HistoryImport
from specivo.conversations.models.identity import ChatIdentity, IdentityMemory, LinkCode, MemberRemoval
from specivo.conversations.models.notice import NoticeText
from specivo.conversations.models.passage import PassageRedaction, PassageRevision, Speaker
from specivo.conversations.models.request import ANSWERED, LINKED, OPEN, Request
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.conversations.models.source import ConnectCode, Source

#: The core rows conversations name by id.
USER = "user"
API_KEY = "api_key"
AGENT_SESSION = "agent_session"
EXTERNAL_PARTICIPANT = "external_participant"
ISSUE = "issue"
KINDS: tuple[str, ...] = (USER, API_KEY, AGENT_SESSION, EXTERNAL_PARTICIPANT, ISSUE)

#: Per core row kind: the columns set to NULL when that row is deleted.
COLUMNS: dict[str, tuple[InstrumentedAttribute[Any], ...]] = {
    USER: (
        Conversation.author_id,
        ConversationMember.added_by_id,
        Speaker.user_id,
        Speaker.mapped_by_id,
        Speaker.mapped_on_behalf_of_id,
        PassageRevision.user_id,
        PassageRevision.on_behalf_of_id,
        PassageRedaction.purged_by_id,
        Excerpt.created_by_id,
        Excerpt.created_on_behalf_of_id,
        Request.assignee_id,
        Request.dismissed_by_id,
        Request.created_by_id,
        Request.created_on_behalf_of_id,
        HistoryImport.user_id,
        HistoryImport.on_behalf_of_id,
        RequestSuggestion.proposed_by_id,
        RequestSuggestion.proposed_on_behalf_of_id,
        RequestSuggestion.decided_by_id,
        RequestSuggestion.decided_on_behalf_of_id,
    ),
    API_KEY: (
        Speaker.mapped_via_api_key_id,
        PassageRevision.api_key_id,
        Excerpt.created_via_api_key_id,
        Request.created_via_api_key_id,
        HistoryImport.api_key_id,
        RequestSuggestion.proposed_via_api_key_id,
        RequestSuggestion.decided_via_api_key_id,
    ),
    AGENT_SESSION: (
        PassageRevision.agent_session_id,
        Excerpt.created_agent_session_id,
        Request.created_agent_session_id,
        HistoryImport.agent_session_id,
        RequestSuggestion.proposed_agent_session_id,
    ),
    EXTERNAL_PARTICIPANT: (Speaker.external_participant_id,),
    ISSUE: (Request.issue_id,),
}
#: Per core row kind: the nullable columns of tables without a conversation (see the module docstring).
OUTSIDE: dict[str, tuple[InstrumentedAttribute[Any], ...]] = {
    USER: (
        Source.service_account_id,
        Source.created_by_id,
        ConnectCode.created_by_id,
        ChatIdentity.user_id,
        NoticeText.created_by_id,
        ErasureRequest.requested_by_id,
        ErasureRequest.confirmed_by_id,
    )
}
#: Per core row kind: the columns whose rows, of no conversation, are deleted with that row.
OUTSIDE_ROWS: dict[str, tuple[InstrumentedAttribute[Any], ...]] = {
    USER: (LinkCode.user_id,),
    EXTERNAL_PARTICIPANT: (IdentityMemory.external_participant_id,),
}
#: Per core row kind: the columns whose rows are deleted with that row.
ROWS: dict[str, tuple[InstrumentedAttribute[Any], ...]] = {USER: (ConversationMember.user_id, MemberRemoval.user_id)}


def _end_account_periods(user_ids: Sequence[int]) -> list[Executable]:
    """The chat accounts linked to deleted users are nobody's now, as after an unlink (``chat_accounts``).

    Before the accounts lose the users' ids, by which they are found.
    """
    theirs = ChatIdentity.user_id.in_(user_ids)
    spoken = exists(
        select(ChatIdentity.id)
        .join(Conversation, Conversation.source_id == ChatIdentity.source_id)
        .where(
            theirs,
            Conversation.id == Speaker.conversation_id,
            ChatIdentity.external_user_id == Speaker.external_user_id,
        )
        .correlate(Speaker)
    )
    remembered = exists(
        select(ChatIdentity.id)
        .where(
            theirs,
            ChatIdentity.source_id == IdentityMemory.source_id,
            ChatIdentity.external_user_id == IdentityMemory.external_user_id,
        )
        .correlate(IdentityMemory)
    )
    return [
        update(Speaker).where(Speaker.retired_at.is_(None), spoken).values(retired_at=func.now()),
        delete(IdentityMemory).where(remembered),
        update(ChatIdentity).where(theirs).values(period_started_at=func.now()),
    ]


def _unlink_requests(where: Sequence[Any]) -> Executable:
    """Requests whose issue is gone are what they were without it. Core settles them before it deletes an issue
    (``chat_links.forget_issue``); this is for an issue deleted any other way.
    """
    status = case((Request.answered_at.is_(None), OPEN), else_=ANSWERED)
    return (
        update(Request)
        .where(*where, Request.status == LINKED)
        .values(
            status=status,
            # The project's settings are core's to read. So an answered one is told of only when they change, and
            # an open one not at once: a day is time to act.
            remind_at=case(
                (Request.answered_at.is_(None), func.greatest(Request.due_at, func.now() + timedelta(days=1))),
                else_=None,
            ),
            lock_version=Request.lock_version + 1,
        )
    )


def forget_statements(
    kind: str, ids: Collection[int], *, conversation_ids: Collection[int] | None = None
) -> list[Executable]:
    """What deleting the core rows *ids* of *kind* does in ``conv``: their rows go, their columns become NULL.

    With *conversation_ids*, only in those conversations (the orphan sweep
    clears what it has reported, batch by batch, and nothing else).
    """
    wanted = sorted(set(ids))
    if not wanted:
        return []
    scope = sorted(set(conversation_ids)) if conversation_ids is not None else None

    def _where(column: InstrumentedAttribute[Any]) -> list[Any]:
        clauses = [column.in_(wanted)]
        if scope is not None:
            clauses.append(conversation_column(column).in_(scope))
        return clauses

    statements: list[Executable] = [delete(column.class_).where(*_where(column)) for column in ROWS.get(kind, ())]
    outside = OUTSIDE.get(kind, ()) if scope is None else ()
    outside_rows = OUTSIDE_ROWS.get(kind, ()) if scope is None else ()
    # The order ingest locks them in: a source, its conversations, a code.
    sources = tuple(column for column in outside if column.class_ is Source)
    others = tuple(column for column in outside if column.class_ is not Source)

    def _clear(columns: Sequence[InstrumentedAttribute[Any]]) -> list[Executable]:
        return [update(column.class_).where(*_where(column)).values({column.key: None}) for column in columns]

    if kind == ISSUE:
        statements.append(_unlink_requests(_where(Request.issue_id)))
    statements += _clear(sources + COLUMNS[kind])
    if kind == USER and scope is None:
        statements += _end_account_periods(wanted)
    statements += _clear(others)
    statements += [delete(column.class_).where(*_where(column)) for column in outside_rows]
    return statements


def by_table() -> dict[Any, list[tuple[str, InstrumentedAttribute[Any]]]]:
    """Every soft-reference column (rows' and nullable), as ``(kind, column)``, grouped by its table's model."""
    out: dict[Any, list[tuple[str, InstrumentedAttribute[Any]]]] = {}
    for kind in KINDS:
        for column in every_column(kind):
            out.setdefault(column.class_, []).append((kind, column))
    return out


def conversation_column(column: InstrumentedAttribute[Any]) -> InstrumentedAttribute[Any]:
    """The column of *column*'s table that names its conversation."""
    return Conversation.id if column.class_ is Conversation else column.class_.conversation_id


def every_column(kind: str) -> tuple[InstrumentedAttribute[Any], ...]:
    """The rows' and the nullable columns of *kind*."""
    return ROWS.get(kind, ()) + COLUMNS[kind]
