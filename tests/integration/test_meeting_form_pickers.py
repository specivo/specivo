"""The meeting form's Version and Sprint pickers and its optional end date.

The world is :mod:`tests.integration.meeting_world` (prefix ``MFP``). The
author is a Thai user (``th``, ``Asia/Bangkok``). The pickers search
``/projects/{key}/meeting-form/versions/`` and ``.../sprints/``; the server
accepts from the form only what those offer: open versions the writer may
see (shared ones too), sprints of the project that are not completed, and
the meeting's own version and sprint even when closed or completed since.
"""

from __future__ import annotations

import re
from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.i18n import activate, deactivate, gettext
from specivo.models.meeting import Meeting
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from tests.factories.project import ProjectFactory
from tests.integration.meeting_world import World, build_world, create_meeting
from tests.integration.test_meeting_pages import form_data, get, list_url, page_url, post_form

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MFP")
    await db_session.execute(
        update(User)
        .where(User.id.in_([w.user("author").id, w.user("scoped").id]))
        .values(timezone="Asia/Bangkok", language="th")
    )
    await db_session.commit()
    return w


async def add_version(
    db: AsyncSession, project_id: int, name: str, status: str = "open", sharing: str = "none"
) -> Version:
    version = Version(project_id=project_id, name=name, status=status, sharing=sharing)
    db.add(version)
    await db.commit()
    return version


async def add_sprint(db: AsyncSession, project_id: int, name: str, status: str = "planned") -> Sprint:
    sprint = Sprint(
        project_id=project_id, name=name, status=status, start_date=date(2026, 12, 1), end_date=date(2026, 12, 14)
    )
    db.add(sprint)
    await db.commit()
    return sprint


def choices_url(world: World, kind: str, query: str = "") -> str:
    return f"/projects/{world.project.key}/meeting-form/{kind}/{query}"


async def names(client: AsyncClient, world: World, who: str, kind: str, query: str = "") -> list[str]:
    resp = await get(client, world, who, choices_url(world, kind, query))
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "private, no-store"
    return [row["name"] for row in resp.json()]


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------


