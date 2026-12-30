"""What a publisher hands over: :class:`LiveEvent` and its :class:`Audience`.

A live event is a thin "something changed" signal: ids and field names, never
titles, text or user names. The browser refetches what it shows over HTTP,
through the usual permission checks.

Topics on an event are **internal keys** built from ids (:func:`project_topic`,
:func:`issue_topic`, :func:`user_topic`): ``project:12``, ``issue:345``,
``user:7``. Clients subscribe by key (``project:ACME``); the hub resolves the
key to an id at subscribe time and routes by id.

The audience says who may receive an event on a project or issue topic; the
hub checks it against each subscription's grant
(:func:`specivo.realtime.topics.audience_allows`). ``audience=None`` means the
event has no per-row visibility, and is allowed only for ``project.changed``
and for events on the user topic (:func:`lacks_audience`): ``publish`` raises
for any other event without one, and the hub drops it.

On the Redis channel an event is the client envelope plus ``topics`` and
``audience`` (:meth:`LiveEvent.to_channel_message`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from specivo.realtime.envelope import PROTOCOL_VERSION, EnvelopeError, MessageType, new_event_id, now_ts

TOPIC_PROJECT = "project"
TOPIC_ISSUE = "issue"
TOPIC_USER = "user"


def project_topic(project_id: int) -> str:
    return f"{TOPIC_PROJECT}:{project_id}"


def issue_topic(issue_id: int) -> str:
    return f"{TOPIC_ISSUE}:{issue_id}"


def user_topic(user_id: int) -> str:
    return f"{TOPIC_USER}:{user_id}"


def split_topic(topic: str) -> tuple[str, int] | None:
    """``("project", 12)`` for ``"project:12"``; None for anything that is not an internal key."""
    kind, sep, raw_id = topic.partition(":")
    # ``str.isdigit`` alone accepts characters such as "²" that ``int`` refuses.
    if not sep or kind not in (TOPIC_PROJECT, TOPIC_ISSUE, TOPIC_USER) or not (raw_id.isascii() and raw_id.isdigit()):
        return None
    return kind, int(raw_id)


def _ids(values: Iterable[int | None] | None) -> tuple[int, ...] | None:
    if values is None:
        return None
    return tuple(sorted({int(v) for v in values if v is not None}))


def _authorship(value: Iterable[int | None] | None) -> tuple[int, int | None] | None:
    """``(author id, on_behalf_of_id)`` from a pair; None for no author."""
    if value is None:
        return None
    author_id, on_behalf_of_id = value
    if author_id is None:
        return None
    return int(author_id), None if on_behalf_of_id is None else int(on_behalf_of_id)


@dataclass(frozen=True, slots=True)
class Audience:
    """Who may receive an issue event: the issue's visibility before and after the change.

    * ``project_id``: must equal the grant's project.
    * ``is_private`` / ``user_ids`` / ``authored_by``: privacy, the people
      whose own the issue is whoever reads (the assignee and the person an
      agent created it for), and ``(author id, on_behalf_of_id)``, after the
      change. The author's own depends on the reader (an agent's authorship
      counts only for the person it works for now:
      ``specivo.services.issue_ownership``), so the hub decides it with the
      grant.
    * ``was_private`` / ``was_user_ids`` / ``was_authored_by``: the same
      before the change; None when there is no "before" (a created issue),
      and then only the state after counts.
    * ``private_note`` / ``note_author_id``: set for a comment that is a
      private note; it additionally needs ``private_notes`` in the grant or
      to be the note's author.

    Build it with plain iterables; ids are normalised to a sorted tuple
    without ``None`` (an unassigned issue passes ``[author_id, None]``).
    """

    project_id: int
    is_private: bool = False
    was_private: bool | None = None
    user_ids: tuple[int, ...] = ()
    was_user_ids: tuple[int, ...] | None = None
    private_note: bool = False
    note_author_id: int | None = None
    authored_by: tuple[int, int | None] | None = None
    was_authored_by: tuple[int, int | None] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_ids", _ids(self.user_ids) or ())
        object.__setattr__(self, "was_user_ids", _ids(self.was_user_ids))
        object.__setattr__(self, "authored_by", _authorship(self.authored_by))
        object.__setattr__(self, "was_authored_by", _authorship(self.was_authored_by))

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "is_private": self.is_private,
            "was_private": self.was_private,
            "user_ids": list(self.user_ids),
            "was_user_ids": None if self.was_user_ids is None else list(self.was_user_ids),
            "private_note": self.private_note,
            "note_author_id": self.note_author_id,
            "authored_by": None if self.authored_by is None else list(self.authored_by),
            "was_authored_by": None if self.was_authored_by is None else list(self.was_authored_by),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Audience:
        try:
            return cls(
                project_id=int(data["project_id"]),
                is_private=bool(data.get("is_private", False)),
                was_private=None if data.get("was_private") is None else bool(data["was_private"]),
                user_ids=tuple(int(v) for v in data.get("user_ids") or ()),
                was_user_ids=None if data.get("was_user_ids") is None else tuple(int(v) for v in data["was_user_ids"]),
                private_note=bool(data.get("private_note", False)),
                note_author_id=None if data.get("note_author_id") is None else int(data["note_author_id"]),
                authored_by=data.get("authored_by"),
                was_authored_by=data.get("was_authored_by"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EnvelopeError(f"invalid audience: {exc}") from exc


@dataclass(frozen=True, slots=True)
class LiveEvent:
    """One event for the hubs.

    ``topics`` are internal keys (``project:12``, ``issue:345``, ``user:7``).
    ``id`` and ``ts`` are fixed when the event is created, so every
    connection sees the same id. Control messages are live events too, with
    no topics and no audience.
    """

    type: str
    topics: tuple[str, ...] = ()
    payload: Mapping[str, Any] = field(default_factory=dict)
    audience: Audience | None = None
    id: str = field(default_factory=new_event_id)
    ts: str = field(default_factory=now_ts)

    def __post_init__(self) -> None:
        object.__setattr__(self, "topics", tuple(dict.fromkeys(self.topics)))

    def to_channel_message(self) -> dict[str, Any]:
        """The object published on the Redis channel."""
        return {
            "v": PROTOCOL_VERSION,
            "id": self.id,
            "type": self.type,
            "ts": self.ts,
            "payload": dict(self.payload),
            "topics": list(self.topics),
            "audience": None if self.audience is None else self.audience.to_dict(),
        }

    @classmethod
    def from_channel_message(cls, data: Any) -> LiveEvent:
        """Parse a channel message; raises :class:`EnvelopeError` when it is malformed."""
        if not isinstance(data, Mapping):
            raise EnvelopeError("channel message is not an object")
        msg_type = data.get("type")
        if not isinstance(msg_type, str) or not msg_type:
            raise EnvelopeError("missing 'type'")
        topics = data.get("topics")
        if topics is None:
            topics = []
        if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
            raise EnvelopeError("'topics' is not a list of strings")
        payload = data.get("payload")
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise EnvelopeError("'payload' is not an object")
        raw_audience = data.get("audience")
        if raw_audience is not None and not isinstance(raw_audience, Mapping):
            raise EnvelopeError("'audience' is not an object")
        return cls(
            type=msg_type,
            topics=tuple(topics),
            payload=dict(payload),
            audience=None if raw_audience is None else Audience.from_dict(raw_audience),
            id=str(data.get("id") or new_event_id()),
            ts=str(data.get("ts") or now_ts()),
        )

    def entity_id(self) -> Any:
        """What the hub's duplicate check uses next to type and topic.

        One commit can change a conversation in several ways, each with its own event, and a page listens for
        the kind it shows: only an event that names the same fields says the same.
        """
        if "conversation_id" in self.payload:
            return self.payload["conversation_id"], tuple(self.payload.get("changed", ()))
        for key in ("issue_id", "meeting_id", "project_id", "notification_id"):
            if key in self.payload:
                return self.payload[key]
        return None


def lacks_audience(event: LiveEvent) -> bool:
    """Whether *event* is on a project or issue topic without an audience, which only ``project.changed`` may be.

    Such an event would reach every subscriber of the topic whatever the
    issue's visibility; a producer that forgets the audience must fail, not leak.
    """
    if event.audience is not None or event.type == MessageType.PROJECT_CHANGED:
        return False
    return any((split_topic(t) or ("", 0))[0] in (TOPIC_PROJECT, TOPIC_ISSUE) for t in event.topics)
