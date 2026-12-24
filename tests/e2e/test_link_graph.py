"""E2E: links between issues and wiki pages, as a reader sees them.

- the issue's Relations tab loads "Mentioned in" on first opening;
- a wiki page's "Linked from" block loads when opened;
- the project settings Search tab shows the link graph card with its figures.

No Celery worker runs in the E2E environment, so the stored links are built
with the rebuild command, as an operator would after an import.
"""

import os
import re
import subprocess

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def _rebuild(project_key: str) -> None:
    result = subprocess.run(
        ["uv", "run", "python", "-m", "specivo.cli.rebuild_links", "--project", project_key],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def linked(api_client: httpx.Client) -> dict:
    project = create_project(api_client)
    key = project["key"]
    target = create_issue(api_client, key, "Rotate the signing keys")
    source = create_issue(api_client, key, "Plan the release", description="Implements [[Key Rotation]]")
    resp = api_client.post(
        f"/api/v1/projects/{key}/wiki/",
        json={"title": "Key Rotation", "text": f"Tracked in {target['key']}. See also [[Missing Runbook]]."},
    )
    assert resp.status_code == 201, resp.text
    _rebuild(key)
    return {"key": key, "target": target, "source": source}


def test_issue_relations_tab_lists_mentions(admin_page: Page, linked: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{linked['target']['key']}/")
    mentions = admin_page.locator("#issue-mentions")
    expect(mentions).to_contain_text("Loading")
    admin_page.locator(".activity-tab", has_text="Relations").click()
    expect(mentions.locator(".sp-backlinks-row")).to_have_count(1)
    expect(mentions).to_contain_text("Key Rotation")
    expect(mentions).to_contain_text("Wiki pages")
    tracker.assert_no_errors()


def test_wiki_page_linked_from(admin_page: Page, linked: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{linked['key']}/wiki/key-rotation/")
    # The "Linked from" block, not "Possibly related" (suggested links) beside it.
    block = admin_page.locator(".sp-linked-from", has=admin_page.locator("#wiki-backlinks"))
    expect(block.locator(".sp-backlinks-row")).to_have_count(0)
    block.locator("summary").click()
    expect(block.locator(".sp-backlinks-row")).to_have_count(1)
    expect(block).to_contain_text(linked["source"]["key"])
    tracker.assert_no_errors()


def test_settings_search_tab_shows_the_link_graph(admin_page: Page, linked: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{linked['key']}/settings/")
    admin_page.locator(".filter-tab", has_text="Search").click()
    card = admin_page.get_by_test_id("link-graph-card")
    expect(card).to_be_visible()
    stats = card.get_by_test_id("link-graph-stats")
    expect(stats).to_be_visible()
    # [[Key Rotation]], the issue key, and [[Missing Runbook]] (unresolved).
    expect(stats).to_contain_text("3")
    expect(stats).to_contain_text("[[missing-runbook]]")
    expect(card.get_by_test_id("link-graph-rebuild")).to_be_enabled()
    expect(card).to_contain_text("Last full rebuild")
    # The rebuild command stamped the project.
    expect(card.get_by_test_id("link-graph-rebuilt-at")).to_contain_text("Last rebuilt:")
    tracker.assert_no_errors()


def test_project_graph_draws_and_filters(admin_page: Page, linked: dict) -> None:
    """The project's Graph page draws its links; unticking a kind reloads the graph without it."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{linked['key']}/graph/")
    graph = admin_page.get_by_test_id("project-graph")
    items = graph.get_by_test_id("project-graph-items")
    # Plan the release -> Key Rotation -> the target issue, and the missing runbook.
    expect(items.locator("li")).to_have_count(4)
    expect(graph.locator("[data-graph-canvas] svg")).to_be_visible()
    expect(graph.locator("[data-graph-status]")).to_contain_text("4 items, 3 links")

    graph.locator("label", has_text="Wiki links").locator("input").uncheck()
    # Only the mention of the target issue on the wiki page is left.
    expect(items.locator("li")).to_have_count(2)
    expect(items).to_contain_text(linked["target"]["key"])
    expect(items).not_to_contain_text("Plan the release")

    # A server that does not know suggestions yet ignores the switch.
    graph.get_by_test_id("project-graph-suggestions").check()
    expect(items.locator("li")).to_have_count(2)
    tracker.assert_no_errors()


@pytest.fixture
def related(api_client: httpx.Client, linked: dict) -> dict:
    """The linked project plus a relation a person made over REST, so one link carries a provenance."""
    resp = api_client.post(
        f"/api/v1/issues/{linked['source']['key']}/relations/",
        json={"issue_to_key": linked["target"]["key"], "relation_type": "relates"},
    )
    assert resp.status_code in (200, 201), resp.text
    return linked  # relations are read live: no rebuild needed


def test_project_graph_lists_its_links_with_provenance(admin_page: Page, related: dict) -> None:
    """The "Links in this graph" list shows every edge with its kind, its two ends and who made it, without hovering."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{related['key']}/graph/")
    graph = admin_page.get_by_test_id("project-graph")
    expect(graph.locator("[data-graph-status]")).to_contain_text("4 items, 4 links")
    links = graph.get_by_test_id("project-graph-links")
    expect(links.locator("li")).to_have_count(4)
    expect(graph.locator("[data-graph-link-count]")).to_have_text("(4)")

    graph.locator("summary", has_text="Links in this graph").click()
    expect(links).to_be_visible()
    plan = f"{related['source']['key']} Plan the release"
    rotate = f"{related['target']['key']} Rotate the signing keys"
    relation = links.locator("li", has_text="relation")
    expect(relation).to_have_count(1)
    # A "relates" relation is stored lower id first, so its direction is not fixed here: check both ways.
    # The arrow is hidden from screen readers; they read "from ... to ..." instead.
    hidden = re.compile(rf"^from ({re.escape(plan)} to {re.escape(rotate)}|{re.escape(rotate)} to {re.escape(plan)})$")
    expect(relation.locator(".sp-visually-hidden")).to_have_text(hidden)
    shown = re.compile(rf"^({re.escape(plan)} → {re.escape(rotate)}|{re.escape(rotate)} → {re.escape(plan)})$")
    expect(relation.locator(".sp-graph-link-ends [aria-hidden=true]")).to_have_text(shown)
    # The provenance lines of the edge tooltip, as text in the row.
    expect(relation.locator(".sp-graph-link-meta").first).to_have_text(re.compile(r"^added by (a person|an agent)"))
    expect(links.locator("li", has_text="wiki link")).to_have_count(2)

    # The list holds no controls, so it takes focus itself and scrolls with the keyboard.
    links.focus()
    expect(links).to_be_focused()
    tracker.assert_no_errors()


def test_project_graph_zoom_buttons(admin_page: Page, linked: dict) -> None:
    """The zoom buttons over the chart zoom in and out and reset the view."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{linked['key']}/graph/")
    graph = admin_page.get_by_test_id("project-graph")
    expect(graph.locator("[data-graph-status]")).to_contain_text("4 items, 3 links")
    zoom = graph.get_by_test_id("project-graph-zoom")
    expect(zoom).to_be_visible()

    def drawing() -> str:
        return str(graph.locator("[data-graph-canvas] svg").inner_html())

    admin_page.wait_for_timeout(1500)  # the layout settles
    before = drawing()
    zoom.locator('[data-graph-zoom="in"]').click()
    admin_page.wait_for_timeout(400)
    zoomed_in = drawing()
    assert zoomed_in != before
    zoom.locator('[data-graph-zoom="out"]').click()
    zoom.locator('[data-graph-zoom="out"]').click()
    admin_page.wait_for_timeout(400)
    assert drawing() != zoomed_in
    # Zoomed out, the graph covers a small part of the canvas: dragging its empty corner still moves it.
    box = graph.locator("[data-graph-canvas]").bounding_box()
    assert box is not None
    before_drag = drawing()
    x, y = box["x"] + box["width"] - 120, box["y"] + 40
    admin_page.mouse.move(x, y)
    admin_page.mouse.down()
    admin_page.mouse.move(x - 150, y + 80, steps=8)
    admin_page.mouse.up()
    admin_page.wait_for_timeout(300)
    assert drawing() != before_drag
    zoom.locator('[data-graph-zoom="reset"]').click()
    expect(graph.locator("[data-graph-canvas] svg")).to_be_visible()
    tracker.assert_no_errors()


def test_issue_graph_tab_loads_on_first_opening(admin_page: Page, linked: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{linked['source']['key']}/")
    graph = admin_page.get_by_test_id("issue-graph")
    expect(graph).to_be_hidden()
    assert admin_page.locator('script[src*="link-graph.min"]').count() == 0
    admin_page.get_by_test_id("graph-tab").click()
    expect(graph.locator("[data-graph-canvas] svg")).to_be_visible()
    # Two hops: the wiki page, then the issue it mentions and the missing runbook.
    expect(graph.get_by_test_id("issue-graph-items").locator("li")).to_have_count(4)
    expect(graph.get_by_test_id("issue-graph-items")).to_contain_text("Key Rotation")
    tracker.assert_no_errors()


@pytest.fixture
def decided(api_client: httpx.Client) -> dict:
    """An issue implementing a recorded decision (no text links, so the decision is its only neighbour)."""
    project = create_project(api_client)
    key = project["key"]
    issue = create_issue(api_client, key, "Shorten the session lifetime")
    resp = api_client.post(
        f"/api/v1/projects/{key}/decisions/",
        json={"title": "Expire sessions after one hour", "statement": "Sessions end after one idle hour."},
    )
    assert resp.status_code == 201, resp.text
    resp = api_client.post(
        f"/api/v1/projects/{key}/decisions/1/links/", json={"link_type": "implemented_by", "target": issue["key"]}
    )
    assert resp.status_code == 201, resp.text
    return {"key": key, "issue": issue}


def test_issue_graph_shows_a_decision_with_its_legend_entry(admin_page: Page, decided: dict) -> None:
    """A decision the issue implements is drawn as a decision node, listed with its type, and in the legend."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{decided['issue']['key']}/")
    admin_page.get_by_test_id("graph-tab").click()
    graph = admin_page.get_by_test_id("issue-graph")
    expect(graph.locator("[data-graph-canvas] svg")).to_be_visible()
    items = graph.get_by_test_id("issue-graph-items")
    expect(items.locator("li")).to_have_count(2)
    expect(items).to_contain_text("Expire sessions after one hour")
    expect(items.locator(".sp-graph-item-type--decision")).to_have_count(1)
    expect(graph.locator(".sp-graph-legend .sp-graph-swatch--decision")).to_have_count(1)
    expect(graph.locator(".sp-graph-legend")).to_contain_text("Decision")
    expect(graph.locator("label", has_text="Decisions").locator("input")).to_be_checked()

    # Unticking the decision kinds reloads the graph without it.
    graph.locator("label", has_text="Decisions").locator("input").uncheck()
    expect(items).not_to_contain_text("Expire sessions after one hour")
    tracker.assert_no_errors()


def test_two_decision_links_to_one_issue_are_two_edges(
    admin_page: Page, api_client: httpx.Client, decided: dict
) -> None:
    """Links of different types between the same decision and issue stay apart (keyed by edge id), never doubled.

    The issue graph reads two hops, so each link is met from both of its ends; it is drawn once.
    """
    resp = api_client.post(
        f"/api/v1/projects/{decided['key']}/decisions/1/links/",
        json={"link_type": "relates", "target": decided["issue"]["key"]},
    )
    assert resp.status_code == 201, resp.text
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{decided['issue']['key']}/")
    admin_page.get_by_test_id("graph-tab").click()
    graph = admin_page.get_by_test_id("issue-graph")
    expect(graph.locator("[data-graph-canvas] svg")).to_be_visible()
    expect(graph.get_by_test_id("issue-graph-items").locator("li")).to_have_count(2)
    expect(graph.locator("[data-graph-status]")).to_contain_text("2 items, 2 links")
    tracker.assert_no_errors()


@pytest.fixture
def discussed(api_client: httpx.Client) -> dict:
    """An issue discussed in a meeting (a passage link): the meeting is its only neighbour."""
    project = create_project(api_client)
    key = project["key"]
    issue = create_issue(api_client, key, "Move the export to the hosted service")
    base = f"/api/v1/projects/{key}/meetings/"
    resp = api_client.post(
        base,
        json={"title": "Export review", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok"},
    )
    assert resp.status_code == 201, resp.text
    number = int(resp.json()["number"])
    content = "[00:00:00] Alex Kim: Good morning.\n[00:00:05] Nok Sriwan: We move the export to the hosted service."
    resp = api_client.post(f"{base}{number}/transcript/", json={"content": content, "filename": "review.txt"})
    assert resp.status_code == 201, resp.text
    resp = api_client.post(f"{base}{number}/passage-links/", json={"target": issue["key"], "parts": [{"from": 2}]})
    assert resp.status_code == 201, resp.text
    return {"key": key, "issue": issue}


def test_issue_graph_shows_the_meeting_that_discussed_it(admin_page: Page, discussed: dict) -> None:
    """The meeting is drawn as a meeting node, listed with its type, in the legend, and leaves with its kind."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{discussed['issue']['key']}/")
    admin_page.get_by_test_id("graph-tab").click()
    graph = admin_page.get_by_test_id("issue-graph")
    expect(graph.locator("[data-graph-canvas] svg")).to_be_visible()
    items = graph.get_by_test_id("issue-graph-items")
    expect(items.locator("li")).to_have_count(2)
    expect(items).to_contain_text("Export review")
    expect(items.locator(".sp-graph-item-type--meeting")).to_have_count(1)
    expect(graph.locator(".sp-graph-legend .sp-graph-swatch--meeting")).to_have_count(1)
    expect(graph.locator(".sp-graph-legend")).to_contain_text("Meeting")

    graph.locator("label", has_text="Meetings").locator("input").uncheck()
    expect(items).not_to_contain_text("Export review")
    tracker.assert_no_errors()
