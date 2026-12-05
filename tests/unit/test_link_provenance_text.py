"""The text of link provenance: edge ids, the compact marker, the Links block label, the ``confirmed`` filter."""

from __future__ import annotations

import pytest

from specivo.services.link_provenance import describe_label, edge_id, matches_confirmed, note, parse_edge_id

pytestmark = pytest.mark.unit


def test_edge_ids_round_trip():
    assert edge_id(("text", 12)) == "link:12"
    assert edge_id(("relation", 7)) == "relation:7"
    assert edge_id(("mentions", 31)) == "mention:31"
    assert edge_id(("hierarchy", "issue", 1, 2)) is None
    assert edge_id(("similar", 3)) is None
    assert parse_edge_id("mention:31") == ("mention", 31)
    for bad in ("mention", "mention:", "mention:x", "passage:1", "link:-1", "", "link:" + "9" * 19):
        assert parse_edge_id(bad) is None


@pytest.mark.parametrize(
    ("shape", "label", "expected"),
    [
        (None, None, ""),
        ({"origin": "person", "confirmation": "explicit"}, None, ""),
        ({"origin": "text", "confirmation": "explicit"}, None, ""),
        ({"origin": "import", "confirmation": "explicit"}, None, ""),
        ({"origin": "rule", "detail": "glossary", "confirmation": "unconfirmed"}, None, "{rule:glossary}"),
        ({"origin": "llm", "confirmation": "unconfirmed"}, "0.72", "{llm 0.72 unconfirmed}"),
        ({"origin": "similarity", "confirmation": "confirmed"}, "documents", "{similarity confirmed}"),
        ({"origin": "agent", "on_behalf_of": "alex", "confirmation": "explicit"}, None, "{agent for alex}"),
        ({"origin": "agent", "autonomous": True, "confirmation": "explicit"}, None, "{agent autonomous}"),
        ({"origin": "agent", "confirmation": "explicit"}, None, "{agent}"),
    ],
)
def test_note(shape, label, expected):
    assert note(shape, label) == expected


def test_note_without_agents_marks_only_what_is_not_explicit():
    assert note({"origin": "agent", "on_behalf_of": "alex", "confirmation": "explicit"}, agents=False) == ""
    assert note({"origin": "llm", "confirmation": "unconfirmed"}, "0.80", agents=False) == "{llm 0.80 unconfirmed}"


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ({"origin": "text", "confirmation": "explicit"}, "written in the text"),
        ({"origin": "person", "by": "alex", "confirmation": "explicit"}, "added by alex"),
        (
            {"origin": "agent", "agent": {"client": "claude-code"}, "on_behalf_of": "alex", "confirmation": "explicit"},
            "added by claude-code on behalf of alex",
        ),
        (
            {"origin": "agent", "by": "build-bot", "autonomous": True, "confirmation": "explicit"},
            "added by build-bot (autonomous)",
        ),
        (
            {"origin": "agent", "by": "build-bot", "on_behalf_of": "unknown", "confirmation": "explicit"},
            "added by build-bot, on behalf of: unknown",
        ),
        (
            {"origin": "llm", "on_behalf_of": "priya", "confirmation": "unconfirmed"},
            "LLM, started by priya, not confirmed",
        ),
        (
            {
                "origin": "llm",
                "confirmation": "agent_confirmed",
                "confirmed_by": "alex",
                "confirmed_on_behalf_of": "alex",
            },
            "LLM, accepted by an agent on behalf of alex",
        ),
        (
            {
                "origin": "llm",
                "confirmation": "agent_confirmed",
                "confirmed_by": "bot",
                "confirmed_on_behalf_of": "alex",
            },
            "LLM, accepted by bot on behalf of alex",
        ),
        (
            {"origin": "similarity", "confirmation": "confirmed", "confirmed_by": "alex"},
            "suggested by similarity, accepted by alex",
        ),
        ({"origin": "unknown", "confirmation": "explicit"}, "origin unknown"),
    ],
)
def test_describe_label(shape, expected):
    assert describe_label(shape) == expected


def test_matches_confirmed():
    explicit = {"origin": "text", "confirmation": "explicit"}
    person = {"origin": "llm", "confirmation": "confirmed"}
    for_user = {"origin": "llm", "confirmation": "agent_confirmed", "confirmed_on_behalf_of": "alex"}
    alone = {"origin": "llm", "confirmation": "agent_confirmed"}
    waiting = {"origin": "llm", "confirmation": "unconfirmed"}
    live = None
    table = {
        True: [explicit, person, for_user, alone, live],
        "any": [explicit, person, for_user, alone, live],
        "agent_for_user": [explicit, person, for_user, live],
        "person": [explicit, person, live],
        False: [waiting],
    }
    for wanted, kept in table.items():
        everything = [explicit, person, for_user, alone, waiting, live]
        assert [s for s in everything if matches_confirmed(s, wanted)] == kept, wanted
