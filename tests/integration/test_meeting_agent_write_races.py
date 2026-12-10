"""An agent's write is checked for the person it acts for at the moment of the write, not only before it.

``deleter`` (P) and their agent ``agent_for_deleter`` are both participants
of a restricted meeting, so the agent may change it for P. The test holds
the agent's request right after its first check (``meeting_access.guard``)
and, meanwhile, takes P's sight of the meeting away: P is dropped from the
participants, or an open meeting is made restricted without P. The write
must then be refused, with nothing written and neither the meeting's title
nor anything else of it in the body. A control changes nothing and the write
goes through, so the hook is known to run.

The test connection is shared by the request and the test (savepoints), so
the change lands inside the request's transaction: this proves that the
check runs again between the first check and the write, as it would see a
change committed meanwhile under READ COMMITTED. That a concurrent writer
cannot slip in after that re-check rests on the meeting's row lock
(``meeting_access.lock_meeting``), which these tests cannot observe.

Also: a meeting's version must be one the person can see too, not only the
agent's account.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting, MeetingLink, MeetingParticipant
from specivo.models.role import Role
from specivo.services import meeting_access, meeting_link_service, meeting_service, meeting_visibility
from specivo.services.permission_service import clear_role_cache
from tests.factories.version import VersionFactory
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TITLE = "Vendor exit plan"
AGENT = "agent_for_deleter"
PERSON = "deleter"

Change = Callable[[AsyncSession, World, int], Awaitable[None]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MWR")


async def _drop_person(db: AsyncSession, world: World, meeting_id: int) -> None:
    await db.execute(
        delete(MeetingParticipant).where(
            MeetingParticipant.meeting_id == meeting_id, MeetingParticipant.user_id == world.user(PERSON).id
        )
    )


async def _make_restricted(db: AsyncSession, world: World, meeting_id: int) -> None:
    await db.execute(update(Meeting).where(Meeting.id == meeting_id).values(visibility="participants"))


async def _nothing(db: AsyncSession, world: World, meeting_id: int) -> None:
    return None


async def _meeting_for(client: AsyncClient, world: World, change: Change) -> dict:
    """A meeting the agent may change for P until *change* runs."""
    agent = {"user_id": world.user(AGENT).id}
    if change is _make_restricted:
        return await create_meeting(client, world, title=TITLE, participants=[agent])
    return await create_meeting(
        client, world, title=TITLE, visibility="participants", participants=[agent, {"user_id": world.user(PERSON).id}]
    )


def _hold_after_first_check(
    monkeypatch: pytest.MonkeyPatch, module: object, db: AsyncSession, world: World, meeting_id: int, change: Change
) -> list[bool]:
    """Run *change* right after the first ``guard`` of the request in *module*; the flag says it ran."""
    real = module.guard  # type: ignore[attr-defined]
    ran: list[bool] = []

    async def held(*args: object, **kwargs: object) -> None:
        await real(*args, **kwargs)
        if not ran:
            ran.append(True)
            await change(db, world, meeting_id)
            await db.commit()

    monkeypatch.setattr(module, "guard", held)
    return ran


async def _links(db: AsyncSession, meeting_id: int) -> int:
    return int(
        await db.scalar(select(func.count()).select_from(MeetingLink).where(MeetingLink.meeting_id == meeting_id)) or 0
    )


CHANGES = [
    pytest.param(_drop_person, False, id="person-dropped"),
    pytest.param(_make_restricted, False, id="made-restricted"),
    pytest.param(_nothing, True, id="control"),
]


@pytest.mark.parametrize(("change", "allowed"), CHANGES)
async def test_an_update_is_refused_when_the_person_loses_the_meeting_meanwhile(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Change,
    allowed: bool,
) -> None:
    meeting = await _meeting_for(client, world, change)
    ran = _hold_after_first_check(monkeypatch, meeting_service, db_session, world, meeting["id"], change)
    resp = await call(
        client,
        world,
        AGENT,
        "PATCH",
        f"{world.base}{meeting['number']}/",
        json={"lock_version": meeting["lock_version"], "title": "Renamed by the agent"},
    )
    assert ran
    stored = await db_session.scalar(select(Meeting.title).where(Meeting.id == meeting["id"]))
    if allowed:
        assert resp.status_code == 200, resp.text
        assert stored == "Renamed by the agent"
        return
    assert resp.status_code in (403, 404), resp.text
    assert TITLE not in resp.text
    assert stored == TITLE


@pytest.mark.parametrize(("change", "allowed"), CHANGES)
async def test_a_delete_is_refused_when_the_person_loses_the_meeting_meanwhile(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Change,
    allowed: bool,
) -> None:
    meeting = await _meeting_for(client, world, change)
    ran = _hold_after_first_check(monkeypatch, meeting_service, db_session, world, meeting["id"], change)
    resp = await call(client, world, AGENT, "DELETE", f"{world.base}{meeting['number']}/")
    assert ran
    left = await db_session.scalar(select(func.count()).select_from(Meeting).where(Meeting.id == meeting["id"]))
    if allowed:
        assert resp.status_code == 204, resp.text
        assert left == 0
        return
    assert resp.status_code in (403, 404), resp.text
    assert TITLE not in resp.text
    assert left == 1
    still = await call(client, world, "author", "GET", f"{world.base}{meeting['number']}/")
    assert still.status_code == 200 and still.json()["title"] == TITLE


@pytest.mark.parametrize(("change", "allowed"), CHANGES)
async def test_attaching_is_refused_when_the_person_loses_the_meeting_meanwhile(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Change,
    allowed: bool,
) -> None:
    meeting = await _meeting_for(client, world, change)
    issue = await add_issue(db_session, world, "Follow-up")
    ran = _hold_after_first_check(monkeypatch, meeting_link_service, db_session, world, meeting["id"], change)
    resp = await call(
        client,
        world,
        AGENT,
        "POST",
        f"{world.base}{meeting['number']}/links/",
        json={"target": f"{world.project.key}-{issue.sequence_number}"},
    )
    assert ran
    if allowed:
        assert resp.status_code == 201, resp.text
        assert await _links(db_session, meeting["id"]) == 1
        return
    assert resp.status_code in (403, 404), resp.text
    assert TITLE not in resp.text
    assert await _links(db_session, meeting["id"]) == 0


@pytest.mark.parametrize(("change", "allowed"), CHANGES)
async def test_detaching_is_refused_when_the_person_loses_the_meeting_meanwhile(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Change,
    allowed: bool,
) -> None:
    meeting = await _meeting_for(client, world, change)
    issue = await add_issue(db_session, world, "Follow-up")
    base = f"{world.base}{meeting['number']}/links/"
    attached = await call(
        client, world, "author", "POST", base, json={"target": f"{world.project.key}-{issue.sequence_number}"}
    )
    assert attached.status_code == 201, attached.text
    ran = _hold_after_first_check(monkeypatch, meeting_link_service, db_session, world, meeting["id"], change)
    resp = await call(client, world, AGENT, "DELETE", f"{base}{attached.json()['id']}/")
    assert ran
    if allowed:
        assert resp.status_code == 204, resp.text
        assert await _links(db_session, meeting["id"]) == 0
        return
    assert resp.status_code in (403, 404), resp.text
    assert TITLE not in resp.text
    assert await _links(db_session, meeting["id"]) == 1


async def test_a_version_only_the_agent_can_see_is_unknown(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The agent is also a member of the private other project; the author it works for is not."""
    viewer = await db_session.scalar(select(Role).where(Role.name == f"{world.prefix} Viewer"))
    assert viewer is not None
    await join(db_session, world.user("agent_for_author"), world.other, viewer)
    version = VersionFactory.build(project_id=world.other.id, name="Hidden release 9", sharing="system")
    db_session.add(version)
    await db_session.commit()
    clear_role_cache(db_session)

    body = {"title": "Release sync", "starts_at": "2026-12-03", "fixed_version_id": version.id}
    resp = await call(client, world, "agent_for_author", "POST", world.base, json=body)
    assert resp.status_code == 422, resp.text
    assert "Hidden release 9" not in resp.text
    listed = await call(client, world, "author", "GET", world.base)
    assert "Release sync" not in listed.text

    meeting = await create_meeting(client, world)
    resp = await call(
        client,
        world,
        "agent_for_author",
        "PATCH",
        f"{world.base}{meeting['number']}/",
        json={"lock_version": meeting["lock_version"], "fixed_version_id": version.id},
    )
    assert resp.status_code == 422, resp.text
    read = await call(client, world, "author", "GET", f"{world.base}{meeting['number']}/")
    assert read.json()["fixed_version_id"] is None
    # The author's own request is refused the same way: the version is not theirs to see.
    own = await call(client, world, "author", "POST", world.base, json=body)
    assert own.status_code == 422


