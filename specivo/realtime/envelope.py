"""The versioned envelope every WebSocket message travels in, in both directions.

Wire shape (one JSON object per message)::

    {"v": 1, "id": "01JD8Q...", "type": "issue.updated", "topic": "project:ACME",
     "ts": "2026-12-01T10:15:00.000Z", "payload": {}}

* ``v``: protocol version. Adding a field or a message type keeps ``v`` at 1;
  clients and the server ignore what they do not know. A breaking change
  raises ``v``: the client lists the versions it speaks in ``auth`` and the
  server picks the highest common one (:func:`negotiate_version`).
* ``id``: unique per event, sortable by time (a ULID). The same event carries
  the same id on every connection, so a client can ignore a duplicate.
* ``topic``: the client's name of the topic (``project:ACME``,
  ``issue:ACME-12``); absent on control messages and on events of the
  user's own implicit topic.
* ``ts``: when the event was created, UTC, ISO 8601 with milliseconds and ``Z``.

The Redis channel carries the same object plus two server-only fields,
``topics`` (internal topic keys) and ``audience``; see
:mod:`specivo.realtime.events`. They never reach a client.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

#: The protocol version this server speaks by default.
PROTOCOL_VERSION = 1
#: Every version this server can speak, oldest first.
SUPPORTED_VERSIONS: tuple[int, ...] = (1,)


class MessageType(StrEnum):
    """Every message type of protocol version 1."""

    # client to server
    AUTH = "auth"
    SUBSCRIBE = "subscribe"
    UNSUBSCRIBE = "unsubscribe"
    PONG = "pong"
    # server to client: protocol
    READY = "ready"
    SUBSCRIBED = "subscribed"
    UNSUBSCRIBED = "unsubscribed"
    PING = "ping"
    RESYNC = "resync"
    ERROR = "error"
    # server to client: domain events
    ISSUE_CREATED = "issue.created"
    ISSUE_UPDATED = "issue.updated"
    ISSUE_COMMENTED = "issue.commented"
    ISSUE_DELETED = "issue.deleted"
    ISSUE_MOVED = "issue.moved"
    PROJECT_CHANGED = "project.changed"
    # On the user topics of a meeting's readers only (ids, never the title).
    MEETING_CREATED = "meeting.created"
    MEETING_UPDATED = "meeting.updated"
    MEETING_DELETED = "meeting.deleted"
    # On the user topics of a chat's readers only (ids and field names, never the title or a message).
    CONVERSATION_UPDATED = "conversation.updated"
    NOTIFICATION_CHANGED = "notification.changed"
    # Redis channel only, never forwarded to a client as they are
    CONTROL_SESSION_REVOKED = "control.session_revoked"
    CONTROL_USER_DISABLED = "control.user_disabled"
    CONTROL_ACCESS_CHANGED = "control.access_changed"


#: Types a client may send.
CLIENT_TYPES: frozenset[str] = frozenset(
    {MessageType.AUTH, MessageType.SUBSCRIBE, MessageType.UNSUBSCRIBE, MessageType.PONG}
)
#: Control messages: consumed by the hubs, never sent to a client.
CONTROL_TYPES: frozenset[str] = frozenset(
    {MessageType.CONTROL_SESSION_REVOKED, MessageType.CONTROL_USER_DISABLED, MessageType.CONTROL_ACCESS_CHANGED}
)

# Refusal and removal reasons in ``subscribed`` / ``unsubscribed`` payloads.
REASON_FORBIDDEN = "forbidden"
REASON_NOT_FOUND = "not_found"
REASON_LIMIT = "limit"

# WebSocket close codes the server uses (the client's reaction is in the wiki).
CLOSE_GOING_AWAY = 1001  # server shutting down
CLOSE_AT_CAPACITY = 1013  # too many connections in this process
CLOSE_TRY_AGAIN_LATER = 1013  # same code: a subscribe's grant could not be read in time
CLOSE_PROTOCOL_ERROR = 4400
CLOSE_UNAUTHENTICATED = 4401  # no or bad auth, session ended or revoked, user disabled
CLOSE_SLOW_CONSUMER = 4408  # send queue full, or two pings without a pong
CLOSE_REPLACED = 4409  # the user opened more connections than allowed; this was the oldest
CLOSE_TOO_MANY_MESSAGES = 4429

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class EnvelopeError(ValueError):
    """A message that is not a valid envelope."""


def new_event_id() -> str:
    """A new ULID: 48 bits of milliseconds since the epoch, 80 random bits, Crockford base32."""
    value = (time.time_ns() // 1_000_000) << 80 | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def format_ts(moment: datetime) -> str:
    """``ts`` format: UTC, milliseconds, ``Z``."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_ts() -> str:
    return format_ts(datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class Envelope:
    """One message. ``to_dict()`` is what goes on the wire."""

    type: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    topic: str | None = None
    id: str = field(default_factory=new_event_id)
    ts: str = field(default_factory=now_ts)
    v: int = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        """The JSON object; ``topic`` is left out when there is none."""
        data: dict[str, Any] = {"v": self.v, "id": self.id, "type": self.type}
        if self.topic is not None:
            data["topic"] = self.topic
        data["ts"] = self.ts
        data["payload"] = dict(self.payload)
        return data

    @classmethod
    def from_dict(cls, data: Any) -> Envelope:
        """Parse a received object; unknown fields are ignored.

        A client message may omit ``id`` and ``ts`` (one is generated) and
        ``payload`` (empty). ``v`` and ``type`` are required.
        """
        if not isinstance(data, Mapping):
            raise EnvelopeError("message is not a JSON object")
        v = data.get("v")
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise EnvelopeError("missing or invalid 'v'")
        msg_type = data.get("type")
        if not isinstance(msg_type, str) or not msg_type:
            raise EnvelopeError("missing or invalid 'type'")
        payload = data.get("payload", {})
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise EnvelopeError("'payload' is not an object")
        topic = data.get("topic")
        if topic is not None and not isinstance(topic, str):
            raise EnvelopeError("'topic' is not a string")
        msg_id = data.get("id")
        if msg_id is not None and not isinstance(msg_id, str):
            raise EnvelopeError("'id' is not a string")
        ts = data.get("ts")
        if ts is not None and not isinstance(ts, str):
            raise EnvelopeError("'ts' is not a string")
        return cls(
            type=msg_type,
            payload=dict(payload),
            topic=topic,
            id=msg_id or new_event_id(),
            ts=ts or now_ts(),
            v=v,
        )


def negotiate_version(client_versions: Iterable[Any] | None) -> int | None:
    """The highest version both sides speak, or None when there is none.

    A client that lists nothing (an old client) is taken to speak version 1.
    Entries that are not positive integers are ignored.
    """
    if client_versions is None:
        offered = {1}
    else:
        offered = {v for v in client_versions if isinstance(v, int) and not isinstance(v, bool) and v > 0}
    common = offered.intersection(SUPPORTED_VERSIONS)
    return max(common) if common else None
