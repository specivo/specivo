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

from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.models.passage import Passage
from specivo.mcp.register.meeting_passages import specivo_edit_passage
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import conversation_orphans
from specivo.testing.sql_recorder import recorded_statements
from tests.integration import mcp_meeting_world
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import (
    code,
    import_transcript,
    issue_quotes_path,
    link,
    links,
    rule_link_without_detail,
)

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


async def _trashed_page(db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int) -> int:
    """A wiki page the manager links passage *passage* to, then moves to the trash: a dead target."""
    from specivo.services.wiki_service import WikiService

    page, _content = await WikiService().create_page(db, w.project.id, "Old notes", "Notes", w.user("manager"))
    await db.commit()
    made = await link(client, w, "manager", number, passage, f"wiki:{w.project.key}/{page.slug}")
    assert made.status_code == 201, made.text
    await WikiService().delete_page(db, page.id, w.user("manager"))
    await db.commit()
    return int(made.json()["id"])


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

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who=who, force_links="true")
    # One code whoever is refused: the actor, or an agent's person (audited as an on-behalf-of refusal).
    assert resp.status_code == 403 and code(resp) == "transcript_links_not_removable", resp.text
    _private_not_named(world, resp.text)
    assert await _state(db_session, conversation_id) == before


async def test_a_forced_replace_goes_ahead_when_the_importer_could_remove_every_link(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    assert (await link(client, world, "manager", number, 1, _key(world, "Open"))).status_code == 201
    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="author", force_links="true")
    assert resp.status_code == 201, resp.text
    assert await _state(db_session, conversation_id) == (["Replaced."], 0)


