"""Helpers that keep hostile forge payloads harmless: NUL characters, issue text on other events, forge refs."""

from __future__ import annotations

import json

import pytest

from specivo.services.repository_delivery_intake import decode_payload, prune_payload, without_unstorable_text
from specivo.services.search_service import extract_forge_refs

pytestmark = pytest.mark.unit


def test_nul_characters_go_from_strings_and_keys_at_any_depth():
    nested: object = "deep\x00leaf"
    for _ in range(5000):  # deeper than a recursive walk could take
        nested = {"n": nested}
    payload = {"ti\x00tle": "Before\x00after", "list": ["a\x00", 1, None, {"k": "v\x00"}], "deep": nested}
    cleaned = without_unstorable_text(payload)
    assert cleaned["title"] == "Beforeafter"
    assert cleaned["list"] == ["a", 1, None, {"k": "v"}]
    leaf = cleaned["deep"]
    while isinstance(leaf, dict):
        leaf = leaf["n"]
    assert leaf == "deepleaf"
    # The original is left alone.
    assert payload["ti\x00tle"] == "Before\x00after"


def test_a_payload_with_nothing_to_drop_is_copied_unchanged():
    payload = {"title": "Plain \U0001f600 emoji", "nested": {"n": [1, 2.5, None]}}
    copied = without_unstorable_text(payload)
    assert copied == payload
    assert copied is not payload


def test_a_literal_backslash_u0000_is_text_and_stays():
    payload = {"text": "a literal \\u0000 stays"}
    assert without_unstorable_text(payload) == payload


def test_lone_surrogates_go_and_paired_characters_stay():
    payload = json.loads('{"title": "a\\ud800b \\ud83d\\ude00", "\\udfffkey": 1}')
    cleaned = without_unstorable_text(payload)
    assert cleaned == {"title": "ab \U0001f600", "key": 1}


def test_keys_that_differ_only_by_nul_keep_the_last_value():
    assert without_unstorable_text({"a\x00": 1, "a": 2}) == {"a": 2}


@pytest.mark.parametrize(
    "body",
    [b'{"n": NaN}', b'{"n": Infinity}', b'{"n": -Infinity}', b'{"n": 1e999}', b'{"a": [' * 600 + b"]}" * 600],
    ids=["nan", "infinity", "minus-infinity", "overflow", "too-deep"],
)
def test_a_body_postgresql_cannot_store_is_unparsable(body):
    assert decode_payload(body) is None


def test_an_ordinary_body_decodes():
    nested = b'{"a": [' * 20 + b'{"x": 1.5}' + b"]}" * 20
    assert decode_payload(nested) is not None
    assert decode_payload(b'{"number": 8, "ratio": 0.25}') == {"number": 8, "ratio": 0.25}


def test_the_issue_object_is_dropped_only_from_other_events():
    payload = {"issue": {"title": "Captured"}, "ref": "refs/heads/main", "commits": []}
    assert "issue" not in prune_payload(payload, issue_text=False)
    assert prune_payload(payload)["issue"] == {"title": "Captured"}


@pytest.mark.parametrize(
    ("query", "refs"),
    [
        ("example-org/widgets#8", ["example-org/widgets#8"]),
        ("see Example-Org/Widgets#8 and group/sub/repo#12", ["example-org/widgets#8", "group/sub/repo#12"]),
        ("https://forge.example.com/a/b#3", []),
        ("a/b#c", []),
        ("widgets#8", []),
        ("#8", []),
    ],
)
def test_forge_refs_are_read_as_a_forge_writes_them(query, refs):
    assert extract_forge_refs(query) == refs
