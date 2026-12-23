"""Held passage links to dead targets that a passage delete or a transcript replace removes are audited.

A dead target is a wiki page in the trash or an item of a project whose
module is off. Nobody can unlink such a link, so a delete or a replace
removes it without a check (``passage_link_guards``); one security audit row,
``meeting_passage_links_dropped``, records which links went, their targets
and who removed them. Administrators read it; the passage revision and every
reader-visible answer show nothing of it. Driven as the non-admin users of
``meeting_world`` with API keys.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.audit_hold import drain
from specivo.mcp.register.meeting_passages import specivo_edit_passage
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration import mcp_meeting_world
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import import_transcript, link, rule_link_without_detail, stored_part

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EVENT = "meeting_passage_links_dropped"
CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "The rollout plan needs one more review before Friday."),
    ("Alex Kim", "Then we ship on Monday."),
)
PAGE_TITLE = "Old rollout notes"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "PDA")
    await add_issue(db_session, w, "Open")
    return w


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _meeting(client: AsyncClient, w: World) -> int:
    number = int((await create_meeting(client, w))["number"])
    resp = await import_transcript(client, w, number, *CUES)
    assert resp.status_code == 201, resp.text
    return number


async def _meeting_id(db: AsyncSession, w: World, number: int) -> int:
    found = await db.scalar(select(Meeting.id).where(Meeting.project_id == w.project.id, Meeting.number == number))
    return int(found or 0)


async def _module_off(db: AsyncSession, w: World, module: str) -> None:
    await db.execute(
        delete(EnabledModule).where(EnabledModule.project_id == w.project.id, EnabledModule.name == module)
    )
    await db.commit()


async def _page(
    db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int, **body: Any
) -> tuple[int, int]:
    """A wiki page the manager links passage *passage* (*body*: a span) to: ``(link id, page id)``."""
    from specivo.services.wiki_service import WikiService

    page, _content = await WikiService().create_page(db, w.project.id, PAGE_TITLE, "Notes", w.user("manager"))
    await db.commit()
    made = await link(client, w, "manager", number, passage, f"wiki:{w.project.key}/{page.slug}", **body)
    assert made.status_code == 201, made.text
    return int(made.json()["id"]), page.id


async def _trashed_page(
    db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int, **body: Any
) -> dict:
    """A link to a page the manager then moves to the trash."""
    from specivo.services.wiki_service import WikiService

    link_id, page_id = await _page(db, w, client, number, passage, **body)
    await WikiService().delete_page(db, page_id, w.user("manager"))
    await db.commit()
    return {"id": link_id, "kind": "wiki_page", "target_id": page_id, "project_id": w.project.id}


async def _wiki_off(db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int) -> dict:
    """A link to a live page, then the project's wiki goes off."""
    link_id, page_id = await _page(db, w, client, number, passage)
    await _module_off(db, w, "wiki")
    return {"id": link_id, "kind": "wiki_page", "target_id": page_id, "project_id": w.project.id}


async def _issues_off(db: AsyncSession, w: World, client: AsyncClient, number: int, passage: int) -> dict:
    """A link to an issue, then the project's issue tracking goes off."""
    made = await link(client, w, "manager", number, passage, _key(w, "Open"))
    assert made.status_code == 201, made.text
    await _module_off(db, w, "issue_tracking")
    return {"id": int(made.json()["id"]), "kind": "issue", "target_id": w.issues["Open"].id, "project_id": w.project.id}


DEAD = pytest.mark.parametrize(
    "dead", [_trashed_page, _wiki_off, _issues_off], ids=["page-in-the-trash", "wiki-off", "issue-tracking-off"]
)


async def _events(db: AsyncSession) -> list[SecurityAuditLog]:
    """The test's own ``meeting_passage_links_dropped`` rows, oldest first (rows held by a tool call included)."""
    await drain()
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == EVENT).order_by(SecurityAuditLog.id)
    return list((await db.execute(only_own_audit_rows(stmt))).scalars())


def _expect(row: SecurityAuditLog, w: World, who: str, meeting_id: int, number: int, trigger: str) -> dict[str, Any]:
    """Check the row's columns; its details for the caller to compare."""
    assert row.user_id == w.user(who).id
    assert (row.resource_type, row.resource_id, row.project_id) == ("meeting", meeting_id, w.project.id)
    assert row.details["trigger"] == trigger and row.details["number"] == number
    # Admin-only: no agent session names the row, so no agent session timeline lists it.
    assert row.agent_session_id is None
    return dict(row.details)


