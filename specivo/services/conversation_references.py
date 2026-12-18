"""Core deletes clear the ids ``conv`` keeps of the rows they delete, in the same transaction.

No foreign key crosses into schema ``conv`` (wiki
``conversations-design-storage-and-scaling``), so the ``CASCADE`` and
``SET NULL`` a key would run are statements here instead
(``conversations.api.forget_statements``). They run for:

- a user, an API key, an agent session or an external participant deleted
  through the ORM (``session.delete(row)``): a ``before_delete`` listener, so
  the rows the database cascade removes with it (a user's API keys and
  agent sessions, an API key's agent sessions) can still be found;
- an ORM ``delete(<model>)`` statement executed through a session (an API
  key's hard delete, the pruning of external participants): a
  ``do_orm_execute`` listener reads the ids the statement's ``WHERE`` matches
  first, with the statement's parameters.

A delete these listeners cannot see (raw SQL, a core statement executed on a
bare connection) leaves dangling ids. The readers treat them as deleted and
the nightly orphan sweep clears them (``conversations.api.sweep_orphans``).
Imported with the meeting policy, which every process that writes
conversations loads.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Connection, Delete, event, select
from sqlalchemy.orm import Mapper, ORMExecuteState, Session

from specivo.conversations import api as conversations
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.meeting import ExternalParticipant
from specivo.models.user import User

#: The core models conversations name by id, with the kind of reference each is.
TRACKED: dict[type[Any], str] = {
    User: conversations.REF_USER,
    ApiKey: conversations.REF_API_KEY,
    AgentSession: conversations.REF_AGENT_SESSION,
    ExternalParticipant: conversations.REF_EXTERNAL_PARTICIPANT,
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


def _before_delete(_mapper: Mapper[Any], connection: Connection, target: Any) -> None:
    kind = TRACKED[type(target)]
    _forget(connection.execute, kind, [target.id], owned=_taken_along(connection, kind, [target.id]))


for _model in TRACKED:
    event.listen(_model, "before_delete", _before_delete)


@event.listens_for(Session, "do_orm_execute")
def _before_bulk_delete(state: ORMExecuteState) -> None:
    """An ORM ``delete(<tracked model>)``: forget the ids its ``WHERE`` matches, before it runs."""
    if not state.is_delete or not isinstance(state.statement, Delete):
        return
    mapper = state.bind_mapper
    kind = TRACKED.get(mapper.class_) if mapper is not None else None
    if kind is None or mapper is None:
        return
    key = mapper.class_.id
    query = select(key)
    if state.statement.whereclause is not None:
        query = query.where(state.statement.whereclause)
    params = state.parameters if isinstance(state.parameters, dict) else None
    ids = [int(i) for i in state.session.scalars(query, params)]
    if not ids:
        return
    _forget(state.session.execute, kind, ids, owned=_taken_along(state.session.connection(), kind, ids))
