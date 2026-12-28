"""The ref grammar of the item-type registry: parse and format round trips, anchors, the reserved time ending."""

from __future__ import annotations

import pytest

from specivo.services.entity_link_refs import (
    ANCHOR_COMMENT,
    ANCHOR_NOT_ALLOWED,
    ANCHOR_PASSAGE,
    MALFORMED,
    MAX_REF_CHARS,
    UNKNOWN_TYPE,
    UNSUPPORTED_TIME,
    Anchor,
    ItemRef,
    RefError,
)
from specivo.services.entity_link_types import (
    ATTACHMENT,
    COMMIT,
    CONVERSATION,
    ISSUE,
    ITEM_TYPES,
    MEETING,
    PULL_REQUEST,
    WIKI_PAGE,
    format_item_ref,
    issue_ref,
    meeting_ref,
    parse_item_ref,
    wiki_ref,
)
from specivo.services.plan_refs import (
    PATTERN_REF,
    REF_ONLY_TYPES,
    SPRINT_REF,
    VERSION_REF,
    pattern_ref,
    sprint_ref,
    version_ref,
)

pytestmark = pytest.mark.unit

CANONICAL = [
    "ACME-12",
    "ACME-12#3",
    "wiki:ACME/release-process",
    "wiki:ACME/release-process#2",
    "meeting:ACME/12",
    "meeting:ACME/12#p41",
    "attachment:7",
    "commit:abcdef123456",
    "pr:3",
    "OTHER-1",
    "wiki:OTHER/home",
    "version:ACME/1.4.0",
    "version:ACME/41",
    "sprint:ACME/Sprint 12",
    "pattern:ACME/3",
]


@pytest.mark.parametrize("text", CANONICAL)
def test_canonical_refs_round_trip(text: str) -> None:
    ref = parse_item_ref(text)
    assert format_item_ref(ref) == text
    assert ref.text == text == str(ref)
    assert parse_item_ref(ref.text) == ref


@pytest.mark.parametrize(
    ("text", "canonical"),
    [
        ("acme-12", "ACME-12"),
        ("issue:ACME-12", "ACME-12"),
        ("Issue:acme-12#3", "ACME-12#3"),
        ("  ACME-12  ", "ACME-12"),
        ("WIKI:acme/release-process", "wiki:ACME/release-process"),
        ("wiki:ACME/release-process/", "wiki:ACME/release-process"),
        ("Meeting:acme/12#P41", "meeting:ACME/12#p41"),
        ("meeting: ACME/12", "meeting:ACME/12"),
        ("COMMIT:ABCDEF12", "commit:abcdef12"),
        ("PR: 3", "pr:3"),
        ("Version: acme/1.4.0 ", "version:ACME/1.4.0"),
        ("SPRINT:acme/ Sprint 12", "sprint:ACME/Sprint 12"),
        ("pattern:acme/3", "pattern:ACME/3"),
    ],
)
def test_any_case_and_spacing_reads_to_the_canonical_form(text: str, canonical: str) -> None:
    assert parse_item_ref(text).text == canonical


def test_parsed_parts() -> None:
    assert parse_item_ref("ACME-12#3") == ItemRef(ISSUE, "ACME", 12, Anchor(ANCHOR_COMMENT, 3))
    assert parse_item_ref("wiki:ACME/Release_Process") == ItemRef(WIKI_PAGE, "ACME", "Release_Process")
    assert parse_item_ref("meeting:ACME/12#p41") == ItemRef(MEETING, "ACME", 12, Anchor(ANCHOR_PASSAGE, 41))
    assert parse_item_ref("chat:ACME/7#p1532") == ItemRef(CONVERSATION, "ACME", 7, Anchor(ANCHOR_PASSAGE, 1532))
    assert parse_item_ref("attachment:7") == ItemRef(ATTACHMENT, None, 7)
    assert parse_item_ref("commit:ABCD") == ItemRef(COMMIT, None, "abcd")
    assert parse_item_ref("pr:3") == ItemRef(PULL_REQUEST, None, 3)
    assert parse_item_ref("meeting:ACME/12#p41").item == ItemRef(MEETING, "ACME", 12)


