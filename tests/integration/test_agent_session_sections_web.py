"""The paged, filterable sections of an agent session page: Issues, Subagents, "On the agent's machine", AI usage.

- each section pages (20 a page) on the page and in place through its partial, with its own parameters;
- the issue filter narrows each section to one issue of the session;
- the filter's suggestions are the session's issues the reader may see, and nothing else;
- a hidden issue appears neither in a table nor in the suggestions, and filtering by its key matches nothing;
- counts, totals and the activity numbers do not change with the page or the filter;
- a partial loaded by htmx pushes the page URL with its new state, keeping the other sections'.
"""

from __future__ import annotations

import re

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.agent_tree_world import Built, TreeWorld, build_tree_world, client_session, thread_id

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Public issues the session works on (one subagent each), plus the private one.
WORKED = 25


@pytest_asyncio.fixture
async def tw(db_session: AsyncSession):
    clear_role_cache(db_session)
    # Issues 0..24 are worked on, 25 and 26 are not, 27 (the last) is private.
    yield await build_tree_world(db_session, "ASS", issues=28)
    clear_role_cache(db_session)


@pytest_asyncio.fixture
async def built(db_session: AsyncSession, tw: TreeWorld) -> Built:
    """A session with one subagent on each of the 25 public issues and one on the private issue."""
    subagents = [(thread_id(n), tw.issues[n]) for n in range(WORKED)] + [(thread_id(99), tw.secret)]
    return await client_session(db_session, tw, "ass-main", main_issues=[tw.issues[0]], subagents=subagents)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _get(client: AsyncClient, url: str, user: User, **params: str) -> str:
    resp = await client.get(url, params=params, cookies=_cookie(user))
    assert resp.status_code == 200, resp.text
    return resp.text


def _url(tw: TreeWorld, built: Built) -> str:
    return f"/projects/{tw.p.key}/agent-sessions/{built.main.id}/"


def _section(html: str, start: str, end: str) -> str:
    i = html.index(start)
    j = html.index(end, i)
    return html[i:j]


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


