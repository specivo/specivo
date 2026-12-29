"""The audit rows and live events of chats: core's :class:`~specivo.conversations.ports.Journal`.

An audit row names the conversation by id, kind and number, and says what
happened in ids, counts and codes, never a title, a message or a person's
name. A change through an API key carries the key, the agent session and
``on_behalf_of`` or ``autonomous``. What a source sends can come many times a
minute, so those rows are throttled (:mod:`specivo.services.audit_throttle`).

A live event (``conversation.updated``) goes to the user topics of the
readers only, since who may open a chat is narrower than the project; it
carries ids and field names. A session that suppresses domain events (the
import pipeline) sends none.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import LiveEvent, user_topic
from specivo.realtime.publisher import publish
from specivo.services import acting_principal, audit_throttle
from specivo.services.domain_events import is_suppressed
from specivo.services.meeting_service import principal_details
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

RESOURCE_TYPE = "conversation"
SOURCE_RESOURCE_TYPE = "conversation_source"
#: A bot can repeat its calls at will: throttled in this process while Valkey is down.
_INGEST_POLICY = audit_throttle.Policy(local_fallback=True)

_audit = SecurityAuditService()


def _origin(actor: User) -> dict[str, Any]:
    """The key and agent session of a change made through an API key, and on whose behalf; empty for a person."""
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        return {}
    return {
        "api_key_id": principal.api_key_id,
        "agent_session_id": principal.agent_session_id,
        **principal_details(actor),
    }


class CoreJournal:
    """See the module docstring."""

    async def audit(
        self,
        session: AsyncSession,
        conversation: conversations.ConversationRef,
        actor: User,
        event: str,
        details: dict[str, Any],
    ) -> None:
        await _audit.log_event(
            session,
            AuditEvent(event),
            user_id=actor.id,
            resource_type=RESOURCE_TYPE,
            resource_id=conversation.id,
            project_id=conversation.project_id,
            details={"kind": conversation.kind, "number": conversation.number, **details, **_origin(actor)},
        )

    async def audit_source(
        self, session: AsyncSession, source_id: int, actor: User, event: str, details: dict[str, Any]
    ) -> None:
        await _audit.log_event(
            session,
            AuditEvent(event),
            user_id=actor.id,
            resource_type=SOURCE_RESOURCE_TYPE,
            resource_id=source_id,
            details={**details, **_origin(actor)},
        )

    async def audit_connect_code(
        self, session: AsyncSession, code_id: int, project_id: int, actor: User, details: dict[str, Any]
    ) -> None:
        await _audit.log_event(
            session,
            AuditEvent.CONVERSATION_CONNECT_CODE_CREATED,
            user_id=actor.id,
            project_id=project_id,
            details={"connect_code_id": code_id, **details, **_origin(actor)},
        )

    async def audit_notice_text(
        self, session: AsyncSession, text_id: int | None, actor: User, details: dict[str, Any]
    ) -> None:
        await _audit.log_event(
            session,
            AuditEvent.CONVERSATION_NOTICE_CHANGED,
            user_id=actor.id,
            resource_type="conversation_notice",
            resource_id=text_id,
            details={**details, **_origin(actor)},
        )

    async def audit_ingest(
        self,
        session: AsyncSession,
        source_id: int,
        conversation: conversations.ConversationRef | None,
        actor: User,
        event: str,
        details: dict[str, Any],
    ) -> None:
        about: dict[str, Any] = {"resource_type": SOURCE_RESOURCE_TYPE, "resource_id": source_id}
        named: dict[str, Any] = {"source_id": source_id}
        if conversation is not None:
            about = {
                "resource_type": RESOURCE_TYPE,
                "resource_id": conversation.id,
                "project_id": conversation.project_id,
            }
            named |= {"kind": conversation.kind, "number": conversation.number}
        chat = conversation.id if conversation is not None else "-"
        await audit_throttle.write(
            session,
            f"{event}:{source_id}:{chat}:{actor.id}:{_what(details)}",
            AuditEvent(event),
            policy=_INGEST_POLICY,
            user_id=actor.id,
            details={**named, **details, **_origin(actor)},
            **about,
        )

    async def audit_history_import(
        self, session: AsyncSession, conversation: conversations.ConversationRef, record: conversations.HistoryImport
    ) -> None:
        # Written also by the job, and when an erasure ends the import: who asked for it is on the record.
        details: dict[str, Any] = {
            "kind": conversation.kind,
            "number": conversation.number,
            "import_id": record.id,
            "state": record.state,
            "error": record.error,
            "counts": record.counts,
            "first_at": record.first_at.isoformat() if record.first_at else None,
            "last_at": record.last_at.isoformat() if record.last_at else None,
        }
        if record.through_key:
            details |= {"api_key_id": record.api_key_id, "agent_session_id": record.agent_session_id}
            if record.autonomous:
                details["autonomous"] = True
            elif record.on_behalf_of_id != record.user_id:
                details["on_behalf_of"] = record.on_behalf_of_id
        await _audit.log_event(
            session,
            AuditEvent.CONVERSATION_HISTORY_IMPORTED,
            user_id=record.user_id,
            resource_type=RESOURCE_TYPE,
            resource_id=conversation.id,
            project_id=conversation.project_id,
            details=details,
        )

    async def requests_over(
        self, session: AsyncSession, conversation_id: int, reminders: Sequence[int], assignments: Sequence[int]
    ) -> None:
        from specivo.services.chat_request_notifications import settle

        await settle(session, conversation_id, reminders, assignments)

    async def request_assigned(
        self,
        session: AsyncSession,
        conversation: conversations.ConversationRef,
        request_id: int,
        assignee_id: int,
        actor_id: int,
    ) -> None:
        from specivo.services.chat_request_notifications import write_assigned

        await write_assigned(session, conversation, request_id, assignee_id, actor_id)

    async def changed(
        self,
        session: AsyncSession,
        conversation: conversations.ConversationRef,
        actor: User,
        readers: Iterable[int],
        fields: Sequence[str],
    ) -> None:
        topics = tuple(user_topic(uid) for uid in sorted(set(readers)))
        if not topics or is_suppressed(session):
            return
        payload = {
            "conversation_id": conversation.id,
            "project_id": conversation.project_id,
            "kind": conversation.kind,
            "number": conversation.number,
            "actor_id": actor.id,
            "changed": list(fields),
        }
        publish(session, LiveEvent(MessageType.CONVERSATION_UPDATED, topics=topics, payload=payload))


def _what(details: dict[str, Any]) -> str:
    """What tells two events of a source apart for the throttle: the code, or the messages named."""
    if "numbers" in details:
        return hashlib.sha256(repr(details["numbers"]).encode()).hexdigest()[:16]
    return str(details.get("code", "-"))
