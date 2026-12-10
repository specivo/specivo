"""Speaker label matching without a database: normalisation, diarisation labels, the step rule, the request body."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from specivo.conversations.models.passage import normalize_label
from specivo.conversations.schemas.speaker import SpeakerMappingIn
from specivo.conversations.services.speaker_service import is_diarisation_label, match

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("label", "normalized"),
    [
        ("Alex Kim", "alex kim"),
        ("alex  kim", "alex kim"),
        ("  ALEX\tKIM \n", "alex kim"),
        ("Somchai Jaidee", "somchai jaidee"),
        ("สมชาย  ใจดี", "สมชาย ใจดี"),
        ("Straße", "strasse"),
    ],
)
def test_normalize_label(label: str, normalized: str) -> None:
    assert normalize_label(label) == normalized


@pytest.mark.parametrize(
    ("label", "diarisation"),
    [
        ("SPEAKER_00", True),
        ("SPEAKER_01", True),
        ("speaker_12", True),
        ("Speaker 1", True),
        ("speaker  2", True),
        ("SPK-3", True),
        ("Unknown speaker", True),
        ("Unknown", True),
        ("Alex Kim", False),
        ("Speaker", False),
        ("Speaker Alex", False),
        ("Alex Speaker 1", False),
        ("Priya Nair", False),
        ("สมชาย ใจดี", False),
        ("Agent 007", False),
    ],
)
def test_diarisation_labels(label: str, diarisation: bool) -> None:
    assert is_diarisation_label(label) is diarisation


def test_the_first_step_that_knows_the_name_decides() -> None:
    participants = {"alex kim": {("user", 1)}}
    members = {"alex kim": {("user", 2), ("user", 3)}, "sam lee": {("user", 4)}}
    externals = {"sam lee": {("external", 9)}, "priya nair": {("external", 7)}}
    steps = [participants, members, externals]
    # An earlier unique match wins over an ambiguous later step.
    assert match("alex kim", steps) == ("user", 1)
    # Members come before external participants.
    assert match("sam lee", steps) == ("user", 4)
    assert match("priya nair", steps) == ("external", 7)
    assert match("nobody here", steps) is None


def test_an_ambiguous_step_stops_the_search() -> None:
    steps = [{"sam lee": {("user", 1), ("user", 2)}}, {"sam lee": {("external", 5)}}]
    assert match("sam lee", steps) is None


def test_partial_names_do_not_match() -> None:
    assert match(normalize_label("Alex"), [{"alex kim": {("user", 1)}}]) is None


@pytest.mark.parametrize(
    "body",
    [
        {"user_id": 1, "external_participant_id": 2},
        {"user_login": "alex", "external_name": "Alex Kim"},
        {"user_id": 1, "user_login": "alex"},
        {"add_participant": True},
        {"unknown": 1},
        {"external_name": "   "},
        {"user_login": " "},
    ],
)
def test_mapping_body_rejects_more_than_one_target(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SpeakerMappingIn.model_validate(body)


def test_mapping_body_targets() -> None:
    assert SpeakerMappingIn.model_validate({}).user_id is None
    assert SpeakerMappingIn.model_validate({"external_name": "  Chanida   Boonmee "}).external_name == "Chanida Boonmee"
