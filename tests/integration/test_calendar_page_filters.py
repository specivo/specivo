"""The calendar pages' filters at their edges: every kind unticked, deactivated assignees, the 404 path's cost.

The world is :mod:`tests.integration.calendar_world` ("now" 2026-12-02T18:00Z). Priya, a viewer
who lists the members of the projects she sees, reads the project calendar.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.user import UserFactory
from tests.integration.calendar_world import (  # noqa: F401
    CalendarWorld,
    build_calendar_world,
    dated,
    dec,
    frozen_now,
    member,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MY = "/calendar/"
HX = {"HX-Request": "true", "HX-Target": "sp-calendar"}
KIND_BOX = re.compile(r'<input type="checkbox" name="kinds" value="([a-z_]+)"( checked)?>')


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "CPF")


def project_url(cw: CalendarWorld) -> str:
    return f"/projects/{cw.home.key}/calendar/"


async def get(client: AsyncClient, user: User, url: str, headers: dict[str, str] | None = None) -> Response:
    cookies = {"access_token": _make_access_token(user, get_settings())}
    return await client.get(url, cookies=cookies, headers=headers or {}, follow_redirects=False)


def item_refs(html: str) -> list[str]:
    return re.findall(r'data-testid="cal-item" data-kind="[a-z_]+" data-ref="([A-Z0-9-]+)"', html)


def without_csrf(html: str) -> str:
    return re.sub(r"[0-9a-f]{32}\.[0-9a-f]{32}", "", html)


# ---------------------------------------------------------------------------
# Every kind unticked
# ---------------------------------------------------------------------------


async def test_unticking_every_kind_shows_the_empty_state_with_no_box_ticked(
    client: AsyncClient, cw: CalendarWorld
) -> None:
    resp = await get(client, cw.priya, project_url(cw) + "?kinds=none")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert item_refs(html) == []
    assert 'data-testid="cal-overdue"' not in html
    assert "Tick at least one kind" in html and 'data-testid="cal-no-kinds"' in html
    boxes = KIND_BOX.findall(html)
    assert len(boxes) == 7 and not any(checked for _, checked in boxes)
    # It is a filter: Clear filters is offered, and the pager keeps it.
    assert 'data-testid="cal-clear"' in html
    assert "kinds=none" in html


async def test_the_form_sends_the_empty_selection_with_every_submit(client: AsyncClient, cw: CalendarWorld) -> None:
    page = (await get(client, cw.alex, MY)).text
    assert '<input type="hidden" name="kinds" value="none">' in page
    # Nothing ticked: the form sends the sentinel alone, which stays as it is.
    alone = await get(client, cw.alex, MY + "?kinds=none")
    assert alone.status_code == 200
    # With a kind ticked the sentinel is dropped from the canonical URL.
    one = await get(client, cw.alex, MY + "?kinds=none&kinds=version")
    assert one.status_code == 303 and one.headers["location"] == MY + "?kinds=version"
    boosted = await get(client, cw.alex, MY + "?kinds=none&kinds=version", HX)
    assert boosted.headers["HX-Push-Url"] == MY + "?kinds=version"
    every = "&".join(
        f"kinds={k}" for k in ("meeting", "request", "issue_due", "issue_start", "version", "sprint", "recurring")
    )
    full = await get(client, cw.alex, f"{MY}?kinds=none&{every}")
    assert full.status_code == 303 and full.headers["location"] == MY


@pytest.mark.parametrize("view", ["month", "week"])
async def test_the_grids_say_why_they_are_empty(client: AsyncClient, cw: CalendarWorld, view: str) -> None:
    html = (await get(client, cw.priya, project_url(cw) + f"?view={view}&kinds=none")).text
    assert 'data-testid="cal-no-kinds-notice"' in html
    assert 'data-testid="cal-bar"' not in html
    assert not any(checked for _, checked in KIND_BOX.findall(html))


async def test_the_empty_selection_still_needs_view_issues(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    await member(db_session, cw.omar, cw.home, ["view_wiki"])
    assert (await get(client, cw.omar, project_url(cw) + "?kinds=none")).status_code == 404


# ---------------------------------------------------------------------------
# Deactivated assignees
# ---------------------------------------------------------------------------


async def _person(db: AsyncSession, cw: CalendarWorld, name: str) -> User:
    person = UserFactory.build(login=f"cpf_{name}", status="active")
    db.add(person)
    await db.flush()
    await member(db, person, cw.home, ["view_issues"])
    return person


async def _deactivate(db: AsyncSession, person: User) -> None:
    await db.execute(update(User).where(User.id == person.id).values(status="deactivated"))
    await db.commit()


async def test_a_deactivated_person_who_holds_issues_gets_a_chip(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    dana = await _person(db_session, cw, "dana")
    held = await dated(db_session, cw, "Hand over the keys", None, dec(3), assignee=dana)
    await _deactivate(db_session, dana)
    html = (await get(client, cw.priya, project_url(cw) + f"?assignee={dana.login}")).text
    assert 'data-filter-chip="assignee"' in html
    assert 'data-testid="cal-assignee-unknown"' not in html
    assert item_refs(html) == [held.display_key]


async def test_a_deactivated_person_without_visible_issues_reads_as_unknown(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    idle = await _person(db_session, cw, "idle")
    secret = await _person(db_session, cw, "secret")
    # Priya cannot see this private issue: it must not make its assignee nameable.
    await dated(db_session, cw, "Private handover", None, dec(3), assignee=secret, private=True)
    for person in (idle, secret):
        await _deactivate(db_session, person)
    unknown = (await get(client, cw.priya, project_url(cw) + "?assignee=zz_nobody")).text
    for person in (idle, secret):
        html = (await get(client, cw.priya, project_url(cw) + f"?assignee={person.login}")).text
        assert 'data-testid="cal-assignee-unknown"' in html
        assert 'data-filter-chip="assignee"' not in html
        assert without_csrf(html.replace(person.login, "X")) == without_csrf(unknown.replace("zz_nobody", "X"))


async def test_issues_held_in_another_project_do_not_count(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    elsewhere = await _person(db_session, cw, "elsewhere")
    await member(db_session, cw.priya, cw.world.hidden, ["view_issues"])
    await member(db_session, elsewhere, cw.world.hidden, ["view_issues"])
    await dated(db_session, cw, "Visible but elsewhere", None, dec(3), assignee=elsewhere, project=cw.world.hidden)
    await _deactivate(db_session, elsewhere)
    html = (await get(client, cw.priya, project_url(cw) + f"?assignee={elsewhere.login}")).text
    assert 'data-testid="cal-assignee-unknown"' in html
    assert 'data-filter-chip="assignee"' not in html


# ---------------------------------------------------------------------------
# The 404 path checks view_issues before it looks the assignee up
# ---------------------------------------------------------------------------


async def test_no_view_issues_answers_before_the_assignee_lookup(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    await member(db_session, cw.omar, cw.home, ["view_wiki"])
    plain_url = project_url(cw)
    named_url = project_url(cw) + f"?assignee={cw.alex.login}"
    await get(client, cw.omar, plain_url)  # warm the caches the first request fills
    with recorded_statements(db_session) as plain_statements:
        plain = await get(client, cw.omar, plain_url)
    with recorded_statements(db_session) as named_statements:
        named = await get(client, cw.omar, named_url)
    assert plain.status_code == named.status_code == 404
    assert plain.text == named.text
    # The request id and the CSRF cookie are new per answer; every other header is the same.
    fresh = {"date", "x-request-id", "set-cookie"}
    assert sorted(plain.headers.keys()) == sorted(named.headers.keys())
    assert {k: v for k, v in plain.headers.items() if k not in fresh} == {
        k: v for k, v in named.headers.items() if k not in fresh
    }
    assert len(named_statements) == len(plain_statements)
    assert not any("users" in s and "lower(users.login)" in s for s in named_statements)