async def test_version_candidates_are_open_visible_and_shared(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await add_version(db_session, world.project.id, "2.0")
    await add_version(db_session, world.project.id, "1.9", status="locked")
    await add_version(db_session, world.project.id, "1.0", status="closed")
    await add_version(db_session, world.other.id, "Shared 3.0", sharing="system")
    await add_version(db_session, world.other.id, "Private 4.0")
    # Shared with every project, but from a project the writer cannot open.
    hidden = ProjectFactory.build(key="MFPH", identifier="mfph", name="MFPH hidden")
    db_session.add(hidden)
    await db_session.flush()
    await add_version(db_session, hidden.id, "Shared 5.0", sharing="system")

    # The scoped writer belongs to both projects: the shared version is offered, with its project.
    resp = await get(client, world, "scoped", choices_url(world, "versions"))
    rows = {row["name"]: row for row in resp.json()}
    assert set(rows) == {"1.9", "2.0", "Shared 3.0"}
    assert world.other.key in rows["Shared 3.0"]["note"]
    assert rows["2.0"]["note"] == ""
    assert rows["1.9"]["note"] != ""

    assert await names(client, world, "scoped", "versions", "?q=shared") == ["Shared 3.0"]
    # Picker order: open and locked versions by number.
    assert await names(client, world, "scoped", "versions", "?limit=1") == ["1.9"]
    assert await names(client, world, "scoped", "versions", "?limit=1&offset=1") == ["2.0"]
    assert await names(client, world, "scoped", "versions", "?limit=1&offset=5") == []


async def test_sprint_candidates_leave_out_completed_and_other_projects(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await add_sprint(db_session, world.project.id, "Sprint 7", status="active")
    await add_sprint(db_session, world.project.id, "Sprint 8")
    await add_sprint(db_session, world.project.id, "Sprint 6", status="completed")
    await add_sprint(db_session, world.other.id, "Other sprint")
    assert sorted(await names(client, world, "author", "sprints")) == ["Sprint 7", "Sprint 8"]
    assert await names(client, world, "author", "sprints", "?q=%208") == ["Sprint 8"]
    # Typed text is matched as it is: a % is no wildcard.
    assert await names(client, world, "author", "sprints", "?q=%25") == []


def th(message: str) -> str:
    """The Thai catalogue's text for ``message``: the author of these meetings reads in Thai."""
    activate("th")
    try:
        return gettext(message)
    finally:
        deactivate()


async def test_a_meetings_own_closed_version_and_completed_sprint_are_offered_on_its_form(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    version = await add_version(db_session, world.project.id, "1.0")
    sprint = await add_sprint(db_session, world.project.id, "Sprint 6", status="active")
    meeting = await create_meeting(client, world, fixed_version_id=version.id, sprint_id=sprint.id)
    await db_session.execute(update(Version).where(Version.id == version.id).values(status="closed"))
    await db_session.execute(update(Sprint).where(Sprint.id == sprint.id).values(status="completed"))
    await db_session.commit()

    own = f"?meeting={meeting['number']}"
    assert await names(client, world, "author", "versions") == []
    assert await names(client, world, "author", "versions", own) == ["1.0"]
    assert await names(client, world, "author", "sprints", own) == ["Sprint 6"]

    form = await get(client, world, "author", page_url(world, meeting["number"]) + "edit/")
    assert form.status_code == 200
    assert f'name="fixed_version_id" value="{version.id}"' in form.text
    assert f'name="sprint_id" value="{sprint.id}"' in form.text
    assert f"meeting-form/versions/{own}" in form.text
    assert f'aria-label="{th("Clear the version")}"' in form.text
    assert f'aria-label="{th("Clear the sprint")}"' in form.text
    # The notes (status, dates) are in the reader's language (th) too: match the names only.
    assert f'id="sp-mf-version-current" x-text="description()">{th("Chosen:")} 1.0, ' in form.text
    assert f'id="sp-mf-sprint-current" x-text="description()">{th("Chosen:")} Sprint 6, ' in form.text
    new = (await get(client, world, "author", list_url(world) + "new/")).text
    assert f'id="sp-mf-version-current" x-text="description()">{th("Nothing chosen")}</span>' in new

    # Saving the form as it is keeps both.
    body = [
        *form_data(fixed_version_id=str(version.id), sprint_id=str(sprint.id)),
        ("lock_version", str(meeting["lock_version"])),
    ]
    resp = await post_form(client, world, "author", page_url(world, meeting["number"]) + "edit/", body)
    assert resp.status_code == 303, resp.text


async def test_the_pickers_need_manage_meetings_and_a_meeting_the_writer_may_open(
    client: AsyncClient, world: World
) -> None:
    assert (await get(client, world, "member", choices_url(world, "versions"))).status_code == 403
    assert (await get(client, world, "outsider", choices_url(world, "sprints"))).status_code == 404
    assert (await get(client, world, "author", choices_url(world, "sprints", "?meeting=999999"))).status_code == 404
    restricted = await create_meeting(client, world, who="manager", visibility="participants", participants=[])
    hidden = await get(client, world, "author", choices_url(world, "versions", f"?meeting={restricted['number']}"))
    assert hidden.status_code == 404


# ---------------------------------------------------------------------------
# Server validation of what the form posts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["foreign", "closed"])
async def test_a_version_the_form_does_not_offer_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World, case: str
) -> None:
    if case == "foreign":
        version = await add_version(db_session, world.other.id, "Private 4.0")
    else:
        version = await add_version(db_session, world.project.id, "1.0", status="closed")
    resp = await post_form(
        client, world, "author", list_url(world) + "new/", form_data(fixed_version_id=str(version.id))
    )
    assert resp.status_code == 422, resp.text
    assert 'data-testid="meeting-error-fixed_version_id"' in resp.text
    assert 'aria-describedby="sp-mf-version-current sp-mf-fixed_version_id-error"' in resp.text
    assert await db_session.scalar(select(Meeting.id).where(Meeting.project_id == world.project.id)) is None


@pytest.mark.parametrize("case", ["foreign", "completed"])
async def test_a_sprint_the_form_does_not_offer_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World, case: str
) -> None:
    project_id = world.other.id if case == "foreign" else world.project.id
    sprint = await add_sprint(
        db_session, project_id, "Sprint 6", status="completed" if case == "completed" else "active"
    )
    meeting = await create_meeting(client, world)
    body = [*form_data(sprint_id=str(sprint.id)), ("lock_version", str(meeting["lock_version"]))]
    resp = await post_form(client, world, "author", page_url(world, meeting["number"]) + "edit/", body)
    assert resp.status_code == 422, resp.text
    assert 'data-testid="meeting-error-sprint_id"' in resp.text
    stored = await db_session.scalar(select(Meeting).where(Meeting.id == meeting["id"]))
    await db_session.refresh(stored)
    assert stored is not None and stored.sprint_id is None


async def test_a_picked_shared_version_and_sprint_are_saved_and_shown(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    version = await add_version(db_session, world.other.id, "Shared 3.0", sharing="system")
    sprint = await add_sprint(db_session, world.project.id, "Sprint 8")
    resp = await post_form(
        client,
        world,
        "scoped",
        list_url(world) + "new/",
        form_data(fixed_version_id=str(version.id), sprint_id=str(sprint.id)),
    )
    assert resp.status_code == 303, resp.text
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == world.project.id))
    assert meeting is not None and meeting.fixed_version_id == version.id and meeting.sprint_id == sprint.id
    form = (await get(client, world, "scoped", page_url(world, meeting.number) + "edit/")).text
    chip = re.search(r'data-testid="meeting-version-chosen">(.*?)</span>\s*<button', form, re.S)
    assert chip is not None and "Shared 3.0" in chip.group(1) and world.other.key in chip.group(1)


# ---------------------------------------------------------------------------
# Meetings longer than a day
# ---------------------------------------------------------------------------


