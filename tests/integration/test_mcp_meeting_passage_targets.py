"""Passage links over MCP to targets outside the meeting's project: a project-limited key, and an agent's person.

The REST tests of passage links cover the service paths; these call
``specivo_link_passage`` (the MCP entry point) and compare each refusal with
the REST answer for the same caller and target. World
(``meeting_world``, prefix ``MPT``): a restricted meeting of ``MPT`` whose
participants are:

- ``limited``: Editor (with ``add_issues``) in ``MPT`` and a writer in
  ``MPTB``, with a key limited to ``MPT``: the meeting is in reach, the other
  project is not, so a target there is "not found" (REST 404), as is an issue
  created there. ``limited_full``, an unlimited key of the same person, is the
  positive control;
- ``agent_for_deleter``: works for ``deleter`` (Deleter in ``MPT``, a viewer
  in ``MPTB``) and is itself a writer in ``MPTB``. It sees a private issue of
  ``MPTB`` that it wrote and its person does not: "not found" (REST 404). An
  issue the person sees but may not edit, and an issue created in ``MPTB``
  (the person lacks ``add_issues`` there): 403 with the person's message
  (REST 403 ``on_behalf_of_not_permitted``).

Every refusal leaves the meeting's links and the other project's issues as
they were, read back through the services.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.meeting_passages import specivo_link_passage
from specivo.mcp.register.meetings import specivo_create_meeting, specivo_import_transcript
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.role import Role
from specivo.services import passage_link_reads
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.user import UserFactory
from tests.integration.mcp_meeting_world import audit_rows, call, refused_fresh, use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world, join
from tests.integration.meeting_world import call as rest_call
from tests.integration.passage_link_helpers import link

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

REF = "meeting:MPT/1"
PHRASE = "Cobalt harbour schedule"
TRANSCRIPT = f"Nok Sriwan: The {PHRASE} moves to Friday.\nAlex Kim: Agreed.\n"
PERSON_REFUSED = "The person this agent works for may not make this change."


async def _role(db: AsyncSession, name: str, permissions: list[str]) -> Role:
    role = Role(name=name, permissions=permissions, builtin=0, issues_visibility="default")
    db.add(role)
    await db.flush()
    return role


async def _other_issue(db: AsyncSession, w: World, name: str, author: str, *, private: bool = False) -> Issue:
    """An issue of ``MPTB``, numbered after the ones already there."""
    seq = (w.other.issue_sequence or 0) + 1
    issue = IssueFactory.build(
        project_id=w.other.id,
        project_key=w.other.key,
        sequence_number=seq,
        tracker_id=w.tracker_id,
        status_id=w.status_id,
        priority_id=w.priority_id,
        author_id=w.user(author).id,
        subject=f"{name} subject",
        is_private=private,
    )
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    w.other.issue_sequence = seq
    await db.commit()
    w.issues[name] = issue
    return issue


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    w = await build_world(db, "MPT")
    for name in ("MPT Editor", "MPT Deleter"):
        role = (await db.execute(select(Role).where(Role.name == name))).scalar_one()
        role.permissions = [*role.permissions, "add_issues"]
    viewer_b = await _role(db, "MPTB viewer", ["view_issues", "view_meetings"])
    writer_b = await _role(
        db, "MPTB writer", ["view_issues", "add_issues", "edit_issues", "view_meetings", "manage_meetings"]
    )
    editor = (await db.execute(select(Role).where(Role.name == "MPT Editor"))).scalar_one()

    limited = UserFactory.build(login="mpt_limited", display_name="MPT limited", status="active")
    db.add(limited)
    await db.flush()
    await join(db, limited, w.project, editor)
    await join(db, limited, w.other, writer_b)
    service = ApiKeyService()
    _key, w.keys["limited"] = await service.create_key(
        db, limited.id, "mpt-limited", scopes={"projects": [w.project.id]}, check_scope_access=False
    )
    _key, w.keys["limited_full"] = await service.create_key(db, limited.id, "mpt-limited-full")
    w.users["limited"] = w.users["limited_full"] = limited

    await join(db, w.user("deleter"), w.other, viewer_b)
    await join(db, w.user("agent_for_deleter"), w.other, writer_b)
    await db.commit()
    clear_role_cache(db)

    await _other_issue(db, w, "Open", "manager")
    await _other_issue(db, w, "Agent's own", "agent_for_deleter", private=True)
    await call(
        w,
        "author",
        specivo_create_meeting,
        project_key="MPT",
        title="Harbour planning",
        starts_at="2026-12-03T10:00",
        timezone="Asia/Bangkok",
        visibility="participants",
        participants=[w.user(n).login for n in ("limited", "deleter", "agent_for_deleter")],
    )
    await call(w, "author", specivo_import_transcript, ref=REF, content=TRANSCRIPT, dry_run=False)
    return w


def _key(w: World, name: str) -> str:
    return f"{w.other.key}-{w.issues[name].sequence_number}"


async def _state(db: AsyncSession, w: World) -> tuple[int, int]:
    """The meeting's passage links (as its author reads them) and the issues of ``MPTB``."""
    meeting = await db.scalar(
        select(Meeting).where(Meeting.project_id == w.project.id).execution_options(populate_existing=True)
    )
    assert meeting is not None
    _links, links = await passage_link_reads.links_for_reader(db, meeting, w.user("author"))
    issues = int(await db.scalar(select(func.count(Issue.id)).where(Issue.project_id == w.other.id)) or 0)
    return links, issues