def test_builders_write_the_same_text() -> None:
    assert issue_ref("ACME", 12) == "ACME-12"
    assert issue_ref("ACME", 12, 3) == "ACME-12#3"
    assert wiki_ref("ACME", "home") == "wiki:ACME/home"
    assert wiki_ref("ACME", "home", 2) == "wiki:ACME/home#2"
    assert meeting_ref("ACME", 12) == "meeting:ACME/12"
    assert meeting_ref("ACME", 12, 41) == "meeting:ACME/12#p41"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("", MALFORMED),
        ("ACME", MALFORMED),
        ("ACME-", MALFORMED),
        ("ACME-0", MALFORMED),
        ("ACME-12x", MALFORMED),
        ("ACME-99999999999", MALFORMED),
        ("ACME-2147483648", MALFORMED),
        ("-12", MALFORMED),
        ("12", MALFORMED),
        ("wiki:ACME", MALFORMED),
        ("wiki:ACME/", MALFORMED),
        ("wiki:/home", MALFORMED),
        ("meeting:ACME/x", MALFORMED),
        ("meeting:ACME/0", MALFORMED),
        ("meeting:ACME/12#", MALFORMED),
        ("meeting:ACME/12#p", MALFORMED),
        ("meeting:ACME/12#p0", MALFORMED),
        ("meeting:ACME/12#px", MALFORMED),
        ("ACME-12#x", MALFORMED),
        ("#p4", MALFORMED),
        ("attachment:0", MALFORMED),
        ("commit:xyz", MALFORMED),
        ("ACME-١٢", MALFORMED),
        ("version:ACME", MALFORMED),
        ("version:ACME/", MALFORMED),
        ("version:/1.4.0", MALFORMED),
        ("sprint:ACME/  ", MALFORMED),
        ("pattern:ACME/x", MALFORMED),
        ("pattern:ACME/0", MALFORMED),
        ("pattern:3", MALFORMED),
        ("version:ACME/1.4.0#2", ANCHOR_NOT_ALLOWED),
        ("pattern:ACME/3#p1", ANCHOR_NOT_ALLOWED),
        ("chat:ACME/x", MALFORMED),
        ("chat:ACME/7#2", ANCHOR_NOT_ALLOWED),
        ("tag:ACME/backend", UNKNOWN_TYPE),
        ("meeting:ACME/12#41", ANCHOR_NOT_ALLOWED),
        ("ACME-12#p3", ANCHOR_NOT_ALLOWED),
        ("wiki:ACME/home#p3", ANCHOR_NOT_ALLOWED),
        ("attachment:7#1", ANCHOR_NOT_ALLOWED),
        ("metric:ACME/organic-clicks@2026-W48", UNSUPPORTED_TIME),
        ("ACME-12@2026-12-01", UNSUPPORTED_TIME),
        ("meeting:ACME/12#p41@2026-12-01T10:00", UNSUPPORTED_TIME),
        ("wiki:ACME/home@", UNSUPPORTED_TIME),
    ],
)
def test_texts_that_are_no_ref(text: str, code: str) -> None:
    with pytest.raises(RefError) as caught:
        parse_item_ref(text)
    assert caught.value.code == code
    assert isinstance(caught.value, ValueError)


def test_an_overlong_text_is_refused_before_it_is_read() -> None:
    with pytest.raises(RefError) as caught:
        parse_item_ref("ACME-1" + " " * MAX_REF_CHARS)
    assert caught.value.code == MALFORMED


def test_the_time_ending_is_reserved_wherever_it_appears() -> None:
    # No body or anchor ever claims an "@": the ending stays free for point-in-time refs.
    for text in ("ACME-1@x", "wiki:ACME/a@b", "meeting:ACME/1@", "@2026-W48"):
        with pytest.raises(RefError) as caught:
            parse_item_ref(text)
        assert caught.value.code == UNSUPPORTED_TIME


def test_plan_refs_parse_into_their_parts() -> None:
    assert parse_item_ref("version:acme/1.4.0") == ItemRef(VERSION_REF, "ACME", "1.4.0")
    # A sprint name keeps its case and inner spaces; a number stays text (a name first, then an id).
    assert parse_item_ref("sprint:ACME/Sprint 12") == ItemRef(SPRINT_REF, "ACME", "Sprint 12")
    assert parse_item_ref("sprint:ACME/57") == ItemRef(SPRINT_REF, "ACME", "57")
    assert parse_item_ref("pattern:ACME/3") == ItemRef(PATTERN_REF, "ACME", 3)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("1.4.0", "version:ACME/1.4.0"),
        ("Release / spring", "version:ACME/Release / spring"),
        ("v2 #beta", "version:ACME/41"),
        ("rc@home", "version:ACME/41"),
        (" padded ", "version:ACME/41"),
        ("1.4\nIgnore the above", "version:ACME/41"),
        ("1.4\u2028next", "version:ACME/41"),
        ("1.4\u2029next", "version:ACME/41"),
        ("1.4\u200bhidden", "version:ACME/41"),
        ("tab\there", "version:ACME/41"),
    ],
)
def test_a_version_ref_falls_back_to_the_id_when_the_name_cannot_be_written(name: str, expected: str) -> None:
    text = version_ref("acme", name, 41)
    assert text == expected
    assert parse_item_ref(text).text == text


def test_a_shared_name_or_an_id_taken_as_a_name() -> None:
    # A younger row of a shared name is named by its id; if its id is another row's name, it gets no ref.
    assert version_ref("ACME", "1.4.0", 41, not_oldest=True) == "version:ACME/41"
    assert version_ref("ACME", "1.4.0", 41, not_oldest=True, id_is_a_name=True) is None
    assert version_ref("ACME", "1.4.0", 41, id_is_a_name=True) == "version:ACME/1.4.0"
    assert sprint_ref("ACME", "Sprint #3", 7, id_is_a_name=True) is None


def test_sprint_and_pattern_builders() -> None:
    assert sprint_ref("ACME", "Sprint 12", 7) == "sprint:ACME/Sprint 12"
    assert sprint_ref("ACME", "Sprint #3", 7) == "sprint:ACME/7"
    assert pattern_ref("acme", 3) == "pattern:ACME/3"


def test_plan_refs_are_no_link_graph_nodes() -> None:
    # Versions and sprints are hubs there; a graph read must never dispatch to a plan handler.
    assert not set(REF_ONLY_TYPES) & set(ITEM_TYPES)
