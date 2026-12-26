"""What of a GitHub issue is kept, and how: parsing, safe text, links, logins, and the retry rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from specivo.core.exceptions import AppError
from specivo.hooks.providers import get_provider
from specivo.services import repository_delivery_retry as retry
from specivo.services.issue_mirror import interim
from specivo.services.issue_mirror import text as mirror_text
from specivo.services.markdown_budget import MAX_MARKDOWN_CHARS
from specivo.services.mention_service import MentionService
from specivo.services.mention_text import (
    ZERO_WIDTH_SPACE,
    neutralise_mentions,
    neutralise_quoted_mentions,
    strip_format_characters,
)
from tests.fixtures.forge_hooks import issues_payload

pytestmark = pytest.mark.unit

HOST = "forge.example.com"
REPO = "example-org/widgets"


def _event(**changes):
    event = get_provider("github").parse_issue(issues_payload(**changes))
    assert event is not None
    return event


class TestParse:
    def test_the_fixture_reads_as_an_opened_issue(self):
        event = _event()
        assert (event.action, event.number, event.external_id, event.reporter_login) == (
            "opened",
            8,
            "2861440153",
            "casey-example",
        )
        assert (event.repo_full_name, event.repo_id, event.repo_private) == (REPO, "186853002", False)

    def test_optional_fields_may_be_missing(self):
        payload = issues_payload(body=None)
        for key in ("user", "author_association", "updated_at", "html_url", "state", "title"):
            payload["issue"].pop(key, None)
        payload["repository"].pop("private")
        event = get_provider("github").parse_issue(payload)
        assert event is not None
        assert (event.title, event.body, event.reporter_login, event.repo_private) == ("", "", None, None)

    def test_a_pull_request_or_a_shapeless_body_is_not_an_issue(self):
        payload = issues_payload()
        payload["issue"]["pull_request"] = {"url": "https://forge.example.com/pr/1"}
        assert get_provider("github").parse_issue(payload) is None
        assert get_provider("github").parse_issue({"action": "opened"}) is None
        assert get_provider("github").parse_issue({"issue": {"id": 1, "number": 2}}) is None

    @pytest.mark.parametrize("provider", ["gitlab", "gitea", "forgejo"])
    def test_other_providers_do_not_mirror(self, provider):
        assert get_provider(provider).parse_issue(issues_payload()) is None

    def test_github_names_issue_events_an_issue_kind(self):
        assert get_provider("github").event_kind("issues") == "issue"
        assert get_provider("gitea").event_kind("issues") is None


class TestText:
    def test_mentions_in_title_and_body_are_neutralised(self):
        event = _event(title="Ping @ghm_bob and @here", body="cc @ghm_alice\n\n```py\n@decorator\n```")
        subject = mirror_text.subject(event, "github")
        body = mirror_text.description(event, "https://x", "github") or ""
        assert MentionService().parse_mentions(subject) == []
        assert MentionService().parse_mentions(body) == []
        assert f"@{ZERO_WIDTH_SPACE}ghm_bob" in subject

    def test_a_blank_title_has_a_fallback(self):
        assert mirror_text.subject(_event(title=" \t\n"), "github") == "GitHub issue #8"

    def test_the_subject_is_cut_at_256(self):
        assert len(mirror_text.subject(_event(title="x" * 1000), "github")) == 256

    def test_non_latin_text_and_images_are_kept(self):
        event = _event(title="ปุ่มเข้าสู่ระบบหายไป", body="ภาพหน้าจอ ![shot](https://forge.example.com/a.png)")
        assert mirror_text.subject(event, "github") == "ปุ่มเข้าสู่ระบบหายไป"
        assert "![shot](https://forge.example.com/a.png)" in (mirror_text.description(event, "u", "github") or "")

    def test_an_empty_body_has_no_description(self):
        assert mirror_text.description(_event(body="  \n"), "u", "github") is None

    def test_a_long_body_is_cut_with_a_note_and_the_link(self):
        text = mirror_text.description(_event(body="y" * (MAX_MARKDOWN_CHARS + 50)), "https://link", "github") or ""
        assert len(text) == MAX_MARKDOWN_CHARS
        assert text.endswith("the whole issue is on GitHub: https://link*")

    def test_links_are_built_from_the_host(self):
        facts = mirror_text.facts(_event(html_url="https://attacker.example.net/x"), HOST, REPO)
        assert facts.url == "https://forge.example.com/example-org/widgets/issues/8"
        assert facts.url_differed is True
        assert mirror_text.facts(_event(), HOST, REPO).url_differed is False
        assert mirror_text.profile_url(HOST, "casey-example") == "https://forge.example.com/casey-example"

    @pytest.mark.parametrize(
        ("login", "kept"),
        [
            ("casey-example", "casey-example"),
            ("dependabot[bot]", "dependabot"),
            ("../../evil", "unknown"),
            ("a" * 40, "unknown"),
            ("", "unknown"),
            ("name with space", "unknown"),
        ],
    )
    def test_logins_are_checked(self, login, kept):
        assert mirror_text.safe_login(login) == kept
        expected = None if kept == "unknown" else f"https://{HOST}/{kept}"
        assert mirror_text.profile_url(HOST, kept) == expected

    def test_the_host_comes_from_the_repository_url(self):
        assert mirror_text.mirror_host("github", "https://GitHub.com/example-org/widgets") == "github.com"


class TestMentionText:
    def test_neutralising_is_idempotent(self):
        once = neutralise_mentions("@a @b")
        assert neutralise_mentions(once) == once

    def test_only_quote_lines_are_neutralised(self):
        text = neutralise_quoted_mentions("@alice please look\n> @bob wrote this")
        assert MentionService().parse_mentions(text) == ["alice"]

    def test_format_characters_are_stripped(self):
        assert strip_format_characters(f"@{ZERO_WIDTH_SPACE}bob⁦x⁩") == "@bobx"
        assert strip_format_characters("plain") == "plain"


class TestRetryRules:
    def test_backoff_steps(self):
        assert [retry.backoff_seconds(n) for n in range(6)] == [60, 300, 900, 3600, 3600, 3600]

    def test_classification(self):
        class _LockedError(Exception):
            sqlstate = "55P03"

        class _SyntaxError(Exception):
            sqlstate = "42601"

        assert retry.classify(OperationalError("s", {}, _LockedError())) == retry.TEMPORARY
        assert retry.classify(OperationalError("s", {}, _SyntaxError())) == retry.PERMANENT
        assert retry.classify(ConnectionError()) == retry.TEMPORARY
        assert retry.classify(IntegrityError("s", {}, Exception())) == retry.PERMANENT
        assert retry.classify(AppError(code="x", message="y")) == retry.PERMANENT
        assert retry.classify(RuntimeError()) == retry.PERMANENT

    def test_a_temporary_failure_waits_until_the_fifth_try(self):
        exc = ConnectionError()
        assert retry.failure_outcome(exc, 0).status == "accepted"
        assert retry.failure_outcome(exc, 3).status == "accepted"
        last = retry.failure_outcome(exc, 4)
        assert (last.status, last.reason) == ("failed", "attempts_exhausted")

    def test_a_row_not_due_is_left_to_its_own_attempt(self):
        class _Row:
            attempts = 2
            next_attempt_at = datetime(2026, 12, 26, 12, tzinfo=UTC)

        now = _Row.next_attempt_at - timedelta(minutes=1)
        assert retry.is_due(_Row(), 2, now) is True
        assert retry.is_due(_Row(), 1, now) is False
        assert retry.is_due(_Row(), 1, _Row.next_attempt_at) is True


class TestInterim:
    def test_a_private_repository_into_a_public_project_is_forced_private(self):
        assert interim.forced_private(repository_private=True, project_public=True) is True
        assert interim.forced_private(repository_private=True, project_public=False) is False
        assert interim.forced_private(repository_private=None, project_public=True) is False