async def _rest_create(client: AsyncClient, w: World, who: str) -> int:
    body = {"subject": "Elsewhere", "tracker_id": w.tracker_id, "project_key": w.other.key, "parts": [{"from": 1}]}
    resp = await rest_call(client, w, who, "POST", f"{w.base}1/excerpt-issue/", json=body)
    return resp.status_code


def _code(resp: Any) -> str | None:
    body = resp.json()
    errors = body.get("errors") if isinstance(body, dict) else None
    return errors[0].get("code") if errors else body.get("code")


async def test_a_key_limited_to_the_meetings_project_reaches_no_target_and_creates_nothing_elsewhere(
    world: World, db_session: AsyncSession, client: AsyncClient
) -> None:
    w = world
    before = await _state(db_session, w)
    target = _key(w, "Open")
    linked = await refused_fresh(
        db_session, w, "limited", specivo_link_passage, ref=REF, number=1, op="link", target_ref=target
    )
    assert "not found" in linked and "Open subject" not in linked, linked
    created = await refused_fresh(
        db_session,
        w,
        "limited",
        specivo_link_passage,
        ref=REF,
        number=1,
        op="create_issue",
        subject="Elsewhere",
        tracker="MPT Task",
        project_key=w.other.key,
    )
    assert "not found" in created and w.other.name not in created, created
    assert await _state(db_session, w) == before
    # REST answers the same key alike.
    assert (await link(client, w, "limited", 1, 1, target)).status_code == 404
    assert await _rest_create(client, w, "limited") == 404
    assert await _state(db_session, w) == before

    # Positive control: the same person's unlimited key reaches both.
    done = await call(w, "limited_full", specivo_link_passage, ref=REF, number=1, op="link", target_ref=target)
    assert done.startswith(f"Linked p1 of {REF}."), done
    made = await call(
        w,
        "limited_full",
        specivo_link_passage,
        ref=REF,
        number=2,
        op="create_issue",
        subject="Elsewhere",
        tracker="MPT Task",
        project_key=w.other.key,
    )
    assert made.startswith(f"Created {w.other.key}-3 from p2 of {REF}"), made


async def test_an_agent_sees_a_target_its_person_does_not_and_is_answered_not_found(
    world: World, db_session: AsyncSession, client: AsyncClient
) -> None:
    w = world
    before = await _state(db_session, w)
    hidden = _key(w, "Agent's own")
    message = await refused_fresh(
        db_session, w, "agent_for_deleter", specivo_link_passage, ref=REF, number=1, op="link", target_ref=hidden
    )
    assert "not found" in message and "Agent's own subject" not in message, message
    assert await _state(db_session, w) == before
    assert (await link(client, w, "agent_for_deleter", 1, 1, hidden)).status_code == 404
    assert await _state(db_session, w) == before


async def test_an_agent_whose_person_sees_but_may_not_edit_the_target_is_refused_with_the_persons_reason(
    world: World, db_session: AsyncSession, client: AsyncClient
) -> None:
    w = world
    before = await _state(db_session, w)
    target = _key(w, "Open")
    message = await refused_fresh(
        db_session, w, "agent_for_deleter", specivo_link_passage, ref=REF, number=1, op="link", target_ref=target
    )
    assert PERSON_REFUSED in message, message
    resp = await link(client, w, "agent_for_deleter", 1, 1, target)
    assert resp.status_code == 403 and _code(resp) == "on_behalf_of_not_permitted", resp.text
    assert await _state(db_session, w) == before


async def test_an_agent_may_not_create_an_issue_where_its_person_lacks_add_issues(
    world: World, db_session: AsyncSession, client: AsyncClient
) -> None:
    w = world
    before = await _state(db_session, w)
    message = await refused_fresh(
        db_session,
        w,
        "agent_for_deleter",
        specivo_link_passage,
        ref=REF,
        number=1,
        op="create_issue",
        subject="Elsewhere",
        tracker="MPT Task",
        project_key=w.other.key,
    )
    assert PERSON_REFUSED in message, message
    assert await _state(db_session, w) == before
    rows = await audit_rows(db_session, w.user("agent_for_deleter").id, "on_behalf_of_refused")
    assert rows and {r.project_id for r in rows} == {w.other.id}
    assert all(r.details["on_behalf_of"] == w.user("deleter").id for r in rows)
    assert await _rest_create(client, w, "agent_for_deleter") == 403
    assert await _state(db_session, w) == before
    # The agent itself may: the same call into the meeting's own project, where the person may add issues.
    made = await call(
        w,
        "agent_for_deleter",
        specivo_link_passage,
        ref=REF,
        number=1,
        op="create_issue",
        subject="At home",
        tracker="MPT Task",
    )
    assert made.startswith(f"Created MPT-1 from p1 of {REF}"), made
