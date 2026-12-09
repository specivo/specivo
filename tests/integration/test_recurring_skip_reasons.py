"""A generator skip names the permission the agent's person lacks, and every occurrence listing shows it.

World: ``on_behalf_fields_world``. ``for_dana`` works for ``dana``, who may
add issues in ``home`` but not set issue privacy. Two causes of the same
refusal code (``on_behalf_of_not_permitted``):

- ``add_issues``: a public series, after ``dana`` left ``home``;
- ``set_issues_private``: a private series on the public ``task`` tracker.

Each run skips the three due occurrences; the rows record the permission, and
the REST occurrences endpoint, the web pattern page and the MCP occurrence
listing show it to ``alex`` (who manages recurring tasks; the private series
is assigned to him, so he may see it). ``reader``, who may only view issues,
sees only that the generator skipped the public series. A skip a person
saved is listed with no generator reason.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.user import UserFactory
from tests.integration.on_behalf_fields_world import (
    DTSTART,
    REFUSED,
    World,
    build_world,
    new_pattern,
    stored_pattern,
)
from tests.integration.on_behalf_recurring_world import exceptions_of, issues_of, leave

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Two days and an hour after the first occurrence: three are due.
NOW = DTSTART + timedelta(days=2, hours=1)
DUE = [DTSTART + timedelta(days=d) for d in range(3)]

#: Cause -> (pattern privacy, whether dana leaves home first, the web text).
CAUSES = {
    "add_issues": (False, True, "The person the agent works for may not add issues"),
    "set_issues_private": (True, False, "The person the agent works for may not make issues private"),
}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "SKR")
    role = Role(name="SKR Reader", permissions=["view_issues"], builtin=0)
    reader = UserFactory.build(login="skr_reader", status="active")
    db_session.add_all([role, reader])
    await db_session.flush()
    member = Member(user_id=reader.id, project_id=w.home.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.commit()
    clear_role_cache(db_session)
    w.users["reader"] = reader
    return w


async def _refused_series(db: AsyncSession, w: World, cause: str) -> int:
    """A series of ``for_dana`` refused for *cause*, materialised once at :data:`NOW`; its id."""
    is_private, leaves, _text = CAUSES[cause]
    # A private series is seen only by those it belongs to: alex is its default assignee.
    extra = {"template_assigned_to_id": w.user("alex").id} if is_private else {}
    pattern = await new_pattern(db, w, "for_dana", f"Series {cause}", is_private=is_private, **extra)
    if leaves:
        await leave(db, w.user("dana"), w.home)
    created = await RecurringPatternService().materialize(db, await stored_pattern(db, pattern.id), NOW)
    await db.commit()
    assert created == []
    return pattern.id


def _bearer(w: World, who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(w.user(who), get_settings())}"}


@pytest.mark.parametrize("cause", list(CAUSES))
async def test_generation_records_the_missing_permission(db_session: AsyncSession, world: World, cause: str) -> None:
    pattern_id = await _refused_series(db_session, world, cause)

    assert await issues_of(db_session, pattern_id) == []
    skips = await exceptions_of(db_session, pattern_id)
    assert [(e.occurrence_at, e.kind, e.reason, e.missing_permission) for e in skips] == [
        (d, "skip", REFUSED, cause) for d in DUE
    ]


@pytest.mark.parametrize("cause", list(CAUSES))
async def test_rest_occurrences_list_the_skips_with_the_permission(
    client: AsyncClient, db_session: AsyncSession, world: World, cause: str
) -> None:
    w = world
    pattern_id = await _refused_series(db_session, w, cause)

    resp = await client.get(
        f"/api/v1/projects/{w.home.key}/recurring-patterns/{pattern_id}/occurrences/", headers=_bearer(w, "alex")
    )

    assert resp.status_code == 200, resp.text
    skipped = resp.json()["skipped"]
    assert [(s["reason"], s["missing_permission"]) for s in skipped] == [(REFUSED, cause)] * 3
    assert [datetime.fromisoformat(s["occurrence_at"]) for s in skipped] == list(reversed(DUE))


@pytest.mark.parametrize("cause", list(CAUSES))
async def test_web_pattern_page_shows_the_reason(
    client: AsyncClient, db_session: AsyncSession, world: World, cause: str
) -> None:
    w = world
    pattern_id = await _refused_series(db_session, w, cause)
    _private, _leaves, text = CAUSES[cause]
    client.cookies.set("access_token", _make_access_token(w.user("alex"), get_settings()))

    resp = await client.get(f"/projects/{w.home.key}/recurring-patterns/{pattern_id}/")

    assert resp.status_code == 200, resp.text
    assert "Skipped occurrences" in resp.text
    assert resp.text.count(text) == 3
    other = next(t for c, (_p, _l, t) in CAUSES.items() if c != cause)
    assert other not in resp.text


@pytest.mark.serial
@pytest.mark.parametrize("cause", list(CAUSES))
async def test_mcp_occurrence_listing_shows_the_reason(db_session: AsyncSession, world: World, cause: str) -> None:
    from specivo.mcp.tools import _list_recurrence_occurrences

    w = world
    pattern_id = await _refused_series(db_session, w, cause)

    out = await _list_recurrence_occurrences(db_session, w.user("alex"), w.home.key, pattern_id)

    _upcoming, skipped = out.split("Skipped occurrences")
    for d in DUE:
        assert f"  {d.isoformat()}  {REFUSED}, missing {cause}" in skipped


async def test_a_saved_skip_has_no_generator_reason_everywhere(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Saved skip")
    await RecurringPatternService().skip_occurrence(db_session, pattern, DUE[0], w.user("alex"))
    await db_session.commit()

    resp = await client.get(
        f"/api/v1/projects/{w.home.key}/recurring-patterns/{pattern.id}/occurrences/", headers=_bearer(w, "alex")
    )
    assert [(s["reason"], s["missing_permission"]) for s in resp.json()["skipped"]] == [(None, None)]

    client.cookies.set("access_token", _make_access_token(w.user("alex"), get_settings()))
    page = await client.get(f"/projects/{w.home.key}/recurring-patterns/{pattern.id}/")
    assert "Skipped by a person or agent" in page.text


async def test_a_saved_skip_over_a_refused_one_clears_the_permission(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern_id = await _refused_series(db_session, w, "set_issues_private")

    await RecurringPatternService().skip_occurrence(
        db_session, await stored_pattern(db_session, pattern_id), DUE[0], w.user("alex")
    )
    await db_session.commit()

    first = (await exceptions_of(db_session, pattern_id))[0]
    assert (first.kind, first.reason, first.missing_permission) == ("skip", None, None)


@pytest.mark.serial
async def test_a_reader_who_may_not_manage_the_series_sees_no_refusal(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from specivo.mcp.tools import _list_recurrence_occurrences

    w = world
    # The public series: a private one is not shown to the reader at all.
    pattern_id = await _refused_series(db_session, w, "add_issues")

    resp = await client.get(
        f"/api/v1/projects/{w.home.key}/recurring-patterns/{pattern_id}/occurrences/", headers=_bearer(w, "reader")
    )
    assert resp.status_code == 200, resp.text
    assert [(s["reason"], s["missing_permission"]) for s in resp.json()["skipped"]] == [("generator", None)] * 3

    client.cookies.set("access_token", _make_access_token(w.user("reader"), get_settings()))
    page = await client.get(f"/projects/{w.home.key}/recurring-patterns/{pattern_id}/")
    assert page.status_code == 200, page.text
    assert page.text.count("Skipped by the generator") == 3
    assert "may not add issues" not in page.text

    out = await _list_recurrence_occurrences(db_session, w.user("reader"), w.home.key, pattern_id)
    _upcoming, skipped = out.split("Skipped occurrences")
    assert REFUSED not in skipped and "missing" not in skipped
    assert [ln.split()[-1] for ln in skipped.splitlines()[1:]] == ["generator"] * 3
