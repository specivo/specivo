"""Core deletes clear the ids ``conv`` keeps of the rows they delete, in the same transaction.

No foreign key crosses into schema ``conv`` (wiki
``conversations-design-storage-and-scaling``), so the ``CASCADE`` and
``SET NULL`` a key would run are statements here instead
(``conversations.api.forget_statements``). They run for:

- a user, an API key, an agent session, an external participant or an issue
  deleted through the ORM (``session.delete(row)``): ``before_delete`` finds the rows
  the database cascade removes with it (a user's API keys and agent
  sessions, an API key's agent sessions) while they exist, and
  ``after_delete`` clears the ids once the row is gone;
- an ORM ``delete(<model>)`` statement executed through a session (an API
  key's hard delete, the pruning of external participants): a
  ``do_orm_execute`` listener reads the ids the statement's ``WHERE`` matches
  (with its parameters), runs the statement, then clears them.

The clearing runs *after* the delete on purpose. A writer that stores a
user id (a member row, a speaker mapping) first locks the user's row ``FOR
KEY SHARE`` (``People.lock_users``): if it got there first, the delete
waits for it, and the clearing statement, run afterwards, sees its row; if
the delete got there first, the writer finds the user gone and stores
nothing.

A delete these listeners cannot see (raw SQL, a Table-based statement, a core
statement executed on a bare connection) leaves dangling ids. The readers treat them as deleted and
the nightly orphan sweep clears them (``conversations.api.sweep_orphans``).
Imported with the meeting policy, which every process that writes
conversations loads.
"""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import Connection, Delete, event, select
from sqlalchemy.orm import Mapper, ORMExecuteState, Session

from specivo.conversations import api as conversations
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.issue import Issue
from specivo.models.meeting import ExternalParticipant
from specivo.models.user import User

#: The core models conversations name by id, with the kind of reference each is.
TRACKED: dict[type[Any], str] = {
    User: conversations.REF_USER,
    ApiKey: conversations.REF_API_KEY,
    AgentSession: conversations.REF_AGENT_SESSION,
    ExternalParticipant: conversations.REF_EXTERNAL_PARTICIPANT,
    Issue: conversations.REF_ISSUE,
}


def _taken_along(connection: Connection, kind: str, ids: list[int]) -> dict[str, list[int]]:
    """The rows the database deletes with *ids* of *kind* (``ON DELETE CASCADE``): a user's API keys and agent
    sessions, an API key's agent sessions."""
    if kind == conversations.REF_USER:
        keys = select(ApiKey.id).where(ApiKey.user_id.in_(ids))
        sessions = select(AgentSession.id).where(AgentSession.user_id.in_(ids))
    elif kind == conversations.REF_API_KEY:
        keys, sessions = None, select(AgentSession.id).where(AgentSession.api_key_id.in_(ids))
    else:
        return {}
    taken = {conversations.REF_AGENT_SESSION: list(connection.scalars(sessions).all())}
    if keys is not None:
        taken[conversations.REF_API_KEY] = list(connection.scalars(keys).all())
    return taken


def _forget(run: Any, kind: str, ids: list[int], *, owned: dict[str, list[int]]) -> None:
    """Run the ``conv`` statements for the deleted *ids* of *kind* (and the rows the delete takes along)."""
    for other, other_ids in owned.items():
        for statement in conversations.forget_statements(other, other_ids):
            run(statement)
    for statement in conversations.forget_statements(kind, ids):
        run(statement)


#: ``connection.info`` key: per deleted row, what its ``after_delete`` clears (collected in ``before_delete``).
_PENDING = "conversation_references_pending"


def _before_delete(_mapper: Mapper[Any], connection: Connection, target: Any) -> None:
    """Find the rows the database will delete along (gone after the delete), for :func:`_after_delete`."""
    kind = TRACKED[type(target)]
    pending = connection.info.setdefault(_PENDING, {})
    pending[(kind, target.id)] = _taken_along(connection, kind, [target.id])


def _after_delete(_mapper: Mapper[Any], connection: Connection, target: Any) -> None:
    """Clear the ids, after the row is gone: a writer that stored one meanwhile has committed or waits on us."""
    kind = TRACKED[type(target)]
    owned = connection.info.get(_PENDING, {}).pop((kind, target.id), {})
    _forget(connection.execute, kind, [target.id], owned=owned)


for _model in TRACKED:
    event.listen(_model, "before_delete", _before_delete)
    event.listen(_model, "after_delete", _after_delete)


@event.listens_for(Session, "do_orm_execute")
def _around_bulk_delete(state: ORMExecuteState) -> Any:
    """An ORM ``delete(<tracked model>)``: read the ids its ``WHERE`` matches, run it, then forget them."""
    tracked = _tracked_delete(state)
    if tracked is None:
        return None
    kind, model = tracked
    ids = _matched_ids(state, model)
    owned = _taken_along(state.session.connection(), kind, ids) if ids else {}
    result = state.invoke_statement()
    if ids:
        _forget(state.session.execute, kind, ids, owned=owned)
    return result


def _tracked_delete(state: ORMExecuteState) -> tuple[str, Any] | None:
    """``(kind, model)`` when *state* is an ORM delete of a tracked model, else None."""
    if not state.is_delete or not isinstance(state.statement, Delete):
        return None
    mapper = state.bind_mapper
    if mapper is None or mapper.class_ not in TRACKED:
        return None
    return TRACKED[mapper.class_], mapper.class_


def _matched_ids(state: ORMExecuteState, model: Any) -> list[int]:
    """The ids of *model* the delete's ``WHERE`` matches, read with the statement's parameters."""
    statement = cast("Delete", state.statement)  # _tracked_delete checked it
    query = select(model.id)
    if statement.whereclause is not None:
        query = query.where(statement.whereclause)
    params = state.parameters if isinstance(state.parameters, dict) else None
    return [int(i) for i in state.session.scalars(query, params)]