# ---------------------------------------------------------------------------
# 1. A passage delete
# ---------------------------------------------------------------------------


@DEAD
async def test_a_delete_audits_the_dead_link_it_removes(
    client: AsyncClient, world: World, db_session: AsyncSession, dead: Callable[..., Awaitable[dict]]
) -> None:
    number = await _meeting(client, world)
    dropped = await dead(db_session, world, client, number, 2)

    # meeting_only manages meetings but may not change issues or pages.
    resp = await call(client, world, "meeting_only", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 204, resp.text

    (row,) = await _events(db_session)
    details = _expect(row, world, "meeting_only", await _meeting_id(db_session, world, number), number, "delete")
    assert details["links"] == [dropped]
    assert "on_behalf_of" not in details and "autonomous" not in details


async def test_a_delete_shrinks_a_dead_range_ending_on_the_passage_and_audits_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    made = await link(client, world, "manager", number, 1, _key(world, "Open"), end_number=2)
    assert made.status_code == 201, made.text
    await _module_off(db_session, world, "issue_tracking")

    resp = await call(client, world, "manager", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 204, resp.text
    # The range keeps its first passage, so the link is not removed and there is nothing to audit.
    assert await _events(db_session) == []
    stored = await stored_part(db_session, int(made.json()["id"]))
    assert (stored.passage_number, stored.end_passage_id) == (1, None)


async def test_a_delete_that_removes_no_dead_link_writes_no_event(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Nothing linked, and a rejected link to a dead target (it blocked nothing): no row."""
    number = await _meeting(client, world)
    dropped = await _trashed_page(db_session, world, client, number, 3)
    await db_session.execute(update(PassageLink).where(PassageLink.id == dropped["id"]).values(rejected_at=func.now()))
    await db_session.commit()

    for passage in (1, 3):
        resp = await call(client, world, "meeting_only", "DELETE", f"{world.base}{number}/passages/{passage}/")
        assert resp.status_code == 204, resp.text
    assert await db_session.scalar(select(PassageLink.id).where(PassageLink.id == dropped["id"])) is None
    assert await _events(db_session) == []


async def test_a_refused_delete_writes_no_event(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    """A dead link next to a live one: the delete is refused, nothing is removed, nothing is audited."""
    number = await _meeting(client, world)
    await _trashed_page(db_session, world, client, number, 2)
    assert (await link(client, world, "manager", number, 2, _key(world, "Open"))).status_code == 201

    resp = await call(client, world, "manager", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 409, resp.text
    assert await _events(db_session) == []


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_the_tool_delete_by_an_agent_names_its_person(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    dropped = await _trashed_page(db_session, world, client, number, 2)

    await mcp_meeting_world.call(
        world,
        "agent_for_meeting_only",
        specivo_edit_passage,
        ref=f"meeting:{world.project.key}/{number}",
        number=2,
        op="delete",
    )

    (row,) = await _events(db_session)
    meeting_id = await _meeting_id(db_session, world, number)
    details = _expect(row, world, "agent_for_meeting_only", meeting_id, number, "delete")
    assert details["links"] == [dropped]
    assert details["on_behalf_of"] == world.user("meeting_only").id


async def test_a_merge_keeps_the_dead_link_and_writes_no_event(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """A merge moves the second passage's links to the first: nothing is removed, nothing audited."""
    number = await _meeting(client, world)
    dropped = await _trashed_page(db_session, world, client, number, 2, span_start=0, span_end=7)

    resp = await call(
        client, world, "meeting_only", "POST", f"{world.base}{number}/passages/1/merge/", json={"force": True}
    )
    assert resp.status_code == 200, resp.text
    assert (await stored_part(db_session, dropped["id"])).passage_number == 1
    assert await _events(db_session) == []


# ---------------------------------------------------------------------------
# 2. A transcript replace, plain or forced
# ---------------------------------------------------------------------------


@DEAD
async def test_a_plain_replace_audits_the_dead_link_it_removes(
    client: AsyncClient, world: World, db_session: AsyncSession, dead: Callable[..., Awaitable[dict]]
) -> None:
    number = await _meeting(client, world)
    dropped = await dead(db_session, world, client, number, 2)

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="meeting_only")
    assert resp.status_code == 201, resp.text

    (row,) = await _events(db_session)
    details = _expect(row, world, "meeting_only", await _meeting_id(db_session, world, number), number, "replace")
    assert details["links"] == [dropped]


async def test_a_forced_replace_audits_only_the_dead_links(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The live link the manager may remove is not in the row; the dead one is."""
    number = await _meeting(client, world)
    dropped = await _trashed_page(db_session, world, client, number, 2)
    assert (await link(client, world, "manager", number, 3, _key(world, "Open"))).status_code == 201

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="manager", force_links="true")
    assert resp.status_code == 201, resp.text

    (row,) = await _events(db_session)
    details = _expect(row, world, "manager", await _meeting_id(db_session, world, number), number, "replace")
    assert details["links"] == [dropped]


async def test_a_replace_of_many_dead_links_writes_a_row_per_batch(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import passage_link_audit

    monkeypatch.setattr(passage_link_audit, "LINKS_PER_ROW", 1)
    number = await _meeting(client, world)
    first = await _issues_off_after(db_session, world, client, number)

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="meeting_only")
    assert resp.status_code == 201, resp.text
    rows = await _events(db_session)
    assert [row.details["links"] for row in rows] == [[entry] for entry in first]
    assert {row.details["trigger"] for row in rows} == {"replace"}


async def _issues_off_after(db: AsyncSession, w: World, client: AsyncClient, number: int) -> list[dict]:
    """Passages 1 and 3 linked to an issue, then issue tracking goes off: two dead links, by id."""
    made = []
    for passage in (1, 3):
        resp = await link(client, w, "manager", number, passage, _key(w, "Open"))
        assert resp.status_code == 201, resp.text
        made.append(int(resp.json()["id"]))
    await _module_off(db, w, "issue_tracking")
    target = {"kind": "issue", "target_id": w.issues["Open"].id, "project_id": w.project.id}
    return [{"id": link_id, **target} for link_id in sorted(made)]


async def test_a_replace_that_removes_no_dead_link_writes_no_event(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    assert (await link(client, world, "manager", number, 3, _key(world, "Open"))).status_code == 201

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="manager", force_links="true")
    assert resp.status_code == 201, resp.text
    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced again."), who="manager")
    assert resp.status_code == 201, resp.text
    assert await _events(db_session) == []


@pytest.mark.parametrize("trigger", ["delete", "replace"])
async def test_a_rule_link_without_detail_to_a_dead_target_is_audited(
    client: AsyncClient, world: World, db_session: AsyncSession, trigger: str
) -> None:
    """Not the issue-key rule's, so held: removed with its dead target, it gets its row like any held link."""
    number = await _meeting(client, world)
    meeting_id = await _meeting_id(db_session, world, number)
    conversation_id = await db_session.scalar(select(Meeting.conversation_id).where(Meeting.id == meeting_id))
    link_id = await rule_link_without_detail(db_session, int(conversation_id or 0), 2, world.issues["Open"].id)
    await _module_off(db_session, world, "issue_tracking")

    if trigger == "delete":
        resp = await call(client, world, "meeting_only", "DELETE", f"{world.base}{number}/passages/2/")
        assert resp.status_code == 204, resp.text
    else:
        resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), who="meeting_only")
        assert resp.status_code == 201, resp.text

    (row,) = await _events(db_session)
    details = _expect(row, world, "meeting_only", meeting_id, number, trigger)
    target = {"kind": "issue", "target_id": world.issues["Open"].id, "project_id": world.project.id}
    assert details["links"] == [{"id": link_id, **target}]


# ---------------------------------------------------------------------------
# 3. Readers see nothing of it
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_the_revision_and_the_answers_show_nothing_of_the_dropped_links(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    dropped = await _trashed_page(db_session, world, client, number, 2)

    message = await mcp_meeting_world.call(
        world,
        "agent_for_meeting_only",
        specivo_edit_passage,
        ref=f"meeting:{world.project.key}/{number}",
        number=2,
        op="delete",
    )
    assert len(await _events(db_session)) == 1

    revisions = await call(client, world, "member", "GET", f"{world.base}{number}/revisions/")
    assert revisions.status_code == 200, revisions.text
    (delete_row,) = [r for r in revisions.json()["items"] if r["action"] == "delete"]
    assert not [key for key in delete_row["details"] or {} if "link" in key], delete_row
    passages = await call(client, world, "member", "GET", f"{world.base}{number}/passages/")
    assert passages.status_code == 200, passages.text
    assert dropped["id"] not in (delete_row["details"] or {}).values(), delete_row
    for text in (revisions.text, passages.text, message):
        assert PAGE_TITLE not in text and EVENT not in text and "links_dropped" not in text, text
