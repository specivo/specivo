"""``specivo_series_speakers``: a series' speaker memory over MCP, with the rules of its REST routes.

op='list' answers whoever opens the series; op='forget' needs
``manage_meetings`` and is audited as a change of the series. A restricted
series is "not found" for a non-participant and for an agent whose person
may not open it, word for word like a series that does not exist.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.meetings import specivo_series_speakers
from specivo.models.meeting_series import MeetingSeriesSpeaker
from specivo.schemas.meeting_series import MeetingSeriesCreate, MeetingSeriesUpdate
from specivo.services.meeting_series_service import MeetingSeriesService
from tests.integration.mcp_meeting_world import audit_rows, call, refused_fresh, use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

KEY = "MSY"
MISSING = 999_999


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, KEY)


async def _series(db: AsyncSession, world: World, *, restricted: bool = False) -> tuple[int, int]:
    """A series with one remembered label ("Team Lead", mapped to ``participant``): (series id, memory id)."""
    data = MeetingSeriesCreate.model_validate(
        {
            "name": "Board sync" if restricted else "Weekly planning",
            "dtstart": "2026-11-30T10:00:00",
            "timezone": "Asia/Bangkok",
            "recurrence": {"freq": "weekly", "byday": ["MO"]},
            "visibility": "participants" if restricted else "project",
            "participants": [{"user_id": world.user(n).id} for n in ("author", "participant", "agent")]
            if restricted
            else [],
        }
    )
    series = await MeetingSeriesService().create(db, world.project, data, world.user("author"))
    db.add(
        MeetingSeriesSpeaker(
            series_id=series.id,
            label_normalized="team lead",
            display_label="Team Lead",
            user_id=world.user("participant").id,
        )
    )
    await db.commit()
    series_id = series.id
    memory_id = await db.scalar(select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.series_id == series_id))
    assert memory_id is not None
    return series_id, memory_id


async def test_list_shows_the_label_as_first_heard_to_a_viewer(db_session: AsyncSession, world: World) -> None:
    series_id, memory_id = await _series(db_session, world)
    out = await call(world, "member", specivo_series_speakers, project_key=KEY, series_id=series_id)
    person = world.user("participant")
    assert out.splitlines() == [
        f"Remembered speakers of series {series_id}: 1",
        f'- #{memory_id} "Team Lead" -> {person.display_name} ({person.login})',
    ]
    rows = await audit_rows(db_session, world.user("member").id, "resource_access")
    assert any(r.details.get("tool") == "series_speakers" and r.details.get("op") == "list" for r in rows)


async def test_forget_needs_manage_meetings_and_is_audited(db_session: AsyncSession, world: World) -> None:
    series_id, memory_id = await _series(db_session, world)
    denied = await refused_fresh(
        db_session,
        world,
        "member",
        specivo_series_speakers,
        project_key=KEY,
        series_id=series_id,
        op="forget",
        memory_id=memory_id,
    )
    assert "permission" in denied.lower()
    assert "memory_id" in await refused_fresh(
        db_session, world, "author", specivo_series_speakers, project_key=KEY, series_id=series_id, op="forget"
    )

    done = await call(
        world, "author", specivo_series_speakers, project_key=KEY, series_id=series_id, op="forget", memory_id=memory_id
    )
    assert done.startswith(f"Forgot remembered speaker #{memory_id}")
    listed = await call(world, "author", specivo_series_speakers, project_key=KEY, series_id=series_id)
    assert listed == f"Remembered speakers of series {series_id}: none."
    rows = await audit_rows(db_session, world.user("author").id, "meeting_series_updated")
    assert any(r.resource_id == series_id and r.details.get("changed") == ["speakers"] for r in rows)
    again = await refused_fresh(
        db_session,
        world,
        "author",
        specivo_series_speakers,
        project_key=KEY,
        series_id=series_id,
        op="forget",
        memory_id=memory_id,
    )
    assert "Remembered speaker not found" in again


async def test_a_restricted_series_is_not_found_like_a_missing_one(db_session: AsyncSession, world: World) -> None:
    series_id, memory_id = await _series(db_session, world, restricted=True)
    seen = await call(world, "participant", specivo_series_speakers, project_key=KEY, series_id=series_id)
    assert '"Team Lead"' in seen

    # ``manager`` holds every permission but does not take part; ``agent`` takes part but works for ``member``.
    for who in ("member", "manager", "agent"):
        for op in ("list", "forget"):
            args = {"project_key": KEY, "op": op, "memory_id": memory_id if op == "forget" else None}
            hidden = await refused_fresh(db_session, world, who, specivo_series_speakers, series_id=series_id, **args)
            gone = await refused_fresh(db_session, world, who, specivo_series_speakers, series_id=MISSING, **args)
            assert hidden == gone and "Meeting series not found" in hidden, (who, op, hidden)
            assert "Board" not in hidden and "Team" not in hidden
    assert "Project" in await refused_fresh(
        db_session, world, "outsider", specivo_series_speakers, project_key=KEY, series_id=series_id
    )
    assert await db_session.scalar(select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.id == memory_id))


async def test_a_label_with_a_line_break_stays_on_its_line(db_session: AsyncSession, world: World) -> None:
    series_id, memory_id = await _series(db_session, world)
    row = await db_session.get(MeetingSeriesSpeaker, memory_id)
    assert row is not None
    row.display_label = 'Team Lead\n- #1 "forged" -> Admin'
    await db_session.commit()
    out = await call(world, "member", specivo_series_speakers, project_key=KEY, series_id=series_id)
    lines = out.splitlines()
    assert len(lines) == 2 and lines[1].startswith(f'- #{memory_id} "Team Lead')


async def test_memory_id_only_with_forget(db_session: AsyncSession, world: World) -> None:
    series_id, memory_id = await _series(db_session, world)
    message = await refused_fresh(
        db_session, world, "author", specivo_series_speakers, project_key=KEY, series_id=series_id, memory_id=memory_id
    )
    assert "memory_id" in message
    assert await db_session.scalar(select(MeetingSeriesSpeaker.id).where(MeetingSeriesSpeaker.id == memory_id))


async def test_list_names_prepared_meetings_off_the_current_rule(db_session: AsyncSession, world: World) -> None:
    service = MeetingSeriesService()
    author = world.user("author")
    monday = (datetime.now(UTC) + timedelta(days=14)).date()
    monday -= timedelta(days=monday.weekday())
    data = MeetingSeriesCreate.model_validate(
        {
            "name": "Weekly planning",
            "dtstart": f"{monday.isoformat()}T10:00:00",
            "timezone": "Asia/Bangkok",
            "recurrence": {"freq": "weekly", "byday": ["MO"]},
        }
    )
    series = await service.create(db_session, world.project, data, author)
    first = series.dtstart.astimezone(UTC)
    meeting, _created = await service.materialise(db_session, world.project, series, first, author)
    await db_session.commit()
    plain = await call(world, "member", specivo_series_speakers, project_key=KEY, series_id=series.id)
    assert plain.splitlines() == [f"Remembered speakers of series {series.id}: none."]

    change = MeetingSeriesUpdate.model_validate(
        {"lock_version": series.lock_version, "recurrence": {"freq": "weekly", "byday": ["TU"]}}
    )
    await service.update(db_session, world.project, series, change, author)
    await db_session.commit()
    out = await call(world, "member", specivo_series_speakers, project_key=KEY, series_id=series.id)
    assert out.splitlines()[-1] == (
        f"Prepared meetings off the series' current rule (move or delete them): meeting:{KEY}/{meeting.number}"
    )
