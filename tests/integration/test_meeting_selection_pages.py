"""The meeting page's selection toolbar, passage markers and outcomes tab; the Conversations block of issues and pages.

The world is :mod:`tests.integration.meeting_outcomes_world` (prefix ``MSP``):
``author`` records outcomes (links, issues, decisions, action items),
``participant`` (Viewer) is a participant of the restricted meeting,
``member`` records outcomes but is no participant of the restricted one,
``meeting_only`` manages meetings but may neither add issues nor manage
decisions. Writes go through the REST routes, as the page's script makes them;
pages are read as a browser reads them (session cookie). "Absent" is checked
in the whole HTML: the Conversations block of a reader without quotes is no markup
at all, not an empty block.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from tests.integration.meeting_outcomes_world import SECRET, add_item, build_outcomes_world, mark_decision, meeting
from tests.integration.meeting_world import World, add_issue, call
from tests.integration.passage_link_helpers import RuleRuns, import_transcript, link

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PHRASE = "We go with the hosted export for the first release."
DIALOGS = {
    "link": 'data-testid="link-dialog"',
    "issue": 'data-testid="issue-dialog"',
    "decision": 'data-testid="decision-dialog"',
    "action": 'data-testid="action-dialog"',
}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "MSP")


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> RuleRuns:
    return RuleRuns(monkeypatch)


def cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def page(client: AsyncClient, world: World, who: str, url: str) -> Response:
    resp = await client.get(url, cookies=cookies(world.user(who)), follow_redirects=False)
    assert resp.status_code == 200, (who, url, resp.status_code)
    return resp


def meeting_url(world: World, number: int) -> str:
    return f"/projects/{world.project.key}/meetings/{number}/"


def issue_key(world: World, name: str) -> str:
    return f"{world.project.key}-{world.issues[name].sequence_number}"


def quotes_url(ref: str) -> str:
    return f"/partials/issues/{ref}/conversation-quotes/"


# ---------------------------------------------------------------------------
# The Conversations block on an issue and a wiki page
# ---------------------------------------------------------------------------


async def test_the_meetings_block_of_a_restricted_meeting_is_absent_for_a_non_participant(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Export")
    ref = issue_key(world, "Export")
    number = await meeting(client, world, restricted=True)
    assert (await link(client, world, "author", number, 2, ref)).status_code == 201

    shown = (await page(client, world, "participant", quotes_url(ref))).text
    assert 'data-testid="conversation-quotes-block"' in shown
    assert PHRASE in shown and SECRET in shown and "Nok Sriwan" in shown
    assert f"/projects/{world.project.key}/meetings/{number}/?play=1#p2" in shown

    # A member of the project who may see the issue but not open the meeting: nothing at all.
    hidden = await page(client, world, "member", quotes_url(ref))
    assert hidden.text == ""
    issue_page = (await page(client, world, "member", f"/issue/{ref}/")).text
    for text in (PHRASE, SECRET, "Nok Sriwan", "conversation-quotes-block", "sp-quotes-title"):
        assert text not in hidden.text and text not in issue_page, text
    # The page itself only holds the loader, the same for every reader.
    assert 'data-testid="conversation-quotes-slot"' in issue_page


async def test_the_meetings_block_on_a_wiki_page_and_for_an_item_nobody_quoted(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.services.wiki_service import WikiService

    wiki_page, _content = await WikiService().create_page(
        db_session, world.project.id, "Export plan", "Notes", world.user("manager")
    )
    await db_session.commit()
    number = await meeting(client, world, restricted=False)
    assert (
        await link(client, world, "author", number, 2, f"wiki:{world.project.key}/{wiki_page.slug}")
    ).status_code == 201
    url = f"/partials/projects/{world.project.key}/wiki/{wiki_page.slug}/conversation-quotes/"
    body = (await page(client, world, "member", url)).text
    assert 'data-testid="conversation-quotes-block"' in body and PHRASE in body

    await add_issue(db_session, world, "Untouched")
    assert (await page(client, world, "author", quotes_url(issue_key(world, "Untouched")))).text == ""
    # An unknown issue answers the same as one without quotes.
    assert (await page(client, world, "author", quotes_url(f"{world.project.key}-999"))).text == ""


async def test_a_quote_of_several_parts_shows_gaps_and_folds_long_words(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Gaps")
    ref = issue_key(world, "Gaps")
    long_words = ("The export runs nightly & checks <every> row. " * 20).strip()
    number = int(
        (
            await call(
                client,
                world,
                "author",
                "POST",
                world.base,
                json={
                    "title": "Weekly planning",
                    "starts_at": "2026-12-03T10:00:00",
                    "timezone": "Asia/Bangkok",
                },
            )
        ).json()["number"]
    )
    # Plain text keeps "<" and "&" as written (a WebVTT cue would read them as markup).
    content = "\n".join(
        [
            "Alex Kim: Good morning, everyone.",
            f"Nok Sriwan: {long_words}",
            "Alex Kim: Send the export sample to the partner by Friday.",
            "Nok Sriwan: Agreed.",
        ]
    )
    imported = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{number}/transcript/",
        json={"content": content, "filename": "call.txt"},
    )
    assert imported.status_code == 201, imported.text
    resp = await link(client, world, "author", number, None, ref, parts=[{"from": 1}, {"from": 3, "to": 4}])
    assert resp.status_code == 201, resp.text
    html = (await page(client, world, "author", quotes_url(ref))).text
    assert html.count('data-testid="quote-gap"') == 1
    assert "Good morning, everyone." in html and "Agreed." in html

    resp = await link(client, world, "author", number, 2, ref, link_type="action_for")
    assert resp.status_code == 201, resp.text
    html = (await page(client, world, "author", quotes_url(ref))).text
    assert 'data-testid="quote-more"' in html and "data-sp-quote-full" in html
    # Passage text is plain text: escaped, never markup.
    assert "&lt;every&gt;" in html and "<every>" not in html and "&amp;" in html


# ---------------------------------------------------------------------------
# Markers and provenance in the transcript
# ---------------------------------------------------------------------------


async def test_markers_list_links_with_their_provenance_and_offer_reject_on_rule_links(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await add_issue(db_session, world, "Rule")
    await add_issue(db_session, world, "Agent")
    rule_key, agent_key = issue_key(world, "Rule"), issue_key(world, "Agent")
    number = int(
        (
            await call(
                client,
                world,
                "author",
                "POST",
                world.base,
                json={
                    "title": "Weekly planning",
                    "starts_at": "2026-12-03T10:00:00",
                    "timezone": "Asia/Bangkok",
                },
            )
        ).json()["number"]
    )
    resp = await import_transcript(
        client, world, number, ("Alex Kim", f"We close {rule_key} first."), ("Nok Sriwan", "Then the export.")
    )
    assert resp.status_code == 201, resp.text
    await rules.run(db_session)
    assert (await link(client, world, "agent_for_author", number, 2, agent_key)).status_code == 201

    partial = (await page(client, world, "author", meeting_url(world, number) + "transcript/?numbers=1,2")).text
    assert partial.count('data-testid="passage-marker"') == 2
    assert "Linked by rule: issue key" in partial
    agent = world.user("agent_for_author").display_name
    person = world.user("author").display_name
    assert f"Linked by {agent} on behalf of {person}" in partial
    rule_row = partial.split('id="p2"')[0]
    assert 'data-testid="citation-reject"' in rule_row and 'data-testid="citation-confirm"' in rule_row
    assert 'data-testid="citation-remove"' in partial.split('id="p2"')[1]
    assert "sp-transcript-cited" in partial

    # A reader who may change nothing sees the markers and who made the links, and no action.
    viewer = (await page(client, world, "participant", meeting_url(world, number) + "transcript/?numbers=1,2")).text
    assert viewer.count('data-testid="passage-marker"') == 2 and "Linked by rule: issue key" in viewer
    for control in ("citation-reject", "citation-confirm", "citation-remove", 'data-testid="passage-menu"'):
        assert control not in viewer, control

    # Rejected, the rule link cites nothing any more.
    link_id = re.search(r'data-sp-cite-op="reject" data-link-id="(\d+)"', partial)
    assert link_id is not None
    url = f"{world.base}{number}/passage-links/{link_id.group(1)}/reject/"
    assert (await call(client, world, "author", "POST", url)).status_code == 200
    after = (await page(client, world, "author", meeting_url(world, number) + "transcript/?numbers=1")).text
    assert 'data-testid="passage-marker"' not in after and "sp-transcript-cited" not in after


async def test_a_range_is_marked_on_every_passage_it_takes_in(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Range")
    number = await meeting(client, world, restricted=False)
    resp = await link(client, world, "author", number, 2, issue_key(world, "Range"), end_number=4)
    assert resp.status_code == 201, resp.text
    html = (await page(client, world, "author", meeting_url(world, number))).text
    rows = {int(m.group(1)): m.group(0) for m in re.finditer(r'<li id="p(\d+)" class="[^"]*"', html)}
    assert ["sp-transcript-cited" in rows[n] for n in (1, 2, 3, 4)] == [False, True, True, True]
    assert html.count('data-testid="passage-marker"') == 1


# ---------------------------------------------------------------------------
# Who is offered which action
# ---------------------------------------------------------------------------


async def test_the_toolbar_offers_only_the_actions_the_reader_may_take(client: AsyncClient, world: World) -> None:
    number = await meeting(client, world, restricted=False)
    url = meeting_url(world, number)

    author = (await page(client, world, "author", url)).text
    assert 'data-testid="selection-toolbar"' in author and 'data-testid="passage-menu"' in author
    assert all(marker in author for marker in DIALOGS.values())

    only = (await page(client, world, "meeting_only", url)).text
    assert DIALOGS["link"] in only and DIALOGS["action"] in only
    assert DIALOGS["issue"] not in only and DIALOGS["decision"] not in only

    viewer = (await page(client, world, "participant", url)).text
    for marker in (*DIALOGS.values(), 'data-testid="selection-toolbar"', 'data-testid="passage-menu"'):
        assert marker not in viewer, marker
    refused = await call(
        client,
        world,
        "participant",
        "POST",
        f"{world.base}{number}/passage-links/",
        json={"parts": [{"from": 1}], "target": f"{world.project.key}-1"},
    )
    assert refused.status_code in (403, 404)


@pytest.mark.parametrize(
    ("public", "restricted", "ticked", "why"),
    [
        (False, False, True, ""),
        (False, True, False, "This meeting is open to its participants only. "),
        (True, False, False, "This project is public. "),
        (True, True, False, "This meeting is open to its participants only. "),
    ],
)
async def test_the_issue_dialog_says_who_will_read_the_quote(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    public: bool,
    restricted: bool,
    ticked: bool,
    why: str,
) -> None:
    """The box is ticked only where the issue's readers are the meeting's; its description names them always."""
    number = await meeting(client, world, restricted=restricted)
    world.project.is_public = public
    await db_session.commit()
    html = (await page(client, world, "author", meeting_url(world, number))).text
    [box] = re.findall(r'<input type="checkbox" name="copy_quote"[^>]*>', html)
    assert (" checked" in box, " disabled" in box) == (ticked, False)
    [described_by] = re.findall(r'aria-describedby="([^" ]+)"', box)
    [said] = re.findall(rf'<p [^>]*\bid="{described_by}"[^>]*>(.*?)</p>', html, re.DOTALL)
    link = " The issue links back to the passages either way; only people who may open the meeting see them there."
    assert said == f"{why}Everyone who can see the new issue will read the copied words.{link if ticked else ''}"


# ---------------------------------------------------------------------------
# Summary and outcomes
# ---------------------------------------------------------------------------


async def test_the_outcomes_tab_lists_decisions_and_action_items_with_create_issue(
    client: AsyncClient, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    assert (await mark_decision(client, world, "author", number, 2)).status_code == 201
    assert (await add_item(client, world, "author", number, 3)).status_code == 201
    html = (await page(client, world, "author", meeting_url(world, number) + "?tab=summary")).text
    assert 'data-testid="meeting-decision"' in html and "Hosted export first" in html
    assert 'data-testid="meeting-action-item"' in html and "Send the export sample" in html
    assert 'data-testid="action-item-create-issue"' in html and 'data-testid="item-issue-dialog"' in html
    assert f'href="/projects/{world.project.key}/meetings/{number}/#p2"' in html

    viewer = (await page(client, world, "participant", meeting_url(world, number) + "?tab=summary")).text
    assert "Send the export sample" in viewer
    assert 'data-testid="action-item-create-issue"' not in viewer and "item-issue-dialog" not in viewer

    transcript = (await page(client, world, "author", meeting_url(world, number))).text
    assert 'data-testid="citation-decision"' in transcript and 'data-testid="citation-action-item"' in transcript
