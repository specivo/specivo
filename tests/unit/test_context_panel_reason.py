"""The Context panel's reason in words (``context_panel.reason``): what the item is to the root."""

from __future__ import annotations

import pytest

from specivo.services.context_pack_gather import step_of
from specivo.services.context_panel import reason
from specivo.services.entity_link_model import LinkEdge

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("why", "root", "item", "words"),
    [
        # A typed link reads the way it points: the root documents the item, or the item documents the root.
        (["typed_link:documents"], "issue", "wiki_page", "documented by this issue"),
        (["typed_link:documented_by"], "issue", "wiki_page", "documents this issue"),
        (["typed_link:documents"], "wiki_page", "issue", "documented by this page"),
        (["typed_link:documented_by"], "wiki_page", "wiki_page", "documents this page"),
        (["typed_link:implements"], "issue", "wiki_page", "implemented by this issue"),
        (["typed_link:implemented_by"], "wiki_page", "issue", "implements this page"),
        (["typed_link:decided_in"], "issue", "wiki_page", "where this issue was decided"),
        (["typed_link:decides"], "wiki_page", "issue", "decided on this page"),
        (["typed_link:supersedes"], "wiki_page", "wiki_page", "superseded by this page"),
        (["typed_link:superseded_by"], "wiki_page", "wiki_page", "supersedes this page"),
        (["typed_link:see_also"], "issue", "wiki_page", "see also"),
        (["relation:blocked"], "issue", "issue", "blocks this issue"),
        (["relation:blocks"], "issue", "issue", "blocked by this issue"),
        (["relation:precedes"], "issue", "issue", "follows this issue"),
        (["relation:follows"], "issue", "issue", "precedes this issue"),
        (["relation:duplicates"], "issue", "issue", "duplicated by this issue"),
        (["relation:duplicated"], "issue", "issue", "duplicates this issue"),
        (["relation:copied_to"], "issue", "issue", "copy of this issue"),
        (["relation:copied_from"], "issue", "issue", "this issue is a copy of it"),
        (["relation:some_plugin_type"], "issue", "issue", "related issue"),
        (["decided_in"], "issue", "decision", "decided in this issue"),
        (["decided_in"], "wiki_page", "decision", "decided on this page"),
        (["decided_in"], "decision", "issue", "where this decision was decided"),
        (["decision_link:implemented_by"], "issue", "decision", "decision this issue implements"),
        (["decision_link:documented_in"], "wiki_page", "decision", "decision documented on this page"),
        (["decision_link:implemented_by"], "decision", "issue", "implements this decision"),
        (["decision_link:documented_in"], "decision", "wiki_page", "documents this decision"),
        (["supersedes"], "decision", "decision", "superseded by this decision"),
        (["superseded_by"], "decision", "decision", "supersedes this decision"),
        (["parent"], "issue", "issue", "parent issue"),
        (["child"], "issue", "issue", "subtask"),
        (["wiki_link"], "issue", "wiki_page", "linked in the text"),
        (["mentions"], "issue", "concept", "mentioned here"),
        (["similar"], "issue", "wiki_page", "similar content"),
        (["some_future_kind"], "issue", "wiki_page", "linked"),
        (["parent", "typed_link:documented_by"], "issue", "wiki_page", "through the parent issue: documents it"),
        (["parent", "typed_link:implements"], "issue", "wiki_page", "through the parent issue: implemented by it"),
        (
            ["typed_link:documented_by", "typed_link:see_also"],
            "issue",
            "wiki_page",
            "through a linked page or issue: see also",
        ),
        (
            ["decided_in", "decision_link:documented_in"],
            "issue",
            "wiki_page",
            "through a decision: decision documented there",
        ),
        (["decided_in", "parent"], "decision", "issue", "through a linked page or issue: its parent issue"),
        (["assigned_to", "commented"], "issue", "user", "assignee, commented"),
        ([], "issue", "issue", ""),
    ],
)
def test_reason_in_words(why, root, item, words):
    assert reason(why, root_type=root, item_type=item) == words


@pytest.mark.parametrize(
    ("source", "target", "here", "why"),
    [
        ("wiki:ACME/spec", "ACME-1", "ACME-1", "typed_link:documented_by"),  # the page documents the root
        ("ACME-1", "wiki:ACME/spec", "ACME-1", "typed_link:documents"),  # the root documents the page
        ("wiki:ACME/spec", "ACME-1", "wiki:ACME/spec", "typed_link:documents"),
    ],
)
def test_a_typed_link_is_named_as_seen_from_where_the_step_starts(source, target, here, why):
    assert step_of(LinkEdge(source, target, "typed_link", "out", "documents"), here).why == why


def test_supersedes_reads_both_ways():
    edge = LinkEdge("decision:ACME/2", "decision:ACME/1", "supersedes", "out")
    assert step_of(edge, "decision:ACME/2").why == "supersedes"
    assert step_of(edge, "decision:ACME/1").why == "superseded_by"
