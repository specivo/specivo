"""The Context panel's reason in words (``context_panel.reason``): what the item is to the root."""

from __future__ import annotations

import pytest

from specivo.services.context_panel import reason

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("why", "root", "item", "words"),
    [
        (["typed_link:documents"], "issue", "wiki_page", "documents this issue"),
        (["typed_link:documents"], "wiki_page", "issue", "documented on this page"),
        (["typed_link:documents"], "wiki_page", "wiki_page", "documentation link"),
        (["typed_link:implements"], "wiki_page", "issue", "implements this page"),
        (["typed_link:implements"], "issue", "wiki_page", "implemented by this issue"),
        (["relation:blocked"], "issue", "issue", "blocks this issue"),
        (["relation:blocks"], "issue", "issue", "blocked by this issue"),
        (["relation:follows"], "issue", "issue", "precedes this issue"),
        (["relation:some_plugin_type"], "issue", "issue", "related issue"),
        (["decided_in"], "issue", "decision", "decided in this issue"),
        (["decided_in"], "wiki_page", "decision", "decided on this page"),
        (["decision_link:implemented_by"], "issue", "decision", "decision this issue implements"),
        (["decision_link:documented_in"], "wiki_page", "decision", "decision documented on this page"),
        (["parent"], "issue", "issue", "parent issue"),
        (["child"], "issue", "issue", "subtask"),
        (["wiki_link"], "issue", "wiki_page", "linked in the text"),
        (["mentions"], "issue", "concept", "mentioned here"),
        (["similar"], "issue", "wiki_page", "similar content"),
        (["parent", "typed_link:documents"], "issue", "wiki_page", "through the parent issue: documents"),
        (["decided_in", "decision_link:documented_in"], "issue", "wiki_page", "through a decision: documented in"),
        (["assigned_to", "commented"], "issue", "user", "assignee, commented"),
        ([], "issue", "issue", ""),
    ],
)
def test_reason_in_words(why, root, item, words):
    assert reason(why, root_type=root, item_type=item) == words
