"""Passage links, hardened: what a refusal tells, what a forced replace may remove, 404s, and drift.

Driven as non-admin users with API keys (``meeting_world``):

- ``manager`` (``*``) links passages to a private issue of its own, which
  ``author`` (editor: edits issues and pages, manages meetings) may not see;
- ``meeting_only`` manages meetings but may not edit issues;
- ``agent_for_meeting_only`` is an editor account working for
  ``meeting_only``.

Every refusal is checked against the stored state too (the passages and the
links are still there), and never names the private issue.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.mcp.register.meeting_passages import specivo_edit_passage
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import conversation_orphans
from specivo.testing.sql_recorder import recorded_statements
from tests.integration import mcp_meeting_world
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import code, import_transcript, issue_quotes_path, link, links

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "The rollout plan needs one more review before Friday."),
    ("Alex Kim", "Then we ship on Monday."),
)
PRIVATE = "Private"
HIDDEN_PHRASE = "items you may not see"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "PLH")
    await add_issue(db_session, w, PRIVATE, private_by="manager")
    await add_issue(db_session, w, "Open")
    return w


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _meeting(client: AsyncClient, w: World) -> int:
    number = int((await create_meeting(client, w))["number"])
    resp = await import_transcript(client, w, number, *CUES)
    assert resp.status_code == 201, resp.text
    return number


async def _conversation_id(db: AsyncSession, w: World, number: int) -> int:
    found = await db.scalar(
        select(Meeting.conversation_id).where(Meeting.project_id == w.project.id, Meeting.number == number)
    )
    return int(found or 0)


async def _state(db: AsyncSession, conversation_id: int) -> tuple[list[str], int]:
    """The conversation's passage texts in order and its number of links."""
    texts = list(
        await db.scalars(
            select(Passage.text).where(Passage.conversation_id == conversation_id).order_by(Passage.position)
        )
    )
    count = await db.scalar(
        select(func.count()).select_from(PassageLink).where(PassageLink.conversation_id == conversation_id)
    )
    return texts, int(count or 0)


def _private_not_named(w: World, text: str) -> None:
    assert _key(w, PRIVATE) not in text and f"{PRIVATE} subject" not in text, text


# ---------------------------------------------------------------------------
# 1. A refused delete names only what the caller may see
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_a_refused_delete_says_only_that_some_links_point_at_items_the_caller_may_not_see(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    assert (await link(client, world, "manager", number, 2, _key(world, PRIVATE))).status_code == 201
    url = f"{world.base}{number}/passages/2/"
    before = await _state(db_session, conversation_id)

    # The author sees none of the passage's links: refused, told why, the private issue never named.
    resp = await call(client, world, "author", "DELETE", url)
    assert resp.status_code == 409 and code(resp) == "passage_has_links", resp.text
    assert HIDDEN_PHRASE in resp.text
    _private_not_named(world, resp.text)
    # The manager sees it: the plain refusal.
    resp = await call(client, world, "manager", "DELETE", url)
    assert resp.status_code == 409 and HIDDEN_PHRASE not in resp.text

    # With a link the author does see as well: REST still hints only, and MCP names the one they see.
    assert (await link(client, world, "author", number, 2, _key(world, "Open"))).status_code == 201
    resp = await call(client, world, "author", "DELETE", url)
    assert resp.status_code == 409 and HIDDEN_PHRASE in resp.text
    _private_not_named(world, resp.text)
    texts, count = await _state(db_session, conversation_id)
    assert texts == before[0] and count == before[1] + 1

    # Last: a refused tool call rolls the shared test session back.
    message = await mcp_meeting_world.refused_fresh(
        db_session, world, "author", specivo_edit_passage, ref=f"meeting:PLH/{number}", number=2, op="delete"
    )
    assert _key(world, "Open") in message and HIDDEN_PHRASE in message, message
    _private_not_named(world, message)


# ---------------------------------------------------------------------------
# 2. A forced replace removes only links the importer could remove by hand
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "target"),
    [
        pytest.param("meeting_only", "Open", id="may-not-edit-the-issue"),
        pytest.param("author", PRIVATE, id="may-not-see-the-issue"),
        pytest.param("agent_for_meeting_only", "Open", id="agent-whose-person-may-not-edit"),
    ],
)
async def test_a_forced_replace_is_refused_when_a_link_it_would_remove_is_not_the_importers_to_remove(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str, target: str
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    assert (await link(client, world, "manager", number, 1, _key(world, target))).status_code == 201
    before = await _state(db_session, conversation_id)

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who=who, force="true")
    assert resp.status_code == 403, resp.text
    _private_not_named(world, resp.text)
    assert await _state(db_session, conversation_id) == before


