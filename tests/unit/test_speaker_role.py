"""Staff, client or bot, and what a batch says about one account."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from specivo.conversations.models.passage import Speaker
from specivo.conversations.services.ingest_batch import Seen
from specivo.conversations.services.speaker_roles import speaker_role

_AT = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("fields", "role"),
    [
        ({"user_id": 7, "mapped_by": "auto"}, "staff"),
        ({"user_id": 7, "mapped_by": "person"}, "staff"),
        ({"user_id": 8, "mapped_by": "person"}, "client"),  # a user of another project
        ({"external_participant_id": 7, "mapped_by": "person"}, "client"),
        ({"mapped_by": "person"}, "client"),  # mapped to nobody
        ({}, "client"),
        ({"is_bot": True}, "bot"),
        ({"is_bot": True, "user_id": 7, "mapped_by": "person"}, "bot"),
    ],
)
def test_the_role_of_a_speaker(fields: dict, role: str) -> None:
    assert speaker_role(Speaker(label="Alex Kim", **fields), {7}) == role


def test_the_later_names_win_in_any_order() -> None:
    early = Seen(_AT, _AT, "Dana", "dana", wrote=True)
    late = Seen(_AT + timedelta(minutes=5), _AT + timedelta(minutes=5), "Dana Wong", None, wrote=False)
    expected = Seen(_AT, _AT + timedelta(minutes=5), "Dana Wong", "dana", wrote=True)
    assert early.merged(late) == late.merged(early) == expected
