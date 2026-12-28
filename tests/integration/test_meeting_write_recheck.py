"""A write to a meeting or a series is checked again under its row lock, for a plain user and for an agent.

The route finds the meeting (or series) the caller may open, then the
service takes the row lock. The test holds the request right after the
service's first check (its ``guard``) and, meanwhile, takes the meeting away
from the caller: the caller (or, for an agent, the agent itself or the person
it works for) is dropped from the participants of a restricted meeting, or an
open one is made restricted without them. The write must then be refused
with the answer the route gives for a meeting the caller may not open (the
same status and body), with nothing written and neither the title nor the
name in the body. A control changes nothing and the write goes through, so
the hook is known to run.

The test connection is shared by the request and the test (savepoints), so
the change lands inside the request's transaction, as a change committed
before the row lock is granted would under READ COMMITTED (see
``test_meeting_agent_write_races``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting, MeetingParticipant
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesParticipant
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import meeting_series_service, meeting_service
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TITLE = "Vendor exit plan"
PERSON = "deleter"
AGENT = "agent_for_deleter"
ADDED = "member"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MRL")


@dataclass(frozen=True)
class Kind:
    """A meeting or a series: its tables, its URL and the service module whose ``guard`` is held."""

    name: str
    table: type[Meeting] | type[MeetingSeries]
    participant: type[MeetingParticipant] | type[MeetingSeriesParticipant]
    owner_column: str
    module: object

    def base(self, world: World) -> str:
        if self.name == "meeting":
            return world.base
        return f"/api/v1/projects/{world.project.key}/meeting-series/"


MEETING = Kind("meeting", Meeting, MeetingParticipant, "meeting_id", meeting_service)
SERIES = Kind("series", MeetingSeries, MeetingSeriesParticipant, "series_id", meeting_series_service)


async def _create(client: AsyncClient, world: World, kind: Kind, *, restricted: bool) -> tuple[dict, str]:
    """A meeting or series the author made; restricted to the caller, the agent and its person, or open."""
    names = [PERSON, AGENT] if restricted else ["participant"]
    people = [{"user_id": world.user(n).id} for n in names]
    visibility = "participants" if restricted else "project"
    if kind is MEETING:
        made = await create_meeting(client, world, title=TITLE, visibility=visibility, participants=people)
        return made, f"{world.base}{made['number']}/"
    body = {
        "name": TITLE,
        "dtstart": "2026-12-07T10:00:00",
        "timezone": "Asia/Bangkok",
        "duration_minutes": 30,
        "recurrence": {"freq": "weekly", "byday": ["MO"]},
        "visibility": visibility,
        "participants": people,
    }
    resp = await call(client, world, "author", "POST", kind.base(world), json=body)
    assert resp.status_code == 201, resp.text
    made = resp.json()
    return made, f"{kind.base(world)}{made['id']}/"


Change = Callable[[AsyncSession, World, Kind, int], Awaitable[None]]


def _drop(name: str) -> Change:
    async def change(db: AsyncSession, world: World, kind: Kind, row_id: int) -> None:
        owner = getattr(kind.participant, kind.owner_column)
        await db.execute(
            delete(kind.participant).where(owner == row_id, kind.participant.user_id == world.user(name).id)
        )

    change.__name__ = f"drop_{name}"
    return change


async def _restrict(db: AsyncSession, world: World, kind: Kind, row_id: int) -> None:
    await db.execute(update(kind.table).where(kind.table.id == row_id).values(visibility="participants"))


async def _nothing(db: AsyncSession, world: World, kind: Kind, row_id: int) -> None:
    return None


def _hold_after_first_check(
    monkeypatch: pytest.MonkeyPatch, db: AsyncSession, world: World, kind: Kind, row_id: int, change: Change
) -> list[bool]:
    """Run *change* right after the service's first ``guard``; the flag says it ran."""
    real = kind.module.guard  # type: ignore[attr-defined]
    ran: list[bool] = []

    async def held(*args: object, **kwargs: object) -> None:
        await real(*args, **kwargs)
        if not ran:
            ran.append(True)
            await change(db, world, kind, row_id)
            await db.commit()

    monkeypatch.setattr(kind.module, "guard", held)
    return ran


async def _write(client: AsyncClient, world: World, kind: Kind, who: str, url: str, made: dict) -> Response:
    """Add ``member`` to the participants, keeping the ones there: PUT participants, or the series' PATCH."""
    names = [PERSON, AGENT] if made["visibility"] == "participants" else ["participant"]
    people = [{"user_id": world.user(n).id} for n in [*names, ADDED]]
    if kind is MEETING:
        return await call(client, world, who, "PUT", f"{url}participants/", json={"participants": people})
    body = {"lock_version": made["lock_version"], "participants": people}
    return await call(client, world, who, "PATCH", url, json=body)


def _missing_url(world: World, kind: Kind) -> str:
    return f"{kind.base(world)}999999/"


async def _added(db: AsyncSession, world: World, kind: Kind, row_id: int) -> bool:
    owner = getattr(kind.participant, kind.owner_column)
    found = await db.scalar(
        select(func.count())
        .select_from(kind.participant)
        .where(owner == row_id, kind.participant.user_id == world.user(ADDED).id)
    )
    return bool(found)


