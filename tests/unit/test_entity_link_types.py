"""The item-type registry of the link graph: parsing refs, lookups, unknown types."""

from __future__ import annotations

import pytest

from specivo.core.exceptions import NotFoundError
from specivo.services.entity_link_nodes import HUB_TYPES
from specivo.services.entity_link_types import (
    ATTACHMENT,
    COMMIT,
    CONVERSATION,
    DECISION,
    EXPANDING_TYPES,
    ISSUE,
    ITEM_TYPES,
    MEETING,
    PULL_REQUEST,
    WIKI_PAGE,
    UnknownItemTypeError,
    item_type,
    item_type_of_search_hit,
)

pytestmark = pytest.mark.unit


def test_registry_holds_every_item_type_once_and_no_hub():
    assert list(ITEM_TYPES) == [ISSUE, WIKI_PAGE, ATTACHMENT, COMMIT, PULL_REQUEST, MEETING, DECISION, CONVERSATION]
    assert all(handler.name == name for name, handler in ITEM_TYPES.items())
    assert not set(ITEM_TYPES) & HUB_TYPES
    assert EXPANDING_TYPES == {ISSUE, WIKI_PAGE, MEETING, DECISION, CONVERSATION}
    rootable = [name for name, handler in ITEM_TYPES.items() if handler.rootable]
    assert rootable == [ISSUE, WIKI_PAGE, MEETING, DECISION, CONVERSATION]


def test_unknown_type_is_a_not_found_error():
    with pytest.raises(UnknownItemTypeError) as caught:
        item_type("glossary")
    assert isinstance(caught.value, NotFoundError)
    assert caught.value.status_code == 404
    assert "glossary" in caught.value.message


def test_search_hits_map_to_node_types():
    assert item_type_of_search_hit("issue") == ISSUE
    assert item_type_of_search_hit("wiki") == WIKI_PAGE
    assert item_type_of_search_hit("wiki_page") is None
    assert item_type_of_search_hit("attachment") is None
    assert item_type_of_search_hit("decision") == DECISION


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("ACME-12", "ACME-12"),
        ("acme-12", "acme-12"),
        ("issue:ACME-12", "ACME-12"),
        ("Issue:OTHER-3", "OTHER-3"),
        ("42", "42"),
        # Malformed keys are judged by the lookup ("not found"), as before.
        ("ACME-", "ACME-"),
        ("glossary:ACME-1", "glossary:ACME-1"),
    ],
)
def test_issue_parse_ref(ref, expected):
    assert item_type(ISSUE).parse_ref(ref) == expected


@pytest.mark.parametrize(
    "ref",
    [
        "wiki:ACME/home",
        "WIKI:ACME/home",
        "attachment:7",
        "commit:abcdef12",
        "pr:3",
        "meeting:ACME/1",
        "decision:ACME/1",
    ],
)
def test_issue_parse_ref_leaves_other_types(ref):
    assert item_type(ISSUE).parse_ref(ref) is None


def test_wiki_parse_ref():
    wiki = item_type(WIKI_PAGE)
    assert wiki.parse_ref("wiki:ACME/home") == ("ACME", "home")
    assert wiki.parse_ref("Wiki:OTHER/a/b") == ("OTHER", "a/b")
    assert wiki.parse_ref("ACME-12") is None
    assert wiki.parse_ref("attachment:7") is None
    with pytest.raises(ValueError, match="wiki:PROJECT_KEY/slug"):
        wiki.parse_ref("wiki:ACME")


def test_attachment_parse_ref():
    attachment = item_type(ATTACHMENT)
    assert attachment.parse_ref("attachment:7") == 7
    assert attachment.parse_ref("ATTACHMENT: 7") == 7
    assert attachment.parse_ref("ACME-7") is None
    assert attachment.parse_ref("pr:7") is None
    for bad in ("attachment:", "attachment:x", "attachment:0", "attachment:-1"):
        with pytest.raises(ValueError, match="attachment:<id>"):
            attachment.parse_ref(bad)


def test_commit_parse_ref():
    commit = item_type(COMMIT)
    assert commit.parse_ref("commit:ABCDEF123456") == "abcdef123456"
    assert commit.parse_ref("commit:" + "a" * 40) == "a" * 40
    assert commit.parse_ref("ACME-1") is None
    assert commit.parse_ref("wiki:ACME/x") is None
    for bad in ("commit:", "commit:xyz", "commit:abc", "commit:" + "a" * 41):
        with pytest.raises(ValueError, match="commit:<sha>"):
            commit.parse_ref(bad)
    # A hand-entered SHA is shown with its issue: no check, no description here.
    assert commit.needs_no_check("abcdef123456")
    assert not commit.needs_no_check(5)


def test_pull_request_parse_ref():
    pull_request = item_type(PULL_REQUEST)
    assert pull_request.parse_ref("pr:3") == 3
    assert pull_request.parse_ref("commit:abcd") is None
    assert pull_request.parse_ref("ACME-3") is None
    with pytest.raises(ValueError, match="pr:<id>"):
        pull_request.parse_ref("pr:three")


def test_only_commits_skip_the_check():
    for name in (ISSUE, WIKI_PAGE, ATTACHMENT, PULL_REQUEST, MEETING):
        assert not item_type(name).needs_no_check(1)
        assert not item_type(name).needs_no_check("1")
