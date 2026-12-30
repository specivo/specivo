"""The realtime envelope, version negotiation and the channel form of live events."""

from __future__ import annotations

import time

import pytest

from specivo.realtime.envelope import (
    CLIENT_TYPES,
    CONTROL_TYPES,
    PROTOCOL_VERSION,
    Envelope,
    EnvelopeError,
    MessageType,
    negotiate_version,
    new_event_id,
)
from specivo.realtime.events import Audience, LiveEvent, issue_topic, project_topic, split_topic, user_topic

pytestmark = pytest.mark.unit


class TestEnvelope:
    def test_to_dict_has_every_field(self):
        env = Envelope(MessageType.ISSUE_UPDATED, {"issue_id": 3}, topic="project:ACME", id="01X", ts="T")
        assert env.to_dict() == {
            "v": 1,
            "id": "01X",
            "type": "issue.updated",
            "topic": "project:ACME",
            "ts": "T",
            "payload": {"issue_id": 3},
        }

    def test_topic_is_absent_when_none(self):
        assert "topic" not in Envelope(MessageType.PING).to_dict()

    def test_defaults(self):
        env = Envelope(MessageType.PING)
        assert env.v == PROTOCOL_VERSION == 1
        assert env.payload == {}
        assert len(env.id) == 26
        assert env.ts.endswith("Z")

    def test_is_frozen(self):
        env = Envelope(MessageType.PING)
        with pytest.raises(AttributeError):
            env.type = "pong"  # type: ignore[misc]

    def test_round_trip(self):
        env = Envelope(MessageType.SUBSCRIBED, {"topic": "issue:ACME-1"})
        assert Envelope.from_dict(env.to_dict()) == env

    def test_unknown_fields_are_ignored(self):
        env = Envelope.from_dict({"v": 1, "type": "pong", "future": {"x": 1}})
        assert env.type == "pong"
        assert env.payload == {}

    def test_client_message_may_omit_id_ts_and_payload(self):
        env = Envelope.from_dict({"v": 1, "type": "subscribe", "payload": None})
        assert env.id and env.ts
        assert env.payload == {}

    @pytest.mark.parametrize(
        "data",
        [
            [],
            "text",
            {"type": "pong"},
            {"v": "1", "type": "pong"},
            {"v": True, "type": "pong"},
            {"v": 0, "type": "pong"},
            {"v": 1},
            {"v": 1, "type": ""},
            {"v": 1, "type": 5},
            {"v": 1, "type": "pong", "payload": []},
            {"v": 1, "type": "pong", "topic": 3},
            {"v": 1, "type": "pong", "id": 3},
            {"v": 1, "type": "pong", "ts": 3},
        ],
    )
    def test_malformed_is_refused(self, data):
        with pytest.raises(EnvelopeError):
            Envelope.from_dict(data)


class TestEventIds:
    def test_unique_and_crockford(self):
        ids = {new_event_id() for _ in range(500)}
        assert len(ids) == 500
        assert all(len(i) == 26 and set(i) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ") for i in ids)

    def test_sortable_by_time(self):
        first = new_event_id()
        time.sleep(0.002)
        assert new_event_id() > first


class TestNegotiation:
    @pytest.mark.parametrize(
        ("offered", "expected"),
        [
            ([1], 1),
            ([1, 2, 3], 1),
            ([2], None),
            ([], None),
            (None, 1),
            (["1", True, 1.0, -1], None),
            ([0, 1], 1),
        ],
    )
    def test_highest_common_version(self, offered, expected):
        assert negotiate_version(offered) == expected


class TestTypes:
    def test_client_and_control_types_are_disjoint(self):
        assert not CLIENT_TYPES & CONTROL_TYPES

    def test_control_types_are_prefixed(self):
        assert all(t.startswith("control.") for t in CONTROL_TYPES)


class TestLiveEvent:
    def test_internal_topics(self):
        assert project_topic(12) == "project:12"
        assert issue_topic(345) == "issue:345"
        assert user_topic(7) == "user:7"
        assert split_topic("issue:345") == ("issue", 345)
        assert split_topic("project:ACME") is None
        assert split_topic("wiki:1") is None
        assert split_topic("project") is None
        assert split_topic("project:\u00b2") is None  # superscript two: isdigit() but not int()
        assert split_topic("issue:\u0661\u0662") is None  # Arabic-Indic digits

    def test_topics_are_deduplicated_in_order(self):
        event = LiveEvent("issue.updated", ("project:1", "issue:2", "project:1"))
        assert event.topics == ("project:1", "issue:2")

    def test_channel_round_trip(self):
        event = LiveEvent(
            MessageType.ISSUE_UPDATED,
            (project_topic(1), issue_topic(2)),
            {"issue_id": 2, "changed": ["status_id"]},
            Audience(
                project_id=1,
                is_private=True,
                was_private=False,
                user_ids=[5, None, 4],
                was_user_ids=[4],
                authored_by=(6, 5),
                was_authored_by=(6, None),
            ),
        )
        message = event.to_channel_message()
        assert message["topics"] == ["project:1", "issue:2"]
        assert message["audience"]["user_ids"] == [4, 5]
        assert message["audience"]["authored_by"] == [6, 5]
        assert "topic" not in message
        assert LiveEvent.from_channel_message(message) == event

    def test_channel_message_without_audience(self):
        event = LiveEvent(MessageType.NOTIFICATION_CHANGED, (user_topic(3),), {"reason": "read"})
        assert LiveEvent.from_channel_message(event.to_channel_message()) == event

    @pytest.mark.parametrize(
        "data",
        [
            None,
            {},
            {"type": "x", "topics": "project:1"},
            {"type": "x", "topics": [1]},
            {"type": "x", "payload": []},
            {"type": "x", "audience": []},
            {"type": "x", "audience": {"is_private": True}},
        ],
    )
    def test_malformed_channel_message(self, data):
        with pytest.raises(EnvelopeError):
            LiveEvent.from_channel_message(data)

    def test_entity_id(self):
        assert LiveEvent("issue.updated", payload={"issue_id": 4, "project_id": 1}).entity_id() == 4
        assert LiveEvent("project.changed", payload={"project_id": 1}).entity_id() == 1
        assert LiveEvent("notification.changed", payload={"notification_id": 9}).entity_id() == 9
        assert LiveEvent("notification.changed", payload={"reason": "bulk"}).entity_id() is None

    def test_two_changes_of_a_conversation_are_two_events(self):
        def key(number: int, *changed: str) -> object:
            payload = {"conversation_id": number, "project_id": 1, "changed": list(changed)}
            return LiveEvent("conversation.updated", payload=payload).entity_id()

        assert key(4, "requests") == key(4, "requests")
        assert len({key(4, "requests"), key(4, "speakers"), key(5, "requests")}) == 3


def test_lacks_audience():
    from specivo.realtime.events import lacks_audience

    assert lacks_audience(LiveEvent("issue.updated", (project_topic(1),)))
    assert lacks_audience(LiveEvent("issue.commented", (issue_topic(1),)))
    assert not lacks_audience(LiveEvent("issue.updated", (project_topic(1),), audience=Audience(project_id=1)))
    assert not lacks_audience(LiveEvent("project.changed", (project_topic(1),)))
    assert not lacks_audience(LiveEvent("notification.changed", (user_topic(1),)))
    assert not lacks_audience(LiveEvent("control.user_disabled"))