async def test_a_thirty_hour_meeting_round_trips_through_the_form(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    resp = await post_form(
        client,
        world,
        "author",
        list_url(world) + "new/",
        form_data(date="2026-12-10", start_time="10:00", end_time="16:00", end_date="2026-12-11"),
    )
    assert resp.status_code == 303, resp.text
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == world.project.id))
    assert meeting is not None and meeting.ends_at is not None
    assert (meeting.ends_at - meeting.starts_at).total_seconds() == 30 * 3600
    assert meeting.starts_at.isoformat().startswith("2026-12-10T03:00")

    url = page_url(world, meeting.number) + "edit/"
    form = (await get(client, world, "author", url)).text
    assert 'name="end_date" type="date" class="form-input" value="2026-12-11"' in form
    assert 'name="end_time" type="time" class="form-input" value="16:00"' in form

    # Saving the form unchanged keeps the 30 hours.
    body = [
        *form_data(date="2026-12-10", start_time="10:00", end_time="16:00", end_date="2026-12-11"),
        ("lock_version", str(meeting.lock_version)),
    ]
    resp = await post_form(client, world, "author", url, body)
    assert resp.status_code == 303, resp.text
    await db_session.refresh(meeting)
    assert meeting.ends_at is not None and (meeting.ends_at - meeting.starts_at).total_seconds() == 30 * 3600


async def test_a_meeting_made_through_the_api_keeps_its_length_when_saved_from_the_form(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    created = await create_meeting(
        client, world, starts_at="2026-12-10T10:00:00", ends_at="2026-12-11T16:00:00", timezone="Asia/Bangkok"
    )
    url = page_url(world, created["number"]) + "edit/"
    form = (await get(client, world, "author", url)).text
    end_date = re.search(r'name="end_date" type="date" class="form-input" value="([^"]*)"', form)
    assert end_date is not None and end_date.group(1) == "2026-12-11"
    body = [
        *form_data(date="2026-12-10", start_time="10:00", end_time="16:00", end_date=end_date.group(1)),
        ("lock_version", str(created["lock_version"])),
    ]
    assert (await post_form(client, world, "author", url, body)).status_code == 303
    stored = await db_session.scalar(select(Meeting).where(Meeting.id == created["id"]))
    await db_session.refresh(stored)
    assert stored is not None and stored.ends_at is not None
    assert (stored.ends_at - stored.starts_at).total_seconds() == 30 * 3600


async def test_a_same_day_meeting_leaves_the_end_date_empty(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    created = await create_meeting(client, world, starts_at="2026-12-10T10:00:00", ends_at="2026-12-10T11:00:00")
    form = (await get(client, world, "author", page_url(world, created["number"]) + "edit/")).text
    assert 'name="end_date" type="date" class="form-input" value=""' in form


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"end_date": "2026-12-09"}, "end_date"),
        ({"end_date": "next week"}, "end_date"),
        ({"end_date": "2026-12-11", "end_time": ""}, "end_time"),
        ({"end_date": "2026-12-10", "start_time": "10:00", "end_time": "09:00"}, "end_time"),
    ],
)
async def test_an_end_date_that_cannot_be_used_is_a_form_error(
    client: AsyncClient, db_session: AsyncSession, world: World, fields: dict[str, str], error: str
) -> None:
    resp = await post_form(client, world, "author", list_url(world) + "new/", form_data(**fields))
    assert resp.status_code == 422, resp.text
    assert f'data-testid="meeting-error-{error}"' in resp.text
    assert await db_session.scalar(select(Meeting.id).where(Meeting.project_id == world.project.id)) is None


@pytest.mark.parametrize(
    ("ends_at", "end_date"),
    [
        ("2026-12-11T00:30:00", ""),  # overnight: the times alone rebuild the end
        ("2026-12-11T23:30:00", "2026-12-11"),  # exactly 24 hours
        ("2026-12-12T05:30:00", "2026-12-12"),  # 30 hours
    ],
)
async def test_the_end_date_is_filled_only_when_the_times_cannot_rebuild_the_end(
    client: AsyncClient, world: World, ends_at: str, end_date: str
) -> None:
    created = await create_meeting(client, world, starts_at="2026-12-10T23:30:00", ends_at=ends_at)
    form = (await get(client, world, "author", page_url(world, created["number"]) + "edit/")).text
    assert f'name="end_date" type="date" class="form-input" value="{end_date}"' in form


async def test_an_overnight_meeting_moves_to_another_day_from_the_form(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    created = await create_meeting(client, world, starts_at="2026-12-10T23:30:00", ends_at="2026-12-11T00:30:00")
    body = [
        *form_data(date="2026-12-12", start_time="23:30", end_time="00:30", end_date=""),
        ("lock_version", str(created["lock_version"])),
    ]
    resp = await post_form(client, world, "author", page_url(world, created["number"]) + "edit/", body)
    assert resp.status_code == 303, resp.text
    stored = await db_session.scalar(select(Meeting).where(Meeting.id == created["id"]))
    await db_session.refresh(stored)
    assert stored is not None and stored.ends_at is not None
    assert (stored.ends_at - stored.starts_at).total_seconds() == 3600
