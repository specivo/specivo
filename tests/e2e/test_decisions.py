"""E2E: the decision log, in a project with no AI provider.

- Record a decision from an issue: the form opens with the issue as source, the
  decision's page shows it, and the issue page lists the decision.
- Record a decision from a comment: the source is the comment, with its anchor.
- Link an implementing issue with the autocomplete.
- Supersede a decision by a newer one: both pages say so, and the list's default
  "Current" filter hides the old one; the status filter brings it back.
- No extracted-concept rows appear: the project has no extraction and no model.
- Link a wiki page with the link picker, and supersede by typing the newer number.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.decisions_page import DecisionForm, DecisionList, DecisionPage

pytestmark = [pytest.mark.e2e]


@pytest.fixture
def project(api_client: httpx.Client) -> dict:
    created = create_project(api_client, prefix="DEC")
    key = created["key"]
    created["issues"] = {
        "db": create_issue(api_client, key, "Pick the database for reporting"),
        "migrate": create_issue(api_client, key, "Migrate the reports to PostgreSQL"),
    }
    return created


def _decision(api_client: httpx.Client, key: str, title: str) -> dict:
    resp = api_client.post(f"/api/v1/projects/{key}/decisions/", json={"title": title, "statement": f"{title}."})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_record_from_an_issue_and_link_an_implementing_issue(admin_page: Page, project: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = project["key"]
    issue_key = project["issues"]["db"]["key"]
    admin_page.goto(f"/issue/{issue_key}/")
    admin_page.get_by_test_id("issue-record-decision").click()

    form = DecisionForm(admin_page)
    expect(form.form).to_be_visible()
    expect(form.source).to_have_value(issue_key)
    expect(form.source_note).to_contain_text("Pick the database for reporting")
    form.record("Use PostgreSQL for reporting", "Reports read from **one** PostgreSQL server.")

    decision = DecisionPage(admin_page)
    expect(decision.notice).to_contain_text("Decision recorded")
    expect(decision.title).to_have_text("Use PostgreSQL for reporting")
    expect(decision.source).to_contain_text(issue_key)
    expect(admin_page.get_by_test_id("decision-recorded").first).to_have_attribute("data-recorded-state", "person")
    expect(admin_page.get_by_test_id("decision-recorded").first).not_to_contain_text("not known")
    expect(admin_page.get_by_test_id("decision-statement").locator("strong")).to_have_text("one")

    decision.wait_ready()
    migrate = project["issues"]["migrate"]["key"]
    decision.link_type.select_option("implemented_by")
    decision.pick_suggestion(decision.link_target, "Migrate the rep", migrate)
    expect(decision.link_target).to_have_value(migrate)
    decision.link_add.click()
    expect(decision.links).to_have_count(1)
    expect(decision.links.first).to_contain_text(migrate)
    expect(decision.links.first.get_by_test_id("decision-link-added")).to_contain_text("Added by")

    admin_page.goto(f"/issue/{issue_key}/")
    expect(admin_page.get_by_test_id("item-decision")).to_contain_text("Use PostgreSQL for reporting")
    admin_page.goto(f"/issue/{migrate}/")
    expect(admin_page.get_by_test_id("item-decision")).to_contain_text("Use PostgreSQL for reporting")
    tracker.assert_no_errors()


def test_record_from_a_comment_keeps_the_comment_as_source(
    admin_page: Page, api_client: httpx.Client, project: dict
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    issue_key = project["issues"]["db"]["key"]
    resp = api_client.post(f"/api/v1/issues/{issue_key}/journals/", json={"notes": "We agreed: weekly reports only."})
    assert resp.status_code in (200, 201), resp.text
    admin_page.goto(f"/issue/{issue_key}/")
    admin_page.get_by_test_id("comment-record-decision").first.click()

    form = DecisionForm(admin_page)
    expect(form.source).to_have_value(f"{issue_key}#1")
    expect(form.source_note).to_contain_text("A comment on")
    form.record("Weekly reports only", "Reports run once a week.")

    decision = DecisionPage(admin_page)
    expect(decision.source).to_contain_text(f"{issue_key}#1")
    href = decision.source.get_by_role("link").get_attribute("href") or ""
    assert "#journal-" in href
    decision.source.get_by_role("link").click()
    admin_page.wait_for_url(f"**/issue/{issue_key}/**")
    tracker.assert_no_errors()


def test_supersede_and_filter_the_list(admin_page: Page, api_client: httpx.Client, project: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = project["key"]
    old = _decision(api_client, key, "Use MySQL for reporting")
    new = _decision(api_client, key, "Use PostgreSQL for reporting")

    decision = DecisionPage(admin_page)
    decision.open(key, old["number"])
    decision.wait_ready()
    decision.supersede_toggle.click()
    decision.pick_suggestion(decision.supersede_by, "Postgre", "Use PostgreSQL for reporting")
    decision.supersede_submit.click()
    expect(decision.notice).to_contain_text("superseded")
    expect(decision.superseded_by).to_contain_text("Use PostgreSQL for reporting")
    expect(decision.status).to_have_text("Superseded")

    decision.open(key, new["number"])
    expect(decision.supersedes).to_contain_text("Use MySQL for reporting")

    listing = DecisionList(admin_page)
    listing.open(key)
    expect(listing.rows).to_have_count(1)
    expect(listing.row(new["number"])).to_be_visible()
    expect(admin_page.get_by_test_id("decision-candidate")).to_have_count(0)
    listing.status.select_option("all")
    listing.filter.click()
    expect(listing.rows).to_have_count(2)
    expect(listing.row(old["number"])).to_contain_text("Superseded by")
    listing.search.fill("MySQL")
    listing.filter.click()
    expect(listing.rows).to_have_count(1)
    expect(listing.row(old["number"])).to_be_visible()
    tracker.assert_no_errors()


def test_link_a_wiki_page_and_supersede_by_number(admin_page: Page, api_client: httpx.Client, project: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = project["key"]
    resp = api_client.post(f"/api/v1/projects/{key}/wiki/", json={"title": "Reporting runbook", "text": "Steps."})
    assert resp.status_code == 201, resp.text
    old = _decision(api_client, key, "Keep reports for a year")
    new = _decision(api_client, key, "Keep reports for two years")

    decision = DecisionPage(admin_page)
    decision.open(key, old["number"])
    decision.wait_ready()
    decision.link_type.select_option("documented_in")
    decision.pick_suggestion(decision.link_target, "runbook", "Reporting runbook")
    expect(decision.link_target).to_have_value(f"wiki:{key}/reporting-runbook")
    decision.link_add.click()
    expect(decision.links).to_have_count(1)
    expect(decision.links.first).to_contain_text(f"wiki:{key}/reporting-runbook")

    decision.supersede_toggle.click()
    decision.supersede_by.click()
    admin_page.keyboard.type(str(new["number"]), delay=30)
    options = admin_page.locator("#sp-issue-sp-decision-by-list").get_by_role("option")
    expect(options.first).to_contain_text(f"#{new['number']} Keep reports for two years")
    # The decision itself is not offered: it cannot supersede itself.
    expect(options.filter(has_text="Keep reports for a year")).to_have_count(0)
    options.first.click()
    decision.supersede_submit.click()
    expect(decision.superseded_by).to_contain_text("Keep reports for two years")
    tracker.assert_no_errors()
