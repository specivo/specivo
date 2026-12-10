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
    everything = [explicit, person, for_user, alone, waiting, live]
    for wanted, kept in table.items():
        # Whether a confirmation names a person comes from the row, not from what this reader is shown.
        got = [s for s in everything if matches_confirmed(s, wanted, for_person=s is for_user)]
        assert got == kept, wanted


def test_an_edge_filter_keeps_only_what_stays_joined_to_the_root():
    from specivo.services.entity_link_model import LinkEdge, LinkGraph, LinkNode
    from specivo.services.link_provenance import filter_edges

    def node(ref: str) -> LinkNode:
        return LinkNode(ref=ref, type="issue", title=ref, status=None, url=None)

    def edge(source: str, target: str, state: str) -> LinkEdge:
        shape = {"origin": "llm", "confirmation": state}
        return LinkEdge(source=source, target=target, kind="relation", direction=None, provenance=shape)

    graph = LinkGraph(
        root=node("A-1"),
        nodes=[node("A-2"), node("A-3"), node("A-4")],
        edges=[
            edge("A-1", "A-2", "confirmed"),
            edge("A-1", "A-3", "unconfirmed"),  # dropped: A-3 and what hangs on it go
            edge("A-3", "A-4", "confirmed"),
        ],
    )
    filter_edges(graph, origins=None, confirmed="any")
    assert [n.ref for n in graph.nodes] == ["A-2"]
    assert [(e.source, e.target) for e in graph.edges] == [("A-1", "A-2")]


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ({"origin": "person", "by": "a person", "confirmation": "explicit"}, "added by a person"),
        (
            {"origin": "agent", "by": "a person", "on_behalf_of": "a person", "confirmation": "explicit"},
            "added by an agent on behalf of a person",
        ),
        (
            {"origin": "llm", "on_behalf_of": "a person", "confirmed_by": "a person", "confirmation": "confirmed"},
            "LLM, started by a person, accepted by a person",
        ),
        (
            {
                "origin": "rule",
                "confirmed_by": "a person",
                "confirmed_on_behalf_of": "a person",
                "confirmation": "agent_confirmed",
            },
            "by a rule, accepted by an agent on behalf of a person",
        ),
    ],
)
def test_a_person_hidden_by_the_directory_reads_naturally(shape, expected):
    assert describe_label(shape) == expected


def test_recorded_label_of_a_hidden_person():
    from specivo.services.link_provenance import HIDDEN_PERSON, recorded_label

    assert recorded_label({"origin": "person", "by": HIDDEN_PERSON, "confirmation": "explicit"}) == "a person"
    shape = {"origin": "agent", "by": HIDDEN_PERSON, "on_behalf_of": HIDDEN_PERSON, "confirmation": "explicit"}
    assert recorded_label(shape) == "an agent on behalf of a person"
    assert note(shape) == "{agent for a person}"


@pytest.mark.parametrize(
    ("confirmed_by", "for_person", "expected"),
    [
        ("priya", None, "Accepted by priya"),
        ("a person", None, "Accepted by a person"),
        ("claude-code", "a person", "Accepted by claude-code on behalf of a person"),
        # The agent's account hidden: "an agent", never "a person" for the one who accepted.
        ("a person", "priya", "Accepted by an agent on behalf of priya"),
        # Both hidden: still told as an agent's accept, not as a person's own.
        ("a person", "a person", "Accepted by an agent on behalf of a person"),
        ("priya", "priya", "Accepted by priya"),  # a person's own key
    ],
)
def test_the_decision_pages_accepted_line(confirmed_by, for_person, expected):
    from specivo.services.decision_pages import accepted

    shape = {"origin": "rule", "confirmation": "agent_confirmed", "confirmed_by": confirmed_by}
    if for_person:
        shape["confirmed_on_behalf_of"] = for_person
    line = accepted(shape)
    assert line is not None and line.text == expected
