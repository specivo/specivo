"""The shape of a proposed meeting item: per-kind schemas, cleaning, and the literal excerpt check (no database)."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.services import meeting_proposal_payloads as payloads

pytestmark = pytest.mark.unit


def _item(kind: str, payload: dict[str, Any], numbers: list[int] | None = None, **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "payload": payload, "passage_numbers": numbers or [1], **extra}


VALID = {
    "summary": {"text": "The team agreed on the export plan."},
    "decision": {"title": "Hosted export first", "statement": "The first release ships the hosted export."},
    "action_item": {"text": "Send the sample", "assignee": "alex", "due_date": "2026-12-11"},
    "link": {"target": "ACME-41", "link_type": "action_for"},
}


@pytest.mark.parametrize("kind", sorted(VALID))
def test_a_valid_item_of_each_kind_is_kept_as_sent(kind: str) -> None:
    item = payloads.clean_item(_item(kind, dict(VALID[kind]), [3, 4], quote="the export"))
    assert item.kind == kind
    assert item.payload == VALID[kind]
    assert item.passage_numbers == [3, 4]
    assert item.quote == "the export"


@pytest.mark.parametrize(
    ("kind", "payload", "reason"),
    [
        ("summary", {}, "payload.text: required"),
        ("decision", {"title": "Only a title"}, "payload.statement: required"),
        ("action_item", {"assignee": "alex"}, "payload.text: required"),
        ("link", {"link_type": "discussed"}, "payload.target: required"),
        ("summary", {"text": "Fine", "html": "<b>x</b>"}, "payload: unknown field"),
        ("decision", {"title": "x" * 256, "statement": "Too long a title"}, "payload.title: too long"),
        ("action_item", {"text": "x" * 1001}, "payload.text: too long"),
        ("summary", {"text": ""}, "payload.text: empty"),
        ("link", {"target": "ACME-1", "link_type": "created_from"}, "payload.link_type: invalid value"),
        ("action_item", {"text": "Due", "due_date": "next Friday"}, "payload.due_date: invalid value"),
        ("action_item", {"text": "Due", "due_date": "2026-02-30"}, "payload.due_date: not a date"),
        ("summary", {"text": 42}, "payload.text: invalid value"),
    ],
)
def test_a_payload_that_breaks_its_kinds_schema_is_refused_naming_the_field(
    kind: str, payload: dict[str, Any], reason: str
) -> None:
    with pytest.raises(payloads.PayloadError) as exc:
        payloads.clean_item(_item(kind, payload))
    assert str(exc.value) == reason


@pytest.mark.parametrize(
    ("item", "reason"),
    [
        ({"kind": "minutes", "payload": {}, "passage_numbers": [1]}, "kind: invalid value"),
        ({"kind": "summary", "payload": {"text": "x"}}, "passage_numbers: required"),
        ({"kind": "summary", "payload": {"text": "x"}, "passage_numbers": []}, "passage_numbers: empty"),
        ({"kind": "summary", "payload": {"text": "x"}, "passage_numbers": [0]}, "passage_numbers.0: invalid value"),
        ({"kind": "summary", "payload": {"text": "x"}, "passage_numbers": [2, 2]}, "passage_numbers: invalid value"),
        ({"kind": "summary", "payload": {"text": "x"}, "passage_numbers": [True]}, "passage_numbers.0: invalid value"),
        (
            {"kind": "summary", "payload": {"text": "x"}, "passage_numbers": list(range(1, 52))},
            "passage_numbers: too long",
        ),
        ({"kind": "summary", "payload": {"text": "x"}, "passage_numbers": [1], "extra": 1}, "unknown field"),
        ({"kind": "summary", "payload": {"text": "x"}, "passage_numbers": [1], "quote": "q" * 1001}, "quote: too long"),
        ("not an object", "item: invalid value"),
    ],
)
def test_an_item_that_breaks_the_item_schema_is_refused(item: Any, reason: str) -> None:
    with pytest.raises(payloads.PayloadError) as exc:
        payloads.clean_item(item)
    assert str(exc.value) == reason


def test_control_and_format_characters_are_removed_and_html_stays_as_text() -> None:
    raw = {
        "title": "Ship‮ it\x00\x1b[31m\nnow",
        "statement": "Line one\x07\r\n\r\n\r\n\r\nLine​ two <script>alert(1)</script>\t end",
    }
    item = payloads.clean_item(_item("decision", raw))
    assert item.payload["title"] == "Ship it[31m now"
    assert item.payload["statement"] == "Line one\n\nLine two <script>alert(1)</script> end"
    for value in item.payload.values():
        assert not any(ord(ch) < 32 and ch != "\n" for ch in value)
        assert "‮" not in value and "​" not in value


def test_a_field_of_only_control_characters_is_empty_after_cleaning() -> None:
    with pytest.raises(payloads.PayloadError) as exc:
        payloads.clean_item(_item("summary", {"text": "\x00\x01​"}))
    assert str(exc.value) == "payload.text: empty"


def test_an_empty_optional_field_is_left_out_and_a_link_gets_its_default_type() -> None:
    item = payloads.clean_item(_item("action_item", {"text": "Call back", "assignee": " \x00 ", "due_date": None}))
    assert item.payload == {"text": "Call back"}
    assert payloads.clean_item(_item("link", {"target": " ACME-7 "})).payload == {
        "target": "ACME-7",
        "link_type": "discussed",
    }


def test_edits_are_laid_over_the_payload_and_checked_again() -> None:
    base = {"title": "Hosted export", "statement": "Ship it.", "rationale": "Cheaper"}
    assert payloads.merged_payload("decision", base, {"statement": "Ship it in January.", "rationale": None}) == {
        "title": "Hosted export",
        "statement": "Ship it in January.",
    }
    with pytest.raises(payloads.PayloadError):
        payloads.merged_payload("decision", base, {"colour": "red"})
    with pytest.raises(payloads.PayloadError):
        payloads.merged_payload("decision", base, {"title": None})


PASSAGES = ["We go with the hosted   export.", "It ships\nin January, as planned.", "Unrelated small talk."]


@pytest.mark.parametrize(
    "quote",
    [
        "the hosted export",
        "We go with the hosted export.",
        "hosted  export",  # white space compared as single spaces
        "export. It ships in January",  # across the boundary of two cited passages
        "  It ships in January,  ",
    ],
)
def test_a_literal_excerpt_of_the_cited_passages_matches(quote: str) -> None:
    assert payloads.quote_in_passages(quote, PASSAGES[:2])


@pytest.mark.parametrize(
    "quote",
    [
        "The hosted export",  # case differs
        "we go with the cloud export",  # words changed
        "Unrelated small talk",  # a passage that is not cited
        "planned. Unrelated",  # runs into a passage that is not cited
        "hostedexport",
        "   ",
    ],
)
def test_a_quote_that_is_not_an_excerpt_of_the_cited_passages_fails(quote: str) -> None:
    assert not payloads.quote_in_passages(quote, PASSAGES[:2])


def test_a_huge_list_of_cited_numbers_is_refused_before_the_schema_walks_it() -> None:
    item = {"kind": "summary", "payload": {"text": "x"}, "passage_numbers": [{"a": n} for n in range(10_000)]}
    with pytest.raises(payloads.PayloadError) as exc:
        payloads.clean_item(item)
    assert str(exc.value) == "passage_numbers: too long"
