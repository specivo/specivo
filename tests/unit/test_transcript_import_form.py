"""The import dialog's offset field and the speaker screen's target tokens."""

from __future__ import annotations

import pytest

from specivo.core.exceptions import ValidationError
from specivo.services.meeting_speaker_pages import mapping_from_token
from specivo.web.transcript_import_form import parse_offset

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("text", "ms"),
    [
        ("", 0),
        ("  ", 0),
        ("90", 90_000),
        ("12.5", 12_500),
        ("0:07,25", 7_250),
        ("1:30", 90_000),
        ("1:02:03", 3_723_000),
    ],
)
def test_offsets_read_as_milliseconds(text: str, ms: int) -> None:
    assert parse_offset(text) == ms


@pytest.mark.parametrize("text", ["1:60", "1:02:60", "1:60:00", "1:2:3:4", "-5", "ten", "1:", ":30", "999999999999"])
def test_bad_offsets_are_refused(text: str) -> None:
    with pytest.raises(ValidationError):
        parse_offset(text)


def test_tokens_name_a_user_a_guest_a_new_person_or_nobody() -> None:
    assert mapping_from_token("u:12").user_id == 12
    assert mapping_from_token("x:7").external_participant_id == 7
    assert mapping_from_token("n:  Napat   Srisuk ").external_name == "Napat Srisuk"
    nobody = mapping_from_token("none")
    assert (nobody.user_id, nobody.external_participant_id, nobody.external_name) == (None, None, None)


@pytest.mark.parametrize("token", ["", "u:", "u:abc", "x:-1", "n:", "n:   ", "none:1", "z:1", "n:" + "x" * 201])
def test_malformed_tokens_are_refused(token: str) -> None:
    with pytest.raises(ValidationError):
        mapping_from_token(token)
