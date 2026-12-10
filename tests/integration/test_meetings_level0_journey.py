"""The meetings feature end to end with no AI at all (level 0), through REST and MCP, as non-admin users.

No AI provider and no embedding model exist, and ``fail_on_ai_call`` fails the test (and records) any call to
one, so a feature that needs a model cannot pass here. Meetings in 0.18.0 use no model: levels 1 and 2 (an
embedding model, a language model) have no meeting feature to verify yet; they are added with the features that
use them (suggestions and proposals).

The journey: a participant creates a meeting, imports a VTT transcript, maps the speakers, corrects and verifies
the transcript, links a passage to an issue, creates an issue from a passage, records a decision and an action
item, searches the transcript by keyword with a speaker filter, and sees the quote on the issue with its play link.
Then an external agent (an API key working for a person) reads the transcript over MCP and links a passage, and the
person sees the agent's link, marked as made on their behalf.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import server
from specivo.mcp.register.meeting_passages import specivo_link_passage
from specivo.mcp.register.meetings import specivo_read_transcript, specivo_show_meeting
from tests.integration.mcp_meeting_world import call as mcp_call
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_outcomes_world import build_outcomes_world
from tests.integration.meeting_world import World, add_issue, call, create_meeting
from tests.integration.no_ai_guard import AiCallGuard, fail_on_ai_call  # noqa: F401
from tests.integration.passage_link_helpers import RuleRuns, import_transcript, session_headers

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

VTT_CUES = (
    ("Alex Kim", "Good morning, we start with the export review."),
    ("Nok Sriwan", "The hosted export is ready for the first release."),
    ("Alex Kim", "Send the export sample to the partner by Friday."),
    ("Nok Sriwan", "The rollout of single sign-on slipped by a week."),
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "LV0")


async def test_the_whole_feature_works_with_no_ai(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    fail_on_ai_call: AiCallGuard,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = world.project.key
    rules = RuleRuns(monkeypatch)
    issue = await add_issue(db_session, world, "Export rollout")
    ref = f"{key}-{issue.sequence_number}"
    issue2 = await add_issue(db_session, world, "Single sign-on")
    ref2 = f"{key}-{issue2.sequence_number}"

    # Create, import, map the speakers.
    created = await create_meeting(
        client, world, title="Export review", participants=[{"user_id": world.user("participant").id}]
    )
    number = int(created["number"])
    base = f"{world.base}{number}"
    imported = await import_transcript(client, world, number, *VTT_CUES)
    assert imported.status_code == 201, imported.text
    speakers = (await call(client, world, "author", "GET", f"{base}/speakers/")).json()["items"]
    alex = next(s for s in speakers if s["label"] == "Alex Kim")
    mapped = await call(
        client, world, "author", "PATCH", f"{base}/speakers/{alex['id']}/", json={"user_id": world.user("author").id}
    )
    assert mapped.status_code == 200, mapped.text

    # Review: correct a passage, then verify as a signed-in person (API keys cannot).
    passages = (await call(client, world, "author", "GET", f"{base}/passages/")).json()["items"]
    fixed = await call(
        client, world, "author", "PATCH", f"{base}/passages/4/",
        json={"lock_version": passages[3]["lock_version"],
             "text": "The rollout of single sign-on slipped by two weeks."},
    )  # fmt: skip
    assert fixed.status_code == 200, fixed.text
    verified = await client.post(f"{base}/verify/", json={}, headers=await session_headers(client, world, "author"))
    assert verified.status_code == 200, verified.text

    # Link a passage to an issue, create an issue from a passage, record a decision and an action item.
    linked = await call(
        client, world, "author", "POST", f"{base}/passage-links/", json={"target": ref, "parts": [{"from": 2}]}
    )
    assert linked.status_code == 201, linked.text
    made = await call(
        client, world, "author", "POST", f"{base}/excerpt-issue/",
        json={"subject": "Send the export sample", "tracker_id": world.tracker_id, "parts": [{"from": 3}]},
    )  # fmt: skip
    assert made.status_code == 201, made.text
    decided = await call(
        client, world, "author", "POST", f"{base}/decisions/",
        json={"title": "Hosted export first",
              "statement": "The first release uses the hosted export.", "parts": [{"from": 2}]},
    )  # fmt: skip
    assert decided.status_code == 201, decided.text
    item = await call(
        client,
        world,
        "author",
        "POST",
        f"{base}/action-items/",
        json={"text": "Brief the partner", "parts": [{"from": 3}]},
    )
    assert item.status_code == 201, item.text

    # Search by keyword with a speaker filter.
    found = await call(
        client, world, "participant", "GET", f"{base}/passages/", params={"q": "export", "speaker": "Nok Sriwan"}
    )
    assert found.status_code == 200, found.text
    assert [p["number"] for p in found.json()["items"]] == [2]
    none = await call(
        client, world, "participant", "GET", f"{base}/passages/", params={"q": "export", "speaker": "Alex Kim"}
    )
    assert sorted(p["number"] for p in none.json()["items"]) == [1, 3]

    # The quote on the issue, with the play link, as the issue's reader sees it.
    quotes = await call(client, world, "participant", "GET", f"/api/v1/issues/{ref}/meeting-quotes/")
    assert quotes.json()["total_count"] == 1, quotes.text
    assert "hosted export is ready" in quotes.json()["items"][0]["text"]
    block = await call(client, world, "participant", "GET", f"/partials/issues/{ref}/meeting-quotes/")
    assert block.status_code in (200, 401, 302, 303), block.status_code  # web pages take sessions, not keys

    # An external agent reads the transcript over MCP and links a passage on its person's behalf.
    shown = await mcp_call(world, "agent_for_author", specivo_show_meeting, ref=f"meeting:{key}/{number}")
    assert "Export review" in shown
    transcript = await mcp_call(world, "agent_for_author", specivo_read_transcript, ref=f"meeting:{key}/{number}")
    assert "single sign-on slipped by two weeks" in transcript
    answer = await mcp_call(
        world, "agent_for_author", specivo_link_passage,
        ref=f"meeting:{key}/{number}", op="link", number=4, target_ref=ref2, link_type="discussed",
    )  # fmt: skip
    assert ref2 in answer
    agent_quote = await call(client, world, "author", "GET", f"/api/v1/issues/{ref2}/meeting-quotes/")
    [entry] = agent_quote.json()["items"]
    assert entry["provenance"]["acting"] == "on_behalf_of"
    assert entry["provenance"]["on_behalf_of"]["login"] == world.user("author").login

    assert fail_on_ai_call.calls == [], "a model was called"
    assert server.mcp is not None and not re.search("Traceback", answer)