async def test_issues_page_on_the_page_and_in_place(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    html = await _get(client, url, tw.lead)
    assert html.count('data-testid="as-issue-row"') == 20
    issues = _section(html, 'data-testid="as-issues"', 'id="as-subagents"')
    assert 'data-testid="as-issues-pager"' in issues and "1–20 of 25" in issues
    assert f'href="{url}?issues_page=2"' in issues
    assert f'hx-get="{url}issues/?issues_page=2"' in issues
    # The private issue is not a row for the lead.
    assert tw.secret.display_key not in html and tw.secret.subject not in html

    second = await _get(client, url, tw.lead, issues_page="2")
    assert second.count('data-testid="as-issue-row"') == 5
    partial = await _get(client, f"{url}issues/", tw.lead, issues_page="2")
    assert partial.lstrip().startswith('<div class="sp-as-section" data-testid="as-issues"')
    assert partial.count('data-testid="as-issue-row"') == 5 and "21–25 of 25" in partial
    everything = await _get(client, f"{url}issues/", tw.lead, issues_per_page="50")
    assert everything.count('data-testid="as-issue-row"') == 25
    # The manager sees the private issue too.
    manager = await _get(client, f"{url}issues/", tw.manager, issues_per_page="50")
    assert manager.count('data-testid="as-issue-row"') == 26 and tw.secret.display_key in manager


async def test_issues_filter_narrows_to_one_row(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    key = tw.issues[7].display_key
    html = await _get(client, url, tw.lead, issues_issue=key)
    rows = re.findall(r'data-testid="as-issue-row" data-issue-id="(\d+)"', html)
    assert rows == [str(tw.issues[7].id)]
    assert 'data-testid="as-issues-filter-chip"' in html and tw.issues[7].subject in html
    assert 'data-testid="as-issues-pager"' not in html
    # The filter's clear link goes back to the whole list.
    assert f'hx-get="{url}issues/"' in html
    partial = await _get(client, f"{url}issues/", tw.lead, issues_issue=key.lower())
    assert partial.count('data-testid="as-issue-row"') == 1


async def test_issues_filter_by_a_hidden_or_foreign_issue_matches_nothing(
    client: AsyncClient, tw: TreeWorld, built: Built
) -> None:
    url = _url(tw, built)
    for key in (tw.secret.display_key, tw.issues[26].display_key, tw.q_issue.display_key, "NOPE-1"):
        html = await _get(client, f"{url}issues/", tw.lead, issues_issue=key)
        assert 'data-testid="as-issue-row"' not in html, key
        assert 'data-testid="as-issues-no-match"' in html
    html = await _get(client, url, tw.lead, issues_issue=tw.secret.display_key)
    assert tw.secret.subject not in html
    assert 'data-testid="as-issue-row"' not in _section(html, 'data-testid="as-issues"', 'id="as-subagents"')


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------


async def test_suggestions_are_the_sessions_visible_issues_only(
    client: AsyncClient, tw: TreeWorld, built: Built
) -> None:
    url = f"{_url(tw, built)}issues/search/"
    resp = await client.get(url, params={"limit": "50"}, cookies=_cookie(tw.lead))
    assert resp.status_code == 200
    keys = [item["key"] for item in resp.json()]
    assert sorted(keys) == sorted(i.display_key for i in tw.issues[:WORKED])
    assert tw.secret.display_key not in resp.text and tw.secret.subject not in resp.text
    # Issues of the project the session never worked on, and other projects', are never suggested.
    assert tw.issues[26].display_key not in keys and tw.q_issue.display_key not in keys

    found = (await client.get(url, params={"q": "otter 13"}, cookies=_cookie(tw.lead))).json()
    assert found == [{"key": tw.issues[13].display_key, "subject": tw.issues[13].subject}]
    nothing = (await client.get(url, params={"q": tw.secret.subject}, cookies=_cookie(tw.lead))).json()
    assert nothing == []
    paged = (await client.get(url, params={"limit": "10", "offset": "20"}, cookies=_cookie(tw.lead))).json()
    assert len(paged) == 5

    manager = (await client.get(url, params={"q": tw.secret.subject}, cookies=_cookie(tw.manager))).json()
    assert [item["key"] for item in manager] == [tw.secret.display_key]


async def test_suggestions_need_manage_project(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = f"{_url(tw, built)}issues/search/"
    assert (await client.get(url, cookies=_cookie(tw.member))).status_code == 403
    for section in ("issues/", "subagents/", "activity/", "usage/"):
        assert (await client.get(f"{_url(tw, built)}{section}", cookies=_cookie(tw.member))).status_code == 403


# ---------------------------------------------------------------------------
# Subagents
# ---------------------------------------------------------------------------


async def test_subagents_page_and_filter(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    html = await _get(client, url, tw.lead)
    # The lead sees the 25 subagents on public issues; the heading counts them all.
    assert "Subagents (25)" in html
    section = _section(html, 'data-testid="as-subagents-section"', 'id="agent-activity-')
    assert section.count('data-testid="as-subagent-row"') == 20
    assert "1–20 of 25" in section and f'hx-get="{url}subagents/?subagents_page=2"' in section

    partial = await _get(client, f"{url}subagents/", tw.lead, subagents_page="2")
    assert partial.lstrip().startswith('<div class="sp-as-section" data-testid="as-subagents-section"')
    assert partial.count('data-testid="as-subagent-row"') == 5

    key = tw.issues[3].display_key
    one = await _get(client, url, tw.lead, subagents_issue=key)
    assert "Subagents (25)" in one
    rows = re.findall(r'data-testid="as-subagent-row" data-session-id="(\d+)"', one)
    assert rows == [str(built.subagents[thread_id(3)].id)]
    hidden = await _get(client, f"{url}subagents/", tw.lead, subagents_issue=tw.secret.display_key)
    assert 'data-testid="as-subagent-row"' not in hidden
    assert 'data-testid="as-subagents-no-match"' in hidden
    assert tw.secret.subject not in hidden
    # The manager's filter by the private issue finds its subagent.
    manager = await _get(client, f"{url}subagents/", tw.manager, subagents_issue=tw.secret.display_key)
    assert re.findall(r'data-testid="as-subagent-row" data-session-id="(\d+)"', manager) == [
        str(built.subagents[thread_id(99)].id)
    ]


# ---------------------------------------------------------------------------
# On the agent's machine
# ---------------------------------------------------------------------------


async def test_activity_threads_page_and_totals_stay(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    html = await _get(client, url, tw.manager)
    activity = html[html.index('data-testid="as-activity"') :]
    # The main thread and 26 subagents: 20 a page.
    assert activity.count('data-testid="activity-thread"') == 20
    assert 'data-testid="activity-threads-pager"' in activity and "1–20 of 27" in activity
    totals = re.search(r'data-testid="activity-totals">.*?</ul>', activity, re.S).group(0)

    partial = await _get(client, f"{url}activity/", tw.manager, act_threads_page="2")
    assert partial.lstrip().startswith('<section class="sp-agent-source sp-agent-activity"')
    assert partial.count('data-testid="activity-thread"') == 7 and "21–27 of 27" in partial
    assert re.search(r'data-testid="activity-totals">.*?</ul>', partial, re.S).group(0) == totals

    full = await _get(client, url, tw.manager, act_threads_page="2")
    assert full[full.index('data-testid="as-activity"') :].count('data-testid="activity-thread"') == 7


async def test_activity_by_issue_pages_and_filters(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    html = await _get(client, url, tw.lead)
    activity = html[html.index('data-testid="as-activity"') :]
    by_issue = activity[activity.index('data-testid="activity-by-issue"') :]
    assert by_issue.count('data-testid="activity-issue"') == 20
    assert "1–20 of 25" in by_issue
    assert 'data-testid="activity-by-issue-filter"' in by_issue
    totals = re.search(r'data-testid="activity-totals">.*?</ul>', activity, re.S).group(0)

    key = tw.issues[5].display_key
    one = await _get(client, f"{url}activity/", tw.lead, act_by_issue=key)
    rows = one[one.index('data-testid="activity-by-issue"') :]
    assert rows.count('data-testid="activity-issue"') == 1 and f">{key}</a>" in rows
    assert re.search(r'data-testid="activity-totals">.*?</ul>', one, re.S).group(0) == totals
    page_two = await _get(client, f"{url}activity/", tw.lead, act_by_page="2")
    assert page_two[page_two.index('data-testid="activity-by-issue"') :].count('data-testid="activity-issue"') == 5

    for hidden in (tw.secret.display_key, tw.issues[26].display_key):
        none = await _get(client, f"{url}activity/", tw.lead, act_by_issue=hidden)
        assert 'data-testid="activity-by-issue-no-match"' in none
        assert 'data-testid="activity-issue" data-kind="issue"' not in none
        assert tw.secret.subject not in none


async def test_activity_lists_show_more_in_place(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    html = await _get(client, url, tw.manager, act_spans="20")
    activity = html[html.index('data-testid="as-activity"') :]
    # 27 spans (one per thread row): 20 listed, "Show more" loads the next 20.
    assert "Show more (20 of 27 shown)" in activity
    assert f'hx-get="{url}activity/?act_spans=40"' in activity
    more = await _get(client, f"{url}activity/", tw.manager, act_spans="40")
    assert 'data-testid="activity-spans" open' in more
    assert 'data-testid="activity-spans-more"' not in more


# ---------------------------------------------------------------------------
# AI usage
# ---------------------------------------------------------------------------


async def test_usage_filter_by_issue(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    html = await _get(client, url, tw.manager)
    usage = html[html.index('data-testid="as-usage"') :]
    # One entry per issue: 26 for the manager, 20 a page.
    assert usage.count("data-entry-id=") == 20 and "1–20 of 26" in usage
    assert 'data-testid="as-usage-filter"' in usage

    key = tw.issues[9].display_key
    one = await _get(client, f"{url}usage/", tw.manager, usage_issue=key)
    assert re.findall(r'data-entry-id="(\d+)"', one) == [str(built.entries[tw.issues[9].id].id)]
    assert 'data-testid="as-usage-pager"' not in one
    on_page = await _get(client, url, tw.manager, usage_issue=key)
    assert on_page[on_page.index('data-testid="as-usage"') :].count("data-entry-id=") == 1

    for hidden in (tw.secret.display_key, tw.issues[26].display_key):
        none = await _get(client, f"{url}usage/", tw.lead, usage_issue=hidden)
        assert "data-entry-id=" not in none and 'data-testid="as-usage-no-match"' in none
        assert tw.secret.subject not in none


# ---------------------------------------------------------------------------
# The URL
# ---------------------------------------------------------------------------


async def test_partials_push_the_page_url_with_the_other_sections_kept(
    client: AsyncClient, tw: TreeWorld, built: Built
) -> None:
    url = _url(tw, built)
    headers = {
        "HX-Request": "true",
        "HX-Current-URL": f"http://testserver/elsewhere/{url}?usage_page=2&issues_page=3&evil=1#x",
    }
    resp = await client.get(
        f"{url}issues/", params={"issues_issue": tw.issues[2].display_key}, headers=headers, cookies=_cookie(tw.lead)
    )
    assert resp.status_code == 200
    assert resp.headers["HX-Push-Url"] == f"{url}?usage_page=2&issues_issue={tw.issues[2].display_key}"
    resp = await client.get(f"{url}subagents/", params={"subagents_page": "2"}, cookies=_cookie(tw.lead))
    assert "HX-Push-Url" not in resp.headers  # not an htmx request
    resp = await client.get(
        f"{url}subagents/",
        params={"subagents_page": "2"},
        headers={**headers, "HX-History-Restore-Request": "true"},
        cookies=_cookie(tw.lead),
    )
    assert "HX-Push-Url" not in resp.headers
    resp = await client.get(
        f"{url}activity/", params={"act_threads_page": "2"}, headers=headers, cookies=_cookie(tw.lead)
    )
    assert resp.headers["HX-Push-Url"] == f"{url}?usage_page=2&issues_page=3&act_threads_page=2"


async def test_pushed_urls_hold_the_page_shown(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    headers = {"HX-Request": "true", "HX-Current-URL": f"http://testserver{url}?issues_page=2"}
    # A page past the end shows the last page, and the pushed URL says so.
    resp = await client.get(
        f"{url}activity/", params={"act_threads_page": "99"}, headers=headers, cookies=_cookie(tw.lead)
    )
    assert resp.headers["HX-Push-Url"] == f"{url}?issues_page=2&act_threads_page=2"
    resp = await client.get(f"{url}timeline/", params={"thread": "main"}, headers=headers, cookies=_cookie(tw.manager))
    assert resp.status_code == 200
    assert resp.headers["HX-Push-Url"].startswith(f"{url}?issues_page=2")


async def test_a_hidden_key_shows_no_subject_in_any_chip(client: AsyncClient, tw: TreeWorld, built: Built) -> None:
    url = _url(tw, built)
    key = tw.secret.display_key
    for section, param in (("subagents/", "subagents_issue"), ("usage/", "usage_issue"), ("activity/", "act_by_issue")):
        html = await _get(client, f"{url}{section}", tw.lead, **{param: key})
        assert tw.secret.subject not in html, section
        if section != "activity/":
            assert f"</span>{key}</span>" in html, section  # the chip names the key from the URL only


async def test_a_subagent_page_filters_the_subagents_it_started(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    parent_thread, child_thread = thread_id(500), thread_id(501)
    built = await client_session(
        db_session,
        tw,
        "ass-nested",
        main_issues=[tw.issues[0]],
        subagents=[(parent_thread, tw.issues[1]), (child_thread, tw.issues[2])],
        thread_fields={child_thread: {"parent_thread": parent_thread}},
    )
    middle = built.subagents[parent_thread]
    url = f"/projects/{tw.p.key}/agent-sessions/{middle.id}/"
    html = await _get(client, url, tw.lead)
    assert html.count('data-testid="as-subagent-row"') == 1
    # The filter matches only the issues it suggests: the subagent's own.
    own = await _get(client, f"{url}subagents/", tw.lead, subagents_issue=tw.issues[2].display_key)
    assert 'data-testid="as-subagent-row"' not in own
    suggested = (await client.get(f"{url}issues/search/", cookies=_cookie(tw.lead))).json()
    assert [s["key"] for s in suggested] == [tw.issues[1].display_key]