async def test_a_plain_user_dropped_meanwhile_cannot_delete(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-check covers the actor too, not only an agent's person."""
    meeting = await create_meeting(
        client, world, title=TITLE, visibility="participants", participants=[{"user_id": world.user(PERSON).id}]
    )
    ran = _hold_after_first_check(monkeypatch, meeting_service, db_session, world, meeting["id"], _drop_person)
    resp = await call(client, world, PERSON, "DELETE", f"{world.base}{meeting['number']}/")
    assert ran
    assert resp.status_code == 404, resp.text
    assert TITLE not in resp.text
    left = await db_session.scalar(select(func.count()).select_from(Meeting).where(Meeting.id == meeting["id"]))
    assert left == 1


async def test_a_version_both_can_see_is_accepted(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    version = VersionFactory.build(project_id=world.project.id, name="Spring release")
    db_session.add(version)
    await db_session.commit()
    body = {"title": "Release sync", "starts_at": "2026-12-03", "fixed_version_id": version.id}
    resp = await call(client, world, "agent_for_author", "POST", world.base, json=body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["fixed_version_id"] == version.id


@pytest.mark.parametrize("write", ["delete", "attach"])
async def test_the_last_check_runs_under_the_meeting_lock(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """The shared test connection cannot show a writer blocking, so the order is checked: lock, then check."""
    meeting = await _meeting_for(client, world, _drop_person)
    issue = await add_issue(db_session, world, "Follow-up")
    target = f"{world.project.key}-{issue.sequence_number}"
    calls: list[str] = []
    real_lock, real_visible = meeting_access.lock_meeting, meeting_visibility.is_visible

    async def lock(*args: object, **kwargs: object) -> None:
        calls.append("lock")
        await real_lock(*args, **kwargs)  # type: ignore[arg-type]

    async def visible(*args: object, **kwargs: object) -> bool:
        calls.append("check")
        return await real_visible(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(meeting_access, "lock_meeting", lock)
    monkeypatch.setattr(meeting_visibility, "is_visible", visible)
    url = f"{world.base}{meeting['number']}/"
    if write == "delete":
        resp = await call(client, world, AGENT, "DELETE", url)
    else:
        resp = await call(client, world, AGENT, "POST", f"{url}links/", json={"target": target})
    assert resp.status_code in (201, 204), resp.text
    assert "lock" in calls
    assert calls[calls.index("lock") + 1] == "check"
