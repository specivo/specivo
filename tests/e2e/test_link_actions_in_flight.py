"""E2E: a double press on a link decision sends one request.

Accept and Dismiss on a suggested link ("Possibly related") and Confirm and Reject
on an unconfirmed concept (the Links block) post with htmx and swap the block. The
buttons are disabled while the request runs, so a second press, or a double click,
does not post the decision again. htmx alone would queue a second submit of the
same form behind the first and replay it when the first fails; the disabled
buttons are what keeps it from being sent at all. The request is held by the test
until it has checked the buttons, then let through, and every POST is counted to
the end, after the swap.

The suggestion and the concept mention are written straight in the database, the
way a suggestion sweep and an extraction run store them: the browser suite has no
model and no Celery worker.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Locator, Page, Request, Route, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker, db_value, open_relations_tab, settle_after

pytestmark = [pytest.mark.e2e]


class HeldPosts:
    """Counts the POSTs to one partial; holds them until ``release()``, then lets them through."""

    def __init__(self, page: Page, path: str) -> None:
        self.page = page
        self.pattern = f"**{path}"
        self.posts: list[Request] = []
        self.held: list[Route] = []
        self.released = False
        page.route(self.pattern, self._hold)

    def _hold(self, route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        self.posts.append(route.request)
        if self.released:
            route.continue_()
        else:
            self.held.append(route)

    def release(self) -> None:
        self.released = True
        for route in self.held:
            route.continue_()
        self.held.clear()

    def stop(self) -> None:
        self.page.unroute(self.pattern)


def _htmx_idle(page: Page) -> None:
    """Wait until htmx has settled the last swap, so the swapped-in forms are wired up."""
    page.wait_for_function(
        "() => !document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling, .htmx-added')"
    )


def _double_press(page: Page, button: Locator, *others: Locator, path: str) -> HeldPosts:
    """Double-click *button* with its request held; check it and *others* are disabled meanwhile."""
    _htmx_idle(page)
    posts = HeldPosts(page, path)
    button.dblclick()
    # The two waits are windows for a request that must not start, not synchronisation.
    page.wait_for_timeout(300)
    assert len(posts.posts) == 1, [r.post_data for r in posts.posts]
    expect(button).to_be_disabled()
    for other in others:
        expect(other).to_be_disabled()
    button.click(force=True)  # a third press while it runs: ignored too
    page.wait_for_timeout(300)
    assert len(posts.posts) == 1, [r.post_data for r in posts.posts]
    posts.release()
    _htmx_idle(page)
    page.wait_for_timeout(300)
    assert len(posts.posts) == 1, [r.post_data for r in posts.posts]  # nothing replayed after the swap
    posts.stop()
    return posts


@pytest.fixture
def mentioned(api_client: httpx.Client) -> dict:
    """An issue with one unconfirmed concept mention."""
    project = create_project(api_client, prefix="LAF")
    issue = create_issue(api_client, project["key"], "Reconcile the ledger")
    db_value(
        "UPDATE projects SET settings = coalesce(settings, '{}'::jsonb) || '{\"concept_extraction\": true}'::jsonb"
        " WHERE id = $1 RETURNING id",
        project["id"],
    )
    concept_id = db_value(
        "INSERT INTO entity_concepts (project_id, name, normalized, kind) VALUES ($1, 'Ledger', 'ledger', 'feature') "
        "RETURNING id",
        project["id"],
    )
    db_value(
        "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end, confidence, origin,"
        " origin_detail, created_autonomous) VALUES ($1, $2, 'ledger', 14, 20, 0.9, 'llm', 'small-model', true)"
        " RETURNING id",
        concept_id,
        issue["id"],
    )
    return issue


@pytest.fixture
def suggested(api_client: httpx.Client) -> tuple[dict, dict]:
    """Two issues of one project with an open keyword suggestion between them."""
    project = create_project(api_client, prefix="LAS")
    root = create_issue(api_client, project["key"], "Rotate the signing keys")
    other = create_issue(api_client, project["key"], "Signing key rotation schedule")
    db_value(
        "INSERT INTO entity_suggestions (project_id, target_project_id, method, source_issue_id, target_issue_id,"
        " score, status) VALUES ($1, $1, 'keyword', $2, $3, 0.8, 'suggested') RETURNING id",
        project["id"],
        root["id"],
        other["id"],
    )
    return root, other


def test_double_click_on_confirm_sends_one_request(admin_page: Page, mentioned: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    row = open_relations_tab(admin_page, mentioned["key"]).locator(".sp-backlinks-row", has_text="Ledger")
    confirm, reject = row.get_by_test_id("link-confirm"), row.get_by_test_id("link-reject")
    expect(confirm).to_be_enabled()

    _double_press(admin_page, confirm, reject, path="/partials/links/review/")

    row = admin_page.locator("#issue-mentions .sp-backlinks-row", has_text="Ledger")
    expect(row.get_by_test_id("link-origin")).to_contain_text("accepted by e2e_admin")
    # After the confirm only Reject is left; its form still disables it while it runs.
    _double_press(admin_page, row.get_by_test_id("link-reject"), path="/partials/links/review/")
    expect(admin_page.locator("#issue-mentions")).to_contain_text("Rejected")
    tracker.assert_no_errors()


def test_double_click_on_accept_sends_one_request(admin_page: Page, suggested: tuple[dict, dict]) -> None:
    root, other = suggested
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{root['key']}/")
    settle_after(admin_page, "issue-suggestions", admin_page.locator(".activity-tab", has_text="Relations").click)
    row = admin_page.locator("#issue-suggestions .sp-suggestions-row", has_text=other["key"])
    accept = row.get_by_role("button", name="Accept")
    dismiss = row.get_by_role("button", name="Dismiss")
    expect(accept).to_be_enabled()

    posts = _double_press(admin_page, accept, dismiss, path="/partials/link-suggestions/")

    assert "op=accept" in (posts.posts[0].post_data or "")
    expect(admin_page.locator("#issue-suggestions .sp-suggestions-row", has_text=other["key"])).to_have_count(0)
    links = db_value(
        "SELECT count(*) FROM issue_relations WHERE (issue_from_id = $1 AND issue_to_id = $2)"
        " OR (issue_from_id = $2 AND issue_to_id = $1)",
        root["id"],
        other["id"],
    )
    assert links == 1
    tracker.assert_no_errors()
