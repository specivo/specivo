"""Helpers that keep hostile forge payloads harmless: NUL characters, issue text on other events, forge refs."""

from __future__ import annotations

import pytest

from specivo.services.repository_delivery_intake import prune_payload, without_nul
from specivo.services.search_service import extract_forge_refs

pytestmark = pytest.mark.unit


def test_nul_characters_go_from_strings_and_keys_at_any_depth():
    nested: object = "deep\x00leaf"
    for _ in range(5000):  # deeper than a recursive walk could take
        nested = {"n": nested}
    payload = {"ti\x00tle": "Before\x00after", "list": ["a\x00", 1, None, {"k": "v\x00"}], "deep": nested}
    cleaned = without_nul(payload)
    assert cleaned["title"] == "Beforeafter"
    assert cleaned["list"] == ["a", 1, None, {"k": "v"}]
    leaf = cleaned["deep"]
    while isinstance(leaf, dict):
        leaf = leaf["n"]
    assert leaf == "deepleaf"
    # The original is left alone.
    assert payload["ti\x00tle"] == "Before\x00after"


def test_a_payload_without_nul_is_copied_unchanged():
    payload = {"title": "Plain", "text": "a literal \\u0000 stays"}
    assert without_nul(payload) == payload
    assert without_nul(payload) is not payload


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