async def test_a_link_to_a_page_in_the_trash_blocks_no_forced_replace(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Nobody can see or remove a link to a trashed page; it must not block the replace for everyone."""
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await _trashed_page(db_session, world, client, number, 1)
    # meeting_only may not even change pages: the dead target is left out of the check.
    resp = await import_transcript(
        client, world, number, ("Alex Kim", "Replaced."), who="meeting_only", force_links="true"
    )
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
    foreign_number = await db_session.scalar(select(Passage.number).where(Passage.id == foreign))
    [foreign_excerpt] = await conversations.create_passage_excerpts(
        db_session, second_cid, [(foreign, int(foreign_number or 0))], {"origin": "person"}
    )
    # Drift no write path makes: one link points at an excerpt of the second meeting, one at no excerpt at all.
    rows = list(
        await db_session.scalars(
            select(PassageLink).where(PassageLink.conversation_id == conversation_id).order_by(PassageLink.id)
        )
    )
    await db_session.execute(update(PassageLink).where(PassageLink.id == rows[0].id).values(excerpt_id=foreign_excerpt))
    await db_session.execute(update(PassageLink).where(PassageLink.id == rows[1].id).values(excerpt_id=2_000_000_000))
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
        (rows[1].id, conversation_orphans.EXCERPT_GONE),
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
    hidden_page = await _trashed_page(db_session, world, client, second, 2)
    elsewhere = (await link(client, world, "author", first, 1, _key(world, "Open"))).json()["id"]
    missing = max(hidden, hidden_page, elsewhere) + 1000

    shapes = []
    for link_id in (hidden, hidden_page, elsewhere, missing):
        with recorded_statements(db_session) as statements:
            resp = await call(client, world, "author", "DELETE", f"{world.base}{second}/passage-links/{link_id}/")
        assert resp.status_code == 404, resp.text
        shapes.append(statements)
    assert [len(s) for s in shapes] == [len(shapes[0])] * 4
    assert all(shape == shapes[0] for shape in shapes)
    # Nothing was removed (the trashed page's link is hidden from everyone, so count it in the table).
    assert len(await links(client, world, "manager", second)) == 1
    assert (await _state(db_session, await _conversation_id(db_session, world, second)))[1] == 2


# ---------------------------------------------------------------------------
# 5. A link to a dead target blocks no passage delete; a live hidden one still does
# ---------------------------------------------------------------------------


async def _link_ids(db: AsyncSession, conversation_id: int) -> set[int]:
    return set(await db.scalars(select(PassageLink.id).where(PassageLink.conversation_id == conversation_id)))


async def _module_off(db: AsyncSession, w: World, module: str) -> None:
    await db.execute(
        delete(EnabledModule).where(EnabledModule.project_id == w.project.id, EnabledModule.name == module)
    )
    await db.commit()


async def _issues_off(db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int) -> int:
    """The manager links passage *passage* to an issue, then the project's issue tracking goes off."""
    made = await link(client, w, "manager", number, passage, _key(w, "Open"))
    assert made.status_code == 201, made.text
    await _module_off(db, w, "issue_tracking")
    return int(made.json()["id"])


async def _wiki_off(db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int) -> int:
    """A live wiki page the manager links passage *passage* to, then the project's wiki module goes off."""
    from specivo.services.wiki_service import WikiService

    page, _content = await WikiService().create_page(db, w.project.id, "Plan notes", "Notes", w.user("manager"))
    await db.commit()
    made = await link(client, w, "manager", number, passage, f"wiki:{w.project.key}/{page.slug}")
    assert made.status_code == 201, made.text
    await _module_off(db, w, "wiki")
    return int(made.json()["id"])


@pytest.mark.parametrize(
    "dead", [_trashed_page, _wiki_off, _issues_off], ids=["page-in-the-trash", "wiki-off", "issue-tracking-off"]
)
async def test_a_passage_linked_only_to_a_dead_target_is_deleted_with_its_link(
    client: AsyncClient, world: World, db_session: AsyncSession, dead: Callable[..., Awaitable[int]]
) -> None:
    """Nobody can see or unlink a dead target's link; a meeting manager deletes the passage, the link goes too."""
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    link_id = await dead(db_session, world, client, number, 2)
    assert await _link_ids(db_session, conversation_id) == {link_id}

    # meeting_only manages meetings but may not even change pages.
    resp = await call(client, world, "meeting_only", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 204, resp.text
    texts, count = await _state(db_session, conversation_id)
    assert texts == [CUES[0][1], CUES[2][1]] and count == 0


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_the_tool_deletes_a_passage_linked_only_to_a_trashed_page(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await _trashed_page(db_session, world, client, number, 2)

    await mcp_meeting_world.call(
        world, "meeting_only", specivo_edit_passage, ref=f"meeting:PLH/{number}", number=2, op="delete"
    )
    texts, count = await _state(db_session, conversation_id)
    assert texts == [CUES[0][1], CUES[2][1]] and count == 0


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_a_live_hidden_target_still_blocks_the_delete_next_to_a_dead_one(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await _trashed_page(db_session, world, client, number, 2)
    assert (await link(client, world, "manager", number, 2, _key(world, PRIVATE))).status_code == 201
    url = f"{world.base}{number}/passages/2/"
    before = await _state(db_session, conversation_id)

    # The author may not see the private issue: refused, told only that hidden items hold it.
    resp = await call(client, world, "author", "DELETE", url)
    assert resp.status_code == 409 and code(resp) == "passage_has_links", resp.text
    assert HIDDEN_PHRASE in resp.text
    _private_not_named(world, resp.text)
    # The manager sees every live target: the dead page is no item "you may not see".
    resp = await call(client, world, "manager", "DELETE", url)
    assert resp.status_code == 409 and HIDDEN_PHRASE not in resp.text, resp.text
    assert await _state(db_session, conversation_id) == before

    message = await mcp_meeting_world.refused_fresh(
        db_session, world, "manager", specivo_edit_passage, ref=f"meeting:PLH/{number}", number=2, op="delete"
    )
    assert _key(world, PRIVATE) in message and HIDDEN_PHRASE not in message, message


@pytest.mark.parametrize(("target", "deleted"), [("dead", True), ("live", False)])
async def test_a_range_ending_on_the_passage_blocks_its_delete_only_when_its_target_is_live(
    client: AsyncClient, world: World, db_session: AsyncSession, target: str, deleted: bool
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    made = await link(client, world, "manager", number, 1, _key(world, "Open"), end_number=2)
    assert made.status_code == 201, made.text
    if target == "dead":
        await _module_off(db_session, world, "issue_tracking")

    resp = await call(client, world, "manager", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == (204 if deleted else 409), resp.text
    texts, count = await _state(db_session, conversation_id)
    # Deleted: the range shrinks to the passage left, and its (dead) link stays; refused: nothing changes.
    assert (texts, count) == (([CUES[0][1], CUES[2][1]], 1) if deleted else ([c[1] for c in CUES], 1))


async def test_the_delete_check_runs_the_same_statements_whatever_the_links_point_at(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """None, a dead target and a live hidden one: the same statement, so its shape tells nothing of them."""
    from specivo.services.passage_link_hooks import PassageLinkHooks

    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await _trashed_page(db_session, world, client, number, 2)
    assert (await link(client, world, "manager", number, 3, _key(world, PRIVATE))).status_code == 201
    ids = list(
        await db_session.scalars(
            select(Passage.id).where(Passage.conversation_id == conversation_id).order_by(Passage.position)
        )
    )

    answers, shapes = [], []
    for passage_id in ids:
        with recorded_statements(db_session) as statements:
            answers.append(await PassageLinkHooks().has_links(db_session, passage_id))
        shapes.append(statements)
    assert answers == [False, False, True]
    assert len(shapes[0]) == 2 and shapes[1] == shapes[0] and shapes[2] == shapes[0]


# ---------------------------------------------------------------------------
# 6. A plain replace: held links to dead targets do not refuse it either
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dead", [_trashed_page, _wiki_off, _issues_off], ids=["page-in-the-trash", "wiki-off", "issue-tracking-off"]
)
async def test_a_transcript_linked_only_to_a_dead_target_is_replaced_without_force(
    client: AsyncClient, world: World, db_session: AsyncSession, dead: Callable[..., Awaitable[int]]
) -> None:
    """Nobody can see or unlink a dead target's link; a plain replace goes ahead and the link goes too."""
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    link_id = await dead(db_session, world, client, number, 2)
    assert await _link_ids(db_session, conversation_id) == {link_id}

    # meeting_only manages meetings but may not even change pages.
    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="meeting_only")
    assert resp.status_code == 201, resp.text
    assert resp.json()["replaced"] == len(CUES)
    assert await _state(db_session, conversation_id) == (["Replaced."], 0)


async def test_a_live_hidden_target_still_refuses_a_plain_replace_next_to_a_dead_one(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await _trashed_page(db_session, world, client, number, 2)
    assert (await link(client, world, "manager", number, 3, _key(world, PRIVATE))).status_code == 201
    before = await _state(db_session, conversation_id)

    # The author may not see the private issue: refused, and nothing names it.
    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."))
    assert resp.status_code == 409 and code(resp) == "transcript_has_links", resp.text
    _private_not_named(world, resp.text)
    assert await _state(db_session, conversation_id) == before
    # Forced, the author still may not remove a link to an item they may not see.
    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), force_links="true")
    assert resp.status_code == 403 and code(resp) == "transcript_links_not_removable", resp.text
    _private_not_named(world, resp.text)
    assert await _state(db_session, conversation_id) == before
    # The manager may: the forced replace removes both links.
    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="manager", force_links="true")
    assert resp.status_code == 201, resp.text
    assert await _state(db_session, conversation_id) == (["Replaced."], 0)


async def _restored(db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int) -> None:
    """A link to a page in the trash, then the page is restored: live again."""
    from specivo.services.wiki_service import WikiService

    link_id = await _trashed_page(db, w, client, number, passage)
    page_id = await db.scalar(select(PassageLink.target_wiki_page_id).where(PassageLink.id == link_id))
    await WikiService().restore_page(db, int(page_id or 0), project_id=w.project.id, actor=w.user("manager"))
    await db.commit()


async def _dead_and_visible(db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int) -> None:
    """A link to a page in the trash next to a live link the importer may see."""
    await _trashed_page(db, w, client, number, passage)
    assert (await link(client, w, "manager", number, passage + 1, _key(w, "Open"))).status_code == 201


@pytest.mark.parametrize("held", [_restored, _dead_and_visible], ids=["page-restored", "next-to-a-visible-link"])
async def test_a_live_target_refuses_a_plain_replace(
    client: AsyncClient, world: World, db_session: AsyncSession, held: Callable[..., Awaitable[None]]
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await held(db_session, world, client, number, 1)
    before = await _state(db_session, conversation_id)

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."))
    assert resp.status_code == 409 and code(resp) == "transcript_has_links", resp.text
    assert await _state(db_session, conversation_id) == before


async def test_the_replace_check_runs_one_statement_whatever_the_links_point_at(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """No link, a dead target only, a live hidden one: the same statement, so its shape tells nothing of them."""
    from specivo.services.passage_link_hooks import conversation_has_links

    conversations = []
    for passage in (None, 2, 3):
        number = await _meeting(client, world)
        if passage == 2:
            await _trashed_page(db_session, world, client, number, passage)
        elif passage == 3:
            assert (await link(client, world, "manager", number, passage, _key(world, PRIVATE))).status_code == 201
        conversations.append(await _conversation_id(db_session, world, number))

    answers, shapes = [], []
    for conversation_id in conversations:
        with recorded_statements(db_session) as statements:
            answers.append(await conversation_has_links(db_session, conversation_id))
        shapes.append(statements)
    assert answers == [False, False, True]
    assert len(shapes[0]) == 1 and shapes[1] == shapes[0] and shapes[2] == shapes[0]


# ---------------------------------------------------------------------------
# 7. A rule link without origin_detail is held: never neither held nor not held
# ---------------------------------------------------------------------------


async def test_a_rule_link_without_detail_blocks_the_delete(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Not the issue-key rule's (it always names itself), so the text does not make it again: it is held."""
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await rule_link_without_detail(db_session, conversation_id, 2, world.issues["Open"].id)
    before = await _state(db_session, conversation_id)

    resp = await call(client, world, "manager", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 409 and code(resp) == "passage_has_links", resp.text
    assert await _state(db_session, conversation_id) == before


async def test_a_rule_link_without_detail_refuses_a_plain_replace(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    await rule_link_without_detail(db_session, conversation_id, 2, world.issues["Open"].id)
    before = await _state(db_session, conversation_id)

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="manager")
    assert resp.status_code == 409 and code(resp) == "transcript_has_links", resp.text
    assert await _state(db_session, conversation_id) == before


async def test_the_held_live_and_dead_clauses_are_true_or_false_for_every_link(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Never NULL: a rule link without detail, and a link to a page in the trash (its issue column is empty)."""
    from specivo.services.passage_link_guards import _live_held, dead_held
    from specivo.services.passage_link_hooks import held_clause

    number = await _meeting(client, world)
    conversation_id = await _conversation_id(db_session, world, number)
    rule = await rule_link_without_detail(db_session, conversation_id, 2, world.issues["Open"].id)
    trashed = await _trashed_page(db_session, world, client, number, 3)

    async def clauses() -> dict[int, tuple[bool | None, ...]]:
        stmt = select(PassageLink.id, held_clause(), _live_held(), dead_held()).where(
            PassageLink.conversation_id == conversation_id
        )
        return {row[0]: tuple(row[1:]) for row in (await db_session.execute(stmt)).all()}

    assert await clauses() == {rule: (True, True, False), trashed: (True, False, True)}
    await _module_off(db_session, world, "issue_tracking")
    assert await clauses() == {rule: (True, False, True), trashed: (True, False, True)}
