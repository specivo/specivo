"""Reading an ``issue_comment`` payload, what of it is stored, and the text Specivo keeps."""

from __future__ import annotations

import pytest

from specivo.hooks.providers import get_provider
from specivo.services.issue_mirror import text as mirror_text
from specivo.services.issue_mirror.budget import COMMENTS, ISSUES, budget_of
from specivo.services.issue_mirror.intake import mirror_budget
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS
from specivo.services.repository_delivery_intake import prune_payload
from tests.fixtures.forge_hooks import comment_payload, issues_payload

pytestmark = pytest.mark.unit

GITHUB = get_provider("github")
URL = "https://forge.example.com/acme/widgets/issues/8#issuecomment-11"


def _parse(**changes):
    event = GITHUB.parse_issue_comment(comment_payload(**changes))
    assert event is not None
    return event


def _text(**changes) -> str:
    event = _parse(**changes)
    return mirror_text.comment(event, event.body, URL, "github")


class TestParse:
    def test_the_comment_and_its_issue(self):
        event = _parse(action="edited", text="Now", text_before="Before", issue_id=5, number=8)
        assert (event.action, event.external_id, event.body, event.body_from) == ("edited", "11", "Now", "Before")
        assert (event.issue.external_id, event.issue.number, event.author_login) == ("5", 8, "robin-example")

    @pytest.mark.parametrize("comment_id", [None, "x", True, -1, 0, 10**70])
    def test_a_comment_needs_an_id(self, comment_id):
        assert GITHUB.parse_issue_comment(comment_payload(comment_id=comment_id)) is None

    def test_a_comment_on_a_pull_request_is_none(self):
        payload = comment_payload()
        payload["issue"]["pull_request"] = {"url": "https://forge.example.com/pulls/8"}
        assert GITHUB.parse_issue_comment(payload) is None

    def test_a_body_sent_under_the_other_event_name_is_refused(self):
        # The signature covers the body, not the name of the event.
        assert GITHUB.parse_issue(comment_payload(action="deleted")) is None
        assert GITHUB.parse_issue({**issues_payload(), "comment": None}) is None
        assert GITHUB.parse_issue_comment(issues_payload(action="deleted")) is None

    @pytest.mark.parametrize("provider", ["gitlab", "gitea", "forgejo"])
    def test_other_forges_have_none(self, provider):
        assert get_provider(provider).parse_issue_comment(comment_payload()) is None
        assert get_provider(provider).event_kind("issue_comment") is None


class TestStoredPayload:
    def test_only_a_comment_delivery_keeps_the_comment(self):
        assert "comment" not in prune_payload(comment_payload())
        assert "comment" not in prune_payload(comment_payload(), issue_text=False)

    def test_a_comment_delivery_keeps_no_text_of_the_issue(self):
        stored = prune_payload(comment_payload(title="Secret title", body="Secret body"), comment_text=True)
        assert "Secret" not in str(stored)
        assert GITHUB.parse_issue_comment(stored) is not None


class TestText:
    def test_the_first_line_names_the_author_and_links_there(self):
        assert _text(text="Hello") == f"**robin-example** wrote [on GitHub]({URL}):\n\nHello"

    @pytest.mark.parametrize("login", ["a b", "x](https://evil.example)", "**x**", "@all", ""])
    def test_an_odd_login_is_not_shown(self, login):
        assert _text(author=login).startswith("**Someone** wrote [on GitHub]")

    def test_a_bot_is_shown_without_its_suffix(self):
        assert _text(author="helper[bot]", author_type="Bot").startswith("**helper** wrote")

    def test_mentions_are_neutralised(self):
        from specivo.services.mention_service import MentionService

        assert MentionService().parse_mentions(_text(text="@admin and @here, look")) == []

    def test_an_empty_comment_keeps_the_first_line(self):
        assert _text(text=None) == f"**robin-example** wrote [on GitHub]({URL}):"

    def test_a_long_comment_is_cut_with_a_note(self):
        text = _text(text="x" * (MAX_MARKDOWN_CHARS + 5))
        assert len(text) == MAX_MARKDOWN_CHARS
        assert text.endswith(f"the whole comment is on GitHub: {URL}*")


def test_each_kind_of_delivery_spends_its_own_budget():
    buckets = {
        mirror_budget(kind, {"action": action})
        for kind, action in (
            ("issue", "opened"),
            ("issue", "edited"),
            ("issue_comment", "created"),
            ("issue_comment", "deleted"),
        )
    }
    assert len(buckets) == 4
    assert mirror_budget("issue_comment", {"action": "edited"}) == mirror_budget("issue_comment", {"action": "created"})
    assert (budget_of("issues"), budget_of("issue_comment")) == (ISSUES, COMMENTS)
