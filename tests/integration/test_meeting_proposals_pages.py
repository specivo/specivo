"""The proposals review on the meeting page's Summary and outcomes tab, and its htmx partials.

The world is :mod:`tests.integration.meeting_outcomes_world` (prefix ``MPP``):
``author`` records outcomes and reviews, ``participant`` (Viewer) is a
participant of the restricted meeting and may change nothing, ``member``
records outcomes but is no participant of the restricted one. Proposals come
the way an agent sends them (REST with ``agent_for_author``'s API key, which
works for ``author``); the project's model's proposals, which this release
does not run, are stored as its run would leave them. Reviews are made in a
browser session (the session cookie and a CSRF token), as the page's htmx
forms make them, and every one is checked in the stored rows, not only in the
answer. No AI provider and no embedding model are configured.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.meeting_proposal import MeetingProposal
from specivo.testing.browser_client import cookie_headers, open_browser_session
from tests.integration.meeting_outcomes_world import build_outcomes_world, meeting
from tests.integration.meeting_world import World, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DECISION = {
    "kind": "decision",
    "payload": {"title": "Hosted export first", "statement": "The first release ships the hosted export."},
    "passage_numbers": [2],
    "quote": "hosted export for the first release",
}
ACTION = {
    "kind": "action_item",
    "payload": {"text": "Send the export sample", "due_date": "2026-12-11"},
    "passage_numbers": [3],
}
SECOND_ACTION = {"kind": "action_item", "payload": {"text": "Book the review call"}, "passage_numbers": [4]}
SUMMARY = {"kind": "summary", "payload": {"text": "The team chose the hosted export."}, "passage_numbers": [2, 3]}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "MPP")


def page_url(w: World, number: int) -> str:
    return f"/projects/{w.project.key}/meetings/{number}/"


async def _propose(client: AsyncClient, w: World, number: int, *items: dict[str, Any]) -> list[int]:
    resp = await call(
        client, w, "agent_for_author", "POST", f"{w.base}{number}/proposals/", json={"items": list(items)}
    )
    assert resp.status_code == 200, resp.text
    ids = [item["id"] for item in resp.json()["items"]]
    assert all(ids), resp.text
    return ids


async def _as(client: AsyncClient, db: AsyncSession, w: World, who: str, method: str, path: str, **kw: Any):
    headers = cookie_headers(await open_browser_session(db, w.user(who)))
    await db.commit()
    return await client.request(method, path, headers=headers, follow_redirects=False, **kw)


async def _restricted(client: AsyncClient, w: World) -> int:
    """A restricted meeting whose participants include the agent that proposes (it works for ``author``)."""
    people = [{"user_id": w.user(n).id} for n in ("author", "participant", "agent", "agent_for_author")]
    return await meeting(client, w, restricted=True, participants=people)


async def _summary(client: AsyncClient, db: AsyncSession, w: World, who: str, number: int) -> Response:
    resp = await _as(client, db, w, who, "GET", page_url(w, number) + "?tab=summary")
    assert resp.status_code == 200, (who, resp.status_code)
    return resp


async def _row(db: AsyncSession, proposal_id: int) -> MeetingProposal:
    row = await db.scalar(
        select(MeetingProposal).where(MeetingProposal.id == proposal_id).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _meeting_row(db: AsyncSession, w: World, number: int) -> Meeting:
    row = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == w.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


def _open_ids(html: str) -> list[int]:
    """The ids of the open proposals the panel lists (the rejected ones are marked otherwise)."""
    return [int(n) for n in re.findall(r'data-testid="proposal" data-proposal-id="(\d+)"', html)]


async def _store_llm(db: AsyncSession, w: World, number: int, **who: Any) -> int:
    """A decision proposal as the project's model's run would leave it."""
    m = await _meeting_row(db, w, number)
    row = MeetingProposal(
        meeting_id=m.id,
        kind="decision",
        payload={"title": "Weekly sync stays", "statement": "The weekly sync stays on Monday."},
        passage_numbers=[1],
        origin="llm",
        origin_detail="test-model",
        **who,
    )
    db.add(row)
    await db.commit()
    return int(row.id)


# ---------------------------------------------------------------------------
# Who sees what
# ---------------------------------------------------------------------------


async def test_a_manager_sees_the_proposals_by_kind_with_their_passages_and_who_proposed_them(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    decision_id, action_id, summary_id = await _propose(client, world, number, DECISION, ACTION, SUMMARY)
    html = (await _summary(client, db_session, world, "author", number)).text

    assert 'data-testid="meeting-proposals"' in html
    for kind in ("summary", "decision", "action_item"):
        assert f'data-testid="proposal-group-{kind}"' in html
    assert 'data-testid="proposal-group-link"' not in html
    assert set(_open_ids(html)) == {decision_id, action_id, summary_id}
    # The open proposals come first, before the summary and the outcomes.
    assert html.index('data-testid="meeting-proposals"') < html.index('data-testid="meeting-decisions-empty"')
    # Each source passage links to the passage on the transcript tab (no recording: no play).
    assert f'href="/projects/{world.project.key}/meetings/{number}/#p2"' in html
    assert "go to passage" in html
    assert 'data-testid="proposal-quote">hosted export for the first release<' in html
    author = world.user("author").login
    assert f"on behalf of {author}" in html
    # The tab says how many are open.
    assert re.search(r'data-testid="proposals-tab-count">3<', html)
    # Accept all only where more than one can be accepted.
    assert 'data-testid="proposals-accept-all-action_item"' not in html


async def test_a_viewer_sees_accepted_outcomes_and_no_proposals(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await _restricted(client, world)
    decision_id, _action_id = await _propose(client, world, number, DECISION, ACTION)
    accepted = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + f"proposals/{decision_id}/accept/"
    )
    assert accepted.status_code == 200, accepted.text

    viewer = (await _summary(client, db_session, world, "participant", number)).text
    assert 'data-testid="meeting-decision"' in viewer and "Hosted export first" in viewer
    assert 'data-testid="outcome-provenance"' in viewer
    assert 'data-testid="meeting-proposals"' not in viewer
    assert "Send the export sample" not in viewer  # the open action item proposal
    assert "proposals-tab-count" not in viewer
    panel = await _as(client, db_session, world, "participant", "GET", page_url(world, number) + "summary-panel/")
    assert panel.status_code == 200 and 'data-testid="meeting-proposals"' not in panel.text

    # A viewer cannot review through the partials either, and nothing changes.
    _ids = await _propose(client, world, number, SECOND_ACTION)
    refused = await _as(
        client, db_session, world, "participant", "POST", page_url(world, number) + f"proposals/{_ids[0]}/accept/"
    )
    assert refused.status_code == 403
    assert (await _row(db_session, _ids[0])).status == "proposed"
    # Nor open its form: no form and none of its words.
    form = await _as(
        client, db_session, world, "participant", "GET", page_url(world, number) + f"summary-panel/?edit={_ids[0]}"
    )
    assert form.status_code == 200
    assert 'data-testid="proposal-edit-form"' not in form.text and "Book the review call" not in form.text


async def test_a_non_participant_gets_404_for_the_tab_and_the_partials(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await _restricted(client, world)
    (proposal_id,) = await _propose(client, world, number, DECISION)
    base = page_url(world, number)
    for method, path in (
        ("GET", base + "?tab=summary"),
        ("GET", base + "summary-panel/"),
        ("POST", base + f"proposals/{proposal_id}/accept/"),
        ("POST", base + f"proposals/{proposal_id}/reject/"),
        ("POST", base + "proposals/accept-all/"),
    ):
        resp = await _as(client, db_session, world, "member", method, path, data={"kind": "decision"})
        assert resp.status_code == 404, (method, path, resp.status_code)
        assert "Hosted export first" not in resp.text
    assert (await _row(db_session, proposal_id)).status == "proposed"


async def test_the_three_proposer_labels(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    number = await meeting(client, world, restricted=False)
    author = world.user("author")
    await _propose(client, world, number, DECISION)
    await _store_llm(db_session, world, number, proposed_by_id=author.id, proposed_on_behalf_of_id=author.id)
    await _store_llm(db_session, world, number, proposed_autonomous=True)
    html = (await _summary(client, db_session, world, "author", number)).text
    labels = re.findall(r'data-testid="proposal-provenance">([^<]+)<', html)
    assert any(label.startswith("Proposed by ") and label.endswith(f"on behalf of {author.login}") for label in labels)
    assert f"Proposed by the project&#39;s model (started by {author.login})" in labels
    assert "Proposed by the project&#39;s model (automatic)" in labels


async def test_level_zero_offers_no_model_run_and_no_suggested_links(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    html = (await _summary(client, db_session, world, "author", number)).text
    # No proposals: the section explains the MCP route and links to the guide; no "Propose with AI" action.
    assert 'data-testid="proposals-empty"' in html and 'data-testid="proposals-how"' in html
    assert 'href="https://specivo.io/docs/specivo/projects/meetings/#reviewing-proposals"' in html
    assert "Propose with AI" not in html
    # The section sits under the outcomes when nothing is open.
    assert html.index('data-testid="meeting-action-items-empty"') < html.index('data-testid="meeting-proposals"')
    transcript = (await _as(client, db_session, world, "author", "GET", page_url(world, number))).text
    assert 'data-testid="link-dialog"' in transcript
    assert "Suggested" not in transcript


# ---------------------------------------------------------------------------
# Accept, edit and accept, reject, accept all
# ---------------------------------------------------------------------------


async def test_accept_makes_the_decision_with_who_proposed_and_who_accepted_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    decision_id, action_id = await _propose(client, world, number, DECISION, ACTION)
    resp = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + f"proposals/{decision_id}/accept/"
    )
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert html.lstrip().startswith('<div class="sp-summary-panel" id="sp-summary-panel"')
    assert "Decision accepted. It is listed under Decisions." in html
    assert _open_ids(html) == [action_id]
    assert 'id="sp-proposals-tab-count" hx-swap-oob="true"' in html

    row = await _row(db_session, decision_id)
    assert row.status == "accepted" and row.result_decision_id is not None
    decision = await db_session.get(Decision, row.result_decision_id)
    assert decision is not None and decision.title == "Hosted export first"
    author = world.user("author").login
    provenance = re.search(r'data-testid="outcome-provenance">([^<]+)<', html)
    assert provenance is not None
    assert f"on behalf of {author}, accepted by {author}" in provenance.group(1)


async def test_edit_and_accept_stores_the_edited_text(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (decision_id,) = await _propose(client, world, number, DECISION)
    base = page_url(world, number)
    form = await _as(client, db_session, world, "author", "GET", base + f"summary-panel/?edit={decision_id}")
    assert form.status_code == 200
    assert 'data-testid="proposal-edit-form"' in form.text
    assert re.search(r'name="title"[^>]*value="Hosted export first"', form.text)

    body = {
        "mode": "edit",
        "title": "Hosted export for the first release",
        "statement": "The first release ships the hosted export.",
        "rationale": "The partner asked for it.",
    }
    resp = await _as(client, db_session, world, "author", "POST", base + f"proposals/{decision_id}/accept/", data=body)
    assert resp.status_code == 200, resp.text
    row = await _row(db_session, decision_id)
    assert row.status == "accepted"
    assert row.payload["title"] == "Hosted export first"  # as proposed
    assert row.decided_payload is not None and row.decided_payload["title"] == "Hosted export for the first release"
    decision = await db_session.get(Decision, row.result_decision_id)
    assert decision is not None and decision.title == "Hosted export for the first release"
    assert decision.rationale == "The partner asked for it."


async def test_edit_and_accept_with_an_empty_required_field_keeps_the_form_open(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (decision_id,) = await _propose(client, world, number, DECISION)
    body = {"mode": "edit", "title": "", "statement": "Typed statement"}
    resp = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + f"proposals/{decision_id}/accept/",
        data=body,
    )  # fmt: skip
    assert resp.status_code == 200
    assert 'data-testid="proposal-edit-form"' in resp.text and "This field is required." in resp.text
    assert re.search(r'name="title" aria-invalid="true"', resp.text)
    assert "Typed statement" in resp.text  # what was typed comes back
    assert (await _row(db_session, decision_id)).status == "proposed"


async def test_an_action_item_accepted_with_an_issue(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (action_id,) = await _propose(client, world, number, ACTION)
    panel = await _as(
        client, db_session, world, "author", "GET", page_url(world, number) + f"summary-panel/?edit={action_id}"
    )
    # The select lists the cached trackers (other tests' worlds add theirs); post the one this project uses.
    assert 'data-testid="proposal-tracker"' in panel.text, panel.text
    body = {
        "mode": "edit", "text": "Send the export sample", "assignee": "", "due_date": "2026-12-11",
        "create_issue": "1", "tracker_id": str(world.tracker_id),
    }  # fmt: skip
    resp = await _as(
        client,
        db_session,
        world,
        "author",
        "POST",
        page_url(world, number) + f"proposals/{action_id}/accept/",
        data=body,
    )
    assert resp.status_code == 200, resp.text
    assert 'data-testid="proposal-error"' not in resp.text
    row = await _row(db_session, action_id)
    assert row.status == "accepted" and row.result_issue_id is not None and row.result_action_item_id is not None
    issue = await db_session.get(Issue, row.result_issue_id)
    assert issue is not None
    assert f"issue {issue.display_key} created" in resp.text
    assert 'data-testid="action-item-issue"' in resp.text
    item = await db_session.get(MeetingActionItem, row.result_action_item_id)
    assert item is not None and item.issue_id == issue.id


async def test_reject_moves_it_under_rejected(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    number = await meeting(client, world, restricted=False)
    (decision_id,) = await _propose(client, world, number, DECISION)
    resp = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + f"proposals/{decision_id}/reject/"
    )
    assert resp.status_code == 200
    assert _open_ids(resp.text) == []
    assert 'data-testid="proposals-rejected"' in resp.text
    assert re.search(rf'data-testid="proposal-rejected" data-proposal-id="{decision_id}"', resp.text)
    assert f"rejected by {world.user('author').login}" in resp.text
    row = await _row(db_session, decision_id)
    assert row.status == "rejected" and row.result_decision_id is None


async def test_accept_all_takes_every_acceptable_one_of_the_kind(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    first, second, decision_id = await _propose(client, world, number, ACTION, SECOND_ACTION, DECISION)
    html = (await _summary(client, db_session, world, "author", number)).text
    assert 'data-testid="proposals-accept-all-action_item"' in html
    assert "Accept all 2 proposed action items?" in html  # the confirm dialog's question
    shown = re.findall(r'name="ids" value="(\d+)"', html)
    assert sorted(int(n) for n in shown) == sorted([first, second])
    # An agent proposes one more after the page was drawn: the bulk accept leaves it open.
    (late,) = await _propose(client, world, number, {**SECOND_ACTION, "payload": {"text": "Draft the FAQ"}})
    resp = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + "proposals/accept-all/",
        data={"kind": "action_item", "ids": shown},
    )  # fmt: skip
    assert resp.status_code == 200
    assert "2 proposals accepted." in resp.text
    assert "1 new since the page was loaded" in resp.text
    assert sorted(_open_ids(resp.text)) == sorted([decision_id, late])
    for proposal_id in (first, second):
        row = await _row(db_session, proposal_id)
        assert row.status == "accepted" and row.result_action_item_id is not None
    assert (await _row(db_session, decision_id)).status == "proposed"
    assert (await _row(db_session, late)).status == "proposed"

    summary = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + "proposals/accept-all/",
        data={"kind": "summary"},
    )  # fmt: skip
    assert summary.status_code == 422


async def test_accept_all_leaves_stale_ones_and_ignores_ids_it_did_not_list(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    first, second, stale, decision_id = await _propose(
        client, world, number, ACTION, SECOND_ACTION, {**ACTION, "payload": {"text": "Draft the FAQ"}}, DECISION
    )
    row = await _row(db_session, stale)
    row.numbers_unknown = True
    await db_session.commit()
    other = await meeting(client, world, restricted=False)
    (elsewhere,) = await _propose(client, world, other, ACTION)
    html = (await _summary(client, db_session, world, "author", number)).text
    shown = re.findall(r'name="ids" value="(\d+)"', html)
    assert sorted(int(n) for n in shown) == sorted([first, second, stale])
    # Forged extras: a decision, another meeting's proposal, junk. None of them is accepted.
    forged = [*shown, str(decision_id), str(elsewhere), "abc", "-3", "99999999999"]
    resp = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + "proposals/accept-all/",
        data={"kind": "action_item", "ids": forged},
    )  # fmt: skip
    assert resp.status_code == 200
    assert "2 proposals accepted." in resp.text
    assert "1 left open: the transcript changed since it was proposed." in resp.text
    assert "new since the page was loaded" not in resp.text
    assert (await _row(db_session, stale)).status == "proposed"
    assert (await _row(db_session, decision_id)).status == "proposed"
    assert (await _row(db_session, elsewhere)).status == "proposed"


# ---------------------------------------------------------------------------
# States and refusals
# ---------------------------------------------------------------------------


async def test_a_stale_proposal_shows_a_note_and_no_accept(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (decision_id,) = await _propose(client, world, number, DECISION)
    row = await _row(db_session, decision_id)
    row.numbers_unknown = True
    await db_session.commit()
    html = (await _summary(client, db_session, world, "author", number)).text
    item = html[html.index(f'data-proposal-id="{decision_id}"') :]
    item = item[: item.index("</li>")]
    assert 'data-testid="proposal-stale"' in item
    assert 'data-testid="proposal-accept"' not in item and 'data-testid="proposal-edit"' not in item
    assert 'data-testid="proposal-reject"' in item
    # The service refuses it anyway, and the refusal is shown on the proposal.
    resp = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + f"proposals/{decision_id}/accept/"
    )
    assert resp.status_code == 200
    assert 'data-testid="proposal-error"' in resp.text and "The transcript changed since" in resp.text
    assert (await _row(db_session, decision_id)).status == "proposed"


async def test_a_proposal_decided_elsewhere_shows_the_refusal_next_to_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (decision_id,) = await _propose(client, world, number, DECISION)
    path = page_url(world, number) + f"proposals/{decision_id}/"
    assert (await _as(client, db_session, world, "author", "POST", path + "reject/")).status_code == 200
    again = await _as(client, db_session, world, "author", "POST", path + "accept/")
    assert again.status_code == 200
    assert "This proposal was already rejected" in again.text
    assert (await _row(db_session, decision_id)).status == "rejected"
    missing = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + "proposals/999999/accept/"
    )
    assert missing.status_code == 200 and "no longer available" in missing.text


async def test_an_accepted_summary_says_who_proposed_and_accepted_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (summary_id,) = await _propose(client, world, number, SUMMARY)
    resp = await _as(
        client, db_session, world, "author", "POST", page_url(world, number) + f"proposals/{summary_id}/accept/"
    )
    assert resp.status_code == 200
    assert 'data-testid="meeting-summary">The team chose the hosted export.<' in resp.text
    label = re.search(r'data-testid="summary-provenance">([^<]+)<', resp.text)
    assert label is not None and label.group(1).endswith(f"accepted by {world.user('author').login}")


async def test_a_summary_rewritten_by_hand_loses_the_proposal_label(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (summary_id,) = await _propose(client, world, number, SUMMARY)
    path = page_url(world, number) + f"proposals/{summary_id}/accept/"
    assert (await _as(client, db_session, world, "author", "POST", path)).status_code == 200
    m = await _meeting_row(db_session, world, number)
    m.summary = "The team wrote its own summary."
    await db_session.commit()
    html = (await _summary(client, db_session, world, "author", number)).text
    assert "The team wrote its own summary." in html
    assert 'data-testid="summary-provenance"' not in html


async def test_editing_a_proposal_that_cannot_be_accepted_shows_why_instead_of_a_form(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    stale, decided = await _propose(client, world, number, DECISION, ACTION)
    row = await _row(db_session, stale)
    row.numbers_unknown = True
    await db_session.commit()
    base = page_url(world, number)
    rejected = await _as(client, db_session, world, "author", "POST", base + f"proposals/{decided}/reject/")
    assert rejected.status_code == 200
    for pid, says in ((stale, "cannot be accepted as it is"), (decided, "no longer available")):
        resp = await _as(client, db_session, world, "author", "GET", base + f"summary-panel/?edit={pid}")
        assert resp.status_code == 200
        assert 'data-testid="proposal-edit-form"' not in resp.text
        assert says in resp.text, pid
    # Cancel after the proposal went: focus goes to the section's heading, not to a missing button.
    cancel = await _as(client, db_session, world, "author", "GET", base + f"summary-panel/?focus={decided}")
    assert re.search(r'id="sp-proposals-title" tabindex="-1" data-sp-swap-focus', cancel.text)


async def test_after_a_refusal_the_meeting_is_found_again_before_the_panel_is_drawn(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused review checks access again (role cache dropped): a reader who lost the meeting gets 404."""
    from specivo.core.exceptions import NotFoundError
    from specivo.web.partials import meeting_proposals as partial

    number = await meeting(client, world, restricted=False)
    (decision_id,) = await _propose(client, world, number, DECISION)
    path = page_url(world, number) + f"proposals/{decision_id}/"
    assert (await _as(client, db_session, world, "author", "POST", path + "reject/")).status_code == 200

    real_find = partial.find_meeting
    calls: list[str] = []
    cleared: list[bool] = []

    async def find_then_lose(*args: Any, **kwargs: Any):
        calls.append("find")
        if len(calls) > 1:  # access was withdrawn while the refused write ran
            raise NotFoundError("Meeting not found")
        return await real_find(*args, **kwargs)

    real_clear = partial.clear_role_cache
    monkeypatch.setattr(partial, "find_meeting", find_then_lose)
    monkeypatch.setattr(partial, "clear_role_cache", lambda db: (cleared.append(True), real_clear(db)))
    for suffix in ("accept/", "reject/"):
        calls.clear()
        resp = await _as(client, db_session, world, "author", "POST", path + suffix)
        assert resp.status_code == 404, (suffix, resp.status_code)
        assert "Hosted export first" not in resp.text
        assert len(calls) == 2
    assert cleared
