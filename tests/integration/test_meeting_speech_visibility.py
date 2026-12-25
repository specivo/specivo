"""What each reader of a meeting sees of its speech jobs, on the page, in REST and through MCP.

Two rules (``specivo.services.speech.job_status``):

- **The service's details** (``error_message``, ``warnings``, ``models``,
  ``delivery_note``, the service's host; host and note in
  ``test_transcript_history_names``):
  only for a reader who holds ``manage_meetings`` (an agent only while the
  person it works for holds it too). Everyone else who may open the meeting
  gets the status, kind, result, error code and times, with those fields
  empty.
- **Who asked, by name** ("How was this transcript made" on the meeting
  page): only for members of the project and instance administrators (the
  rule of a transcript's history, ``meeting_participants.actors_out``); any
  other reader of a public project reads "a project member", and "an agent"
  for a service account. REST and MCP give ids only, and only to readers
  inside the project.

Readers: ``manager`` (Manager role), ``member`` (Viewer, a member without
``manage_meetings``), ``outsider`` (no membership, reading a public project
through the Non member role), ``admin`` (no membership), and two agents:
``agent_for_author`` (its person manages meetings) and ``agent`` (its person
is the Viewer ``member``).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.provenance import ORIGIN_AGENT, ORIGIN_PERSON
from specivo.models.role import NON_MEMBER_ROLE_NAME, Role, RoleBuiltin
from specivo.models.speech_job import SpeechJob
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.permission_service import clear_role_cache
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, build_world, call, create_meeting
from tests.integration.speech_jobs_world import meeting_of, settle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MODEL = "whisper-small (local)"
WARNING = "Diarization skipped: one speaker only"
ERROR_TEXT = "The decoder stopped at 00:12:05 near the words about the budget"
ERROR_CODE = "media_unreadable"
HTMX = {"HX-Request": "true"}

MANAGERS = ("manager", "admin")
READERS = ("member", "outsider")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    world = await build_world(db_session, "MSV")
    # A public project whose Non member role reads meetings: the outsider is a reader who is not a member.
    world.project.is_public = True
    role = await db_session.scalar(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    if role is None:
        role = Role(name=NON_MEMBER_ROLE_NAME, builtin=RoleBuiltin.NON_MEMBER, permissions=[])
        db_session.add(role)
    role.permissions = sorted({*(role.permissions or []), "view_issues", "view_meetings"})
    await db_session.commit()
    clear_role_cache(db_session)
    return world


async def _meeting_with_jobs(client: AsyncClient, db: AsyncSession, world: World) -> tuple[int, int, int]:
    """A meeting with an imported transcription (asked by an agent for ``author``) and a failed conversion."""
    number = int((await create_meeting(client, world, title="Budget review"))["number"])
    meeting = await meeting_of(db, world, number)
    now = datetime.now(UTC)
    common = {"project_id": world.project.id, "meeting_id": meeting.id, "delivery": "poll", "finished_at": now}
    made = SpeechJob(
        **common,
        kind="transcribe",
        status="succeeded",
        result="imported",
        imported_at=now,
        client_ref=uuid.uuid4().hex,
        options={"language": "th"},
        models=[MODEL],
        warnings=[WARNING],
        origin=ORIGIN_AGENT,
        created_by_id=world.user("agent_for_author").id,
        created_on_behalf_of_id=world.user("author").id,
    )
    failed = SpeechJob(
        **common,
        kind="convert",
        status="failed",
        client_ref=uuid.uuid4().hex,
        error_code=ERROR_CODE,
        error_message=ERROR_TEXT,
        warnings=[WARNING],
        origin=ORIGIN_PERSON,
        created_by_id=world.user("author").id,
    )
    db.add_all([made, failed])
    await db.commit()
    await settle(db, world)
    return number, made.id, failed.id


def _speech_url(world: World, number: int) -> str:
    return f"{world.base}{number}/speech/"


def _page(world: World, number: int) -> str:
    return f"/projects/{world.project.key}/meetings/{number}/"


async def _panel(client: AsyncClient, world: World, who: str, number: int) -> str:
    headers = await browser_headers(client, world.user(who).login)
    resp = await client.get(_page(world, number) + "speech/", headers={**headers, **HTMX})
    assert resp.status_code == 200, resp.text
    return resp.text


def _requester(panel: str) -> str:
    found = re.search(r'data-testid="speech-made-requester">(.*?)</dd>', panel, re.DOTALL)
    assert found, panel
    return " ".join(found.group(1).split())


def _assert_details(job: dict, *, shown: bool) -> None:
    if shown:
        assert job["models"] == [MODEL] or job["kind"] == "convert"
        assert job["warnings"] == [WARNING]
        if job["kind"] == "convert":
            assert job["error_message"] == ERROR_TEXT
    else:
        assert job["models"] == [] and job["warnings"] == [] and job["error_message"] is None
    # What every reader gets.
    assert job["status"] in ("succeeded", "failed") and job["submitted_at"] and job["finished_at"]
    if job["kind"] == "convert":
        assert job["error_code"] == ERROR_CODE


# ---------------------------------------------------------------------------
# Meeting page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["manager", "member", "admin"])
async def test_members_and_admins_see_who_asked_by_name(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    number, _made, _failed = await _meeting_with_jobs(client, db_session, world)
    panel = await _panel(client, world, who, number)
    agent, author = world.user("agent_for_author").display_name, world.user("author").display_name
    assert _requester(panel) == f"{agent}, for {author}"


async def test_a_reader_who_is_not_a_member_sees_roles_not_names(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number, _made, _failed = await _meeting_with_jobs(client, db_session, world)
    panel = await _panel(client, world, "outsider", number)
    assert 'data-testid="speech-made"' in panel
    assert _requester(panel) == "an agent, for a project member"
    for name in ("agent_for_author", "author"):
        assert world.user(name).display_name not in panel


@pytest.mark.parametrize("who", ["manager", "member", "outsider", "admin"])
async def test_only_meeting_managers_see_the_services_details_on_the_page(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    number, _made, _failed = await _meeting_with_jobs(client, db_session, world)
    panel = await _panel(client, world, who, number)
    manages = who in MANAGERS
    assert (MODEL in panel) is manages
    assert (WARNING in panel) is manages
    assert (ERROR_TEXT in panel) is manages
    assert ERROR_CODE in panel  # the code, for every reader


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["manager", "member", "outsider", "admin", "agent_for_author", "agent"])
async def test_the_rest_status_gives_the_services_details_to_meeting_managers_only(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    number, made_id, failed_id = await _meeting_with_jobs(client, db_session, world)
    # ``agent`` holds manage_meetings itself, but the person it works for (a Viewer) does not.
    shown = who in (*MANAGERS, "agent_for_author")

    resp = await call(client, world, who, "GET", _speech_url(world, number))
    assert resp.status_code == 200, resp.text
    jobs = {job["id"]: job for job in resp.json()["jobs"]}
    assert set(jobs) == {made_id, failed_id}
    for job in jobs.values():
        _assert_details(job, shown=shown)
    # Ids only, never names; and the ids only for readers inside the project.
    inside = who != "outsider"
    assert jobs[made_id]["requested_by_id"] == (world.user("agent_for_author").id if inside else None)
    assert jobs[made_id]["on_behalf_of_id"] == (world.user("author").id if inside else None)
    assert world.user("author").display_name not in resp.text

    for job_id in (made_id, failed_id):
        one = await call(client, world, who, "GET", f"{_speech_url(world, number)}jobs/{job_id}/")
        assert one.status_code == 200, one.text
        _assert_details(one.json(), shown=shown)


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


async def _mcp_status(db: AsyncSession, world: World, who: str, number: int) -> str:
    from specivo.mcp.tools.meeting_speech import _meeting_speech

    user = world.user(who)
    principal = (
        ActingPrincipal(actor_id=user.id, on_behalf_of_id=user.works_for_id) if user.is_service_account else None
    )
    with acting_principal.bound(principal):
        return await _meeting_speech(db, user, f"meeting:{world.project.key}/{number}", "status")


@pytest.mark.parametrize("who", ["manager", "member", "outsider", "admin", "agent_for_author", "agent"])
async def test_the_mcp_status_gives_the_services_details_to_meeting_managers_only(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    number, made_id, failed_id = await _meeting_with_jobs(client, db_session, world)
    shown = who in (*MANAGERS, "agent_for_author")

    status = await _mcp_status(db_session, world, who, number)
    assert f"#{made_id} transcribe succeeded" in status and f"#{failed_id} convert failed" in status
    assert f"error={ERROR_CODE}" in status
    assert (f"models: {MODEL}" in status) is shown
    assert ("service warning(s)" in status) is shown
    assert ERROR_TEXT not in status
    for name in ("agent_for_author", "author"):
        assert world.user(name).display_name not in status
