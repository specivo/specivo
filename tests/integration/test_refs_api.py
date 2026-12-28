"""``POST /api/v1/refs/resolve/``: the ref check over REST, authenticated by API keys as a real client is.

The service has its own tests (``tests/services/test_ref_resolution.py``);
these check the route: the body, the order of the answers, the limit, that
an agent's key binds it to the person it works for, the audit row, the leaf
types and ``changed`` after transcript and wiki edits.
"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import RESOLVE_REFS_MAX
from specivo.models.meeting import MeetingParticipant
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.meeting_conversation import sync_access
from specivo.services.security_audit_service import AuditEvent
from specivo.services.wiki_service import WikiService
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.factories.meeting import PassageFactory, add_meeting
from tests.integration.meeting_world import World, add_issue, build_world, call
from tests.integration.ref_changes import backdate, edit_passage, meeting_by_number
from tests.integration.ref_leaves import MISSING_ATTACHMENT, SHA_OPEN, Leaves, add_leaves

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/refs/resolve/"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "RFA")
    await add_issue(db_session, w, "open")
    await add_issue(db_session, w, "private", private_by="author")
    restricted = await add_meeting(
        db_session, project_id=w.project.id, number=1, author_id=w.user("author").id, visibility="participants"
    )
    db_session.add(PassageFactory.build(conversation_id=restricted.conversation_id, project_id=w.project.id, number=1))
    # The agent is in the meeting; the person it works for (member) is not.
    db_session.add(MeetingParticipant(meeting_id=restricted.id, user_id=w.user("agent").id))
    await db_session.flush()
    await sync_access(db_session, restricted)
    await db_session.commit()
    return w


async def test_answers_in_order_with_since(client: AsyncClient, world: World) -> None:
    refs = ["RFA-1", "RFA-2", "RFA-999", "meeting:RFA/1#p1", "rfa-1", "tag:RFA/backend"]
    resp = await call(client, world, "author", "POST", URL, json={"refs": refs, "since": "2020-01-01T00:00:00Z"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["since"].startswith("2020-01-01T00:00:00")
    items = body["items"]
    assert [i["ref"] for i in items] == refs
    assert [i["visible"] for i in items] == [True, True, False, True, True, False]
    assert items[0]["url"] == "/issue/RFA-1/" and items[0]["changed"] is True and items[0]["current"] is None
    # Only another item ref is a correction; the same ref in another case is not.
    assert items[4]["current"] is None and items[4]["url"] == "/issue/RFA-1/"
    assert items[5]["error"] == "unknown_type"
    assert {k: v for k, v in items[2].items() if k != "ref"} == {
        "visible": False,
        "current": None,
        "url": None,
        "updated_at": None,
        "changed": None,
        "error": None,
    }


async def test_a_hidden_ref_answers_like_a_missing_one(client: AsyncClient, world: World) -> None:
    resp = await call(client, world, "member", "POST", URL, json={"refs": ["RFA-2", "RFA-999"]})
    hidden, missing = resp.json()["items"]
    assert {**hidden, "ref": None} == {**missing, "ref": None}


async def test_an_agent_key_is_bound_by_its_person(client: AsyncClient, world: World) -> None:
    refs = ["meeting:RFA/1", "meeting:RFA/1#p1"]
    agent = await call(client, world, "agent", "POST", URL, json={"refs": refs})
    assert [i["visible"] for i in agent.json()["items"]] == [False, False]
    author = await call(client, world, "author", "POST", URL, json={"refs": refs})
    assert [i["visible"] for i in author.json()["items"]] == [True, True]


async def test_the_batch_limit_and_an_empty_batch_are_refused(client: AsyncClient, world: World) -> None:
    too_many = await call(client, world, "author", "POST", URL, json={"refs": ["RFA-1"] * (RESOLVE_REFS_MAX + 1)})
    assert too_many.status_code == 422
    empty = await call(client, world, "author", "POST", URL, json={"refs": []})
    assert empty.status_code == 422


async def test_needs_a_signed_in_caller_while_anonymous_access_is_off(client: AsyncClient, world: World) -> None:
    resp = await call(client, world, None, "POST", URL, json={"refs": ["RFA-1"]})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# The audit row, files, commits and pull requests, and changed
# ---------------------------------------------------------------------------


@pytest.fixture
async def leaves(db_session: AsyncSession, world: World) -> Leaves:
    return await add_leaves(db_session, world, await meeting_by_number(db_session, world, 1))


async def test_a_call_writes_one_audit_row_with_the_count_only(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    refs = ["RFA-1", "RFA-2", "wiki:RFA/secret-plans"]
    resp = await call(client, world, "agent", "POST", URL, json={"refs": refs})
    assert resp.status_code == 200, resp.text
    rows = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type == AuditEvent.REFS_RESOLVED
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    [row] = rows
    assert row.user_id == world.user("agent").id
    assert row.details["source"] == "api" and row.details["count"] == 3
    assert "RFA" not in json.dumps(row.details) and "secret-plans" not in json.dumps(row.details)


async def test_a_refused_call_writes_no_audit_row(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    resp = await call(client, world, "author", "POST", URL, json={"refs": ["RFA-1"], "since": "last week"})
    assert resp.status_code == 422
    stmt = only_own_audit_rows(select(SecurityAuditLog)).where(SecurityAuditLog.event_type == AuditEvent.REFS_RESOLVED)
    assert (await db_session.execute(stmt)).scalars().all() == []


async def test_files_commits_and_pull_requests(client: AsyncClient, world: World, leaves: Leaves) -> None:
    refs = [leaves.ref("on_issue"), leaves.ref("on_private_issue"), f"commit:{SHA_OPEN[:12]}", leaves.ref("pr_private")]
    author = (await call(client, world, "author", "POST", URL, json={"refs": refs})).json()["items"]
    assert [i["visible"] for i in author] == [True] * 4
    assert author[0]["url"] == f"/api/v1/attachments/{leaves.on_issue.id}/download/"
    member = (await call(client, world, "member", "POST", URL, json={"refs": [*refs, MISSING_ATTACHMENT]})).json()
    hidden_file, missing_file = member["items"][1], member["items"][4]
    assert [i["visible"] for i in member["items"]] == [True, False, True, False, False]
    assert {**hidden_file, "ref": None} == {**missing_file, "ref": None}
    assert {**member["items"][3], "ref": None} == {**missing_file, "ref": None}


async def test_changed_follows_transcript_and_wiki_edits(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    author = world.user("author")
    meeting = await meeting_by_number(db_session, world, 1)
    page, _ = await WikiService().create_page(db_session, world.project.id, "Edited Page", "Body", author)
    await db_session.commit()
    await backdate(db_session, meeting, page)
    refs = ["meeting:RFA/1", "wiki:RFA/edited-page"]
    body = {"refs": refs, "since": "2021-01-01T00:00:00Z"}
    before = (await call(client, world, "author", "POST", URL, json=body)).json()["items"]
    assert [i["changed"] for i in before] == [False, False]
    await edit_passage(db_session, meeting, 1, author)
    await db_session.refresh(page)
    await WikiService().update_page(db_session, page.id, "New body", author, page.lock_version)
    await db_session.commit()
    await backdate(db_session, meeting)
    after = (await call(client, world, "author", "POST", URL, json=body)).json()["items"]
    assert [i["changed"] for i in after] == [True, True]