CASES = [
    pytest.param(PERSON, _drop(PERSON), True, False, id="user-dropped"),
    pytest.param(PERSON, _restrict, False, False, id="user-made-restricted"),
    pytest.param(PERSON, _nothing, True, True, id="user-control"),
    pytest.param(AGENT, _drop(AGENT), True, False, id="agent-dropped"),
    pytest.param(AGENT, _drop(PERSON), True, False, id="agent-person-dropped"),
    pytest.param(AGENT, _restrict, False, False, id="agent-made-restricted"),
    pytest.param(AGENT, _nothing, True, True, id="agent-control"),
]


@pytest.mark.parametrize("kind", [MEETING, SERIES], ids=["meeting", "series"])
@pytest.mark.parametrize(("who", "change", "restricted", "allowed"), CASES)
async def test_a_participant_write_is_refused_when_the_caller_loses_it_meanwhile(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    kind: Kind,
    who: str,
    change: Change,
    restricted: bool,
    allowed: bool,
) -> None:
    made, url = await _create(client, world, kind, restricted=restricted)
    await forget_audit_throttle()
    real_guard = kind.module.guard  # type: ignore[attr-defined]
    ran = _hold_after_first_check(monkeypatch, db_session, world, kind, made["id"], change)
    resp = await _write(client, world, kind, who, url, made)
    assert ran
    if allowed:
        assert resp.status_code == 200, resp.text
        assert await _added(db_session, world, kind, made["id"])
        return
    assert TITLE not in resp.text
    assert not await _added(db_session, world, kind, made["id"])
    if who == AGENT and change.__name__ == f"drop_{PERSON}":
        # Only the person lost it: audited, as the route's 404 for such a write is.
        refusal = await db_session.scalar(
            only_own_audit_rows(
                select(SecurityAuditLog).where(
                    SecurityAuditLog.event_type == "on_behalf_of_refused",
                    SecurityAuditLog.user_id == world.user(AGENT).id,
                )
            )
        )
        assert refusal is not None
        assert TITLE not in str(refusal.details)
    # The route's answer for a meeting or series the caller may not open (the same as for one that does not exist).
    monkeypatch.setattr(kind.module, "guard", real_guard)
    missing = await _write(client, world, kind, who, _missing_url(world, kind), made)
    assert missing.status_code == 404, missing.text
    assert (resp.status_code, resp.json()) == (missing.status_code, missing.json())


@pytest.mark.parametrize("who", [PERSON, AGENT])
@pytest.mark.parametrize("restricted", [True, False], ids=["dropped", "made-restricted"])
async def test_a_meeting_update_is_refused_when_the_caller_loses_it_meanwhile(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    who: str,
    restricted: bool,
) -> None:
    made, url = await _create(client, world, MEETING, restricted=restricted)
    change = _drop(who) if restricted else _restrict
    ran = _hold_after_first_check(monkeypatch, db_session, world, MEETING, made["id"], change)
    body = {"lock_version": made["lock_version"], "title": "Renamed"}
    resp = await call(client, world, who, "PATCH", url, json=body)
    assert ran
    assert resp.status_code == 404, resp.text
    assert TITLE not in resp.text
    assert await db_session.scalar(select(Meeting.title).where(Meeting.id == made["id"])) == TITLE


@pytest.mark.parametrize("who", [PERSON, AGENT])
async def test_a_series_delete_is_refused_when_the_caller_is_dropped_meanwhile(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    made, url = await _create(client, world, SERIES, restricted=True)
    ran = _hold_after_first_check(monkeypatch, db_session, world, SERIES, made["id"], _drop(who))
    resp = await call(client, world, who, "DELETE", url)
    assert ran
    assert resp.status_code == 404, resp.text
    assert TITLE not in resp.text
    assert await db_session.scalar(select(MeetingSeries.id).where(MeetingSeries.id == made["id"])) is not None


@pytest.mark.parametrize("who", [PERSON, AGENT])
async def test_materialising_is_refused_when_the_caller_is_dropped_meanwhile(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    made, url = await _create(client, world, SERIES, restricted=True)
    ran = _hold_after_first_check(monkeypatch, db_session, world, SERIES, made["id"], _drop(who))
    resp = await call(client, world, who, "POST", f"{url}occurrences/", json={"occurrence_at": "2026-12-14T03:00:00Z"})
    assert ran
    assert resp.status_code == 404, resp.text
    assert TITLE not in resp.text
    assert await db_session.scalar(select(Meeting.id).where(Meeting.series_id == made["id"])) is None


def _status(name: str, status: str) -> Change:
    async def change(db: AsyncSession, world: World, kind: Kind, row_id: int) -> None:
        await db.execute(update(User).where(User.id == world.user(name).id).values(status=status))

    return change


@pytest.mark.parametrize("kind", [MEETING, SERIES], ids=["meeting", "series"])
@pytest.mark.parametrize("who", [PERSON, AGENT])
@pytest.mark.parametrize(
    ("status", "answer"), [("locked", 200), ("pending_verification", 200), ("deactivated", 404)], ids=lambda v: str(v)
)
async def test_an_account_that_keeps_its_api_key_keeps_its_writes(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    kind: Kind,
    who: str,
    status: str,
    answer: int,
) -> None:
    """Locking stops password sign-in only, so the check under the lock follows the rule for keys."""
    made, url = await _create(client, world, kind, restricted=False)
    ran = _hold_after_first_check(monkeypatch, db_session, world, kind, made["id"], _status(who, status))
    resp = await _write(client, world, kind, who, url, made)
    assert ran
    assert resp.status_code == answer, resp.text
    assert await _added(db_session, world, kind, made["id"]) is (answer == 200)