async def test_a_forced_replace_goes_ahead_when_the_importer_could_remove_every_link(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    assert (await link(client, world, "manager", number, 1, _key(world, "Open"))).status_code == 201
    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="author", force="true")
    assert resp.status_code == 201, resp.text
    assert await _state(db_session, conversation_id) == (["Replaced."], 0)


# ---------------------------------------------------------------------------
# 3. A link that drifted shows nothing of another meeting, and the sweep reports it
# ---------------------------------------------------------------------------


async def test_a_link_pointing_into_another_meeting_shows_nothing_and_the_sweep_reports_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    first, second = await _meeting(client, world), await _meeting(client, world)
    other_text = "Secret words of the second meeting."
    assert (
        await import_transcript(client, world, second, ("Nok Sriwan", other_text), mode="append")
    ).status_code == 201
    for target in ("Open", PRIVATE):
        assert (await link(client, world, "manager", first, 1, _key(world, target))).status_code == 201
    conversation_id = await _conversation_id(db_session, world, first)
    second_cid = await _conversation_id(db_session, world, second)
    foreign = await db_session.scalar(
        select(Passage.id).where(Passage.conversation_id == second_cid, Passage.text == other_text)
    )
    # Drift no write path makes: one link points at the second meeting's passage, one at no passage at all.
    rows = list(
        await db_session.scalars(
            select(PassageLink).where(PassageLink.conversation_id == conversation_id).order_by(PassageLink.id)
        )
    )
    await db_session.execute(update(PassageLink).where(PassageLink.id == rows[0].id).values(passage_id=foreign))
    await db_session.execute(update(PassageLink).where(PassageLink.id == rows[1].id).values(passage_id=uuid.uuid4()))
    await db_session.commit()

    # The reads join a link to its passages on the conversation too: neither link shows, nor the other text.
    quotes = await call(client, world, "manager", "GET", issue_quotes_path(_key(world, "Open")))
    assert quotes.json()["total_count"] == 0 and other_text not in quotes.text
    assert await links(client, world, "manager", first) == []

    found = await conversation_orphans.sweep_passage_links(db_session, batch=1)
    assert found == 2
    audit = list(
        await db_session.scalars(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == "conversation_orphan_found",
                SecurityAuditLog.resource_type == "passage_link",
            )
        )
    )
    assert {(int(row.resource_id or 0), row.details["finding"]) for row in audit} == {
        (rows[0].id, conversation_orphans.CONVERSATION_MISMATCH),
        (rows[1].id, conversation_orphans.PASSAGE_GONE),
    }
    assert all(row.project_id == world.project.id and other_text not in str(row.details) for row in audit)
    # Reported, not removed.
    assert (await _state(db_session, conversation_id))[1] == 2


async def test_the_sweep_finds_nothing_in_links_the_application_wrote(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    assert (await link(client, world, "author", number, 1, _key(world, "Open"), end_number=3)).status_code == 201
    assert (await link(client, world, "author", number, 2, _key(world, "Open"))).status_code == 201
    assert await conversation_orphans.sweep_passage_links(db_session) == 0


# ---------------------------------------------------------------------------
# 4. A link's 404 runs the same lookups whatever the reason
# ---------------------------------------------------------------------------


async def test_a_links_404_runs_the_same_statements_for_another_meeting_a_hidden_target_and_no_link(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    first, second = await _meeting(client, world), await _meeting(client, world)
    hidden = (await link(client, world, "manager", second, 1, _key(world, PRIVATE))).json()["id"]
    elsewhere = (await link(client, world, "author", first, 1, _key(world, "Open"))).json()["id"]
    missing = max(hidden, elsewhere) + 1000

    shapes = []
    for link_id in (hidden, elsewhere, missing):
        with recorded_statements(db_session) as statements:
            resp = await call(client, world, "author", "DELETE", f"{world.base}{second}/passage-links/{link_id}/")
        assert resp.status_code == 404, resp.text
        shapes.append(statements)
    assert len(shapes[0]) == len(shapes[1]) == len(shapes[2]), [len(s) for s in shapes]
    assert shapes[0] == shapes[1] == shapes[2]
    # Nothing was removed.
    assert len(await links(client, world, "manager", second)) == 1
