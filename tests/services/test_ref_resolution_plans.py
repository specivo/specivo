"""``resolve_refs`` for plan refs: ``version:``, ``sprint:`` and ``pattern:``, as the agenda prints them.

The world is the calendar's (``tests/integration/calendar_world.py``): the
home project with version ``1.4.0``, ``Sprint 12``, Alex's weekly pattern and
a private pattern only the admin may see; Alex may edit, Priya may view the
home project's issues, Omar only the hidden project's. The rule checked
throughout: a plan the reader may not open answers exactly like one that does
not exist, and every ref the agenda prints resolves for the reader it was
printed for.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import parse_window
from specivo.models.project import EnabledModule
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.calendar_model import RECURRING, SPRINT, VERSION
from specivo.services.calendar_service import CalendarService
from specivo.services.entity_link_hub_roots import resolve_hub_root
from specivo.services.entity_link_nodes import NODE_SPRINT, NODE_VERSION
from specivo.services.permission_service import clear_role_cache
from specivo.services.ref_resolution import ResolvedRef, resolve_refs
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.calendar_world import NOW, CalendarWorld, build_calendar_world

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.service,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]


@pytest.fixture
async def cw(db_session: AsyncSession) -> CalendarWorld:
    return await build_calendar_world(db_session, "RPL")


def _shape(answer: ResolvedRef) -> dict:
    return {k: v for k, v in dataclasses.asdict(answer).items() if k != "ref"}


NOTHING = _shape(ResolvedRef("x"))


async def _one(db: AsyncSession, reader: User, ref: str) -> ResolvedRef:
    [answer] = await resolve_refs(db, reader, [ref])
    return answer


def _refs(cw: CalendarWorld) -> dict[str, str]:
    key = cw.home.key
    return {
        "version": f"version:{key}/1.4.0",
        "sprint": f"sprint:{key}/Sprint 12",
        "pattern": f"pattern:{key}/{cw.pattern.id}",
    }


async def test_visible_plan_refs_carry_url_and_time(db_session: AsyncSession, cw: CalendarWorld) -> None:
    key = cw.home.key
    refs = _refs(cw)
    past = datetime(2020, 1, 1, tzinfo=UTC)
    answers = await resolve_refs(db_session, cw.alex, list(refs.values()), since=past)
    assert all(a.visible and a.error is None and a.current is None and a.changed is True for a in answers)
    assert [a.url for a in answers] == [
        f"/projects/{key}/versions/{cw.version.id}/",
        f"/projects/{key}/sprints/{cw.sprint.id}/",
        f"/projects/{key}/recurring-patterns/{cw.pattern.id}/",
    ]
    assert [a.updated_at for a in answers] == [cw.version.updated_at, cw.sprint.updated_at, cw.pattern.updated_at]


async def test_any_case_of_the_key_resolves(db_session: AsyncSession, cw: CalendarWorld) -> None:
    answer = await _one(db_session, cw.alex, f"Version:{cw.home.key.lower()}/1.4.0")
    assert answer.visible and answer.current is None


async def test_a_version_or_sprint_by_id(db_session: AsyncSession, cw: CalendarWorld) -> None:
    key = cw.home.key
    by_id = await resolve_refs(db_session, cw.alex, [f"version:{key}/{cw.version.id}", f"sprint:{key}/{cw.sprint.id}"])
    assert [a.url for a in by_id] == [
        f"/projects/{key}/versions/{cw.version.id}/",
        f"/projects/{key}/sprints/{cw.sprint.id}/",
    ]
    # An id of another project's version is not this project's.
    other = Version(project_id=cw.world.hidden.id, name="9.9", status="open")
    db_session.add(other)
    await db_session.commit()
    assert not (await _one(db_session, cw.world.admin, f"version:{key}/{other.id}")).visible


async def test_a_name_wins_over_an_id_and_the_oldest_of_a_shared_name(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    key = cw.home.key
    twin = Version(project_id=cw.home.id, name="1.4.0", status="open", effective_date=date(2026, 12, 20))
    db_session.add(twin)
    await db_session.flush()
    numeric = Version(project_id=cw.home.id, name=str(twin.id), status="open")
    db_session.add(numeric)
    await db_session.commit()
    by_name = await _one(db_session, cw.alex, f"version:{key}/1.4.0")
    assert by_name.url == f"/projects/{key}/versions/{cw.version.id}/"
    # The name "<twin id>" belongs to another version: the name decides.
    named_like_an_id = await _one(db_session, cw.alex, f"version:{key}/{twin.id}")
    assert named_like_an_id.url == f"/projects/{key}/versions/{numeric.id}/"
    # The link graph's root reads the same rules.
    assert await resolve_hub_root(db_session, cw.alex, f"version:{key}/{twin.id}") == (NODE_VERSION, numeric.id)
    assert await resolve_hub_root(db_session, cw.alex, f"sprint:{key}/{cw.sprint.id}") == (NODE_SPRINT, cw.sprint.id)


@pytest.mark.parametrize(
    ("reader", "hidden", "missing"),
    [
        # A private pattern Alex would not see the issues of.
        ("alex", "secret", "pattern:{key}/2147483000"),
        ("priya", "secret", "pattern:{key}/2147483000"),
        # A project the reader is no member of.
        ("omar", "version:{key}/1.4.0", "version:{key}/no-such-version"),
        ("omar", "sprint:{key}/Sprint 12", "sprint:{key}/No such sprint"),
        ("omar", "pattern:{key}/{pattern}", "pattern:{key}/2147483000"),
        ("omar", "version:{key}/1.4.0", "version:RPLQQ/1.4.0"),
    ],
)
async def test_a_hidden_plan_answers_like_a_missing_one(
    db_session: AsyncSession, cw: CalendarWorld, reader: str, hidden: str, missing: str
) -> None:
    user = {"alex": cw.alex, "priya": cw.priya, "omar": cw.omar}[reader]
    names = {"key": cw.home.key, "pattern": cw.pattern.id}
    hidden_ref = f"pattern:{cw.home.key}/{cw.private_pattern.id}" if hidden == "secret" else hidden.format(**names)
    hidden_answer, missing_answer = await resolve_refs(db_session, user, [hidden_ref, missing.format(**names)])
    assert _shape(hidden_answer) == _shape(missing_answer) == NOTHING
    # The positive control: the admin opens the hidden one.
    assert (await _one(db_session, cw.world.admin, hidden_ref)).visible


async def test_a_hidden_and_a_missing_pattern_of_a_readable_project_cost_the_same(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    key = cw.home.key
    hidden, missing = f"pattern:{key}/{cw.private_pattern.id}", f"pattern:{key}/2147483000"
    await resolve_refs(db_session, cw.priya, [hidden])  # warm-up
    with recorded_statements(db_session) as for_hidden:
        await resolve_refs(db_session, cw.priya, [hidden])
    with recorded_statements(db_session) as for_missing:
        await resolve_refs(db_session, cw.priya, [missing])
    assert len(for_hidden) == len(for_missing), (for_hidden, for_missing)


async def test_hidden_and_missing_plans_cost_the_same_statements(db_session: AsyncSession, cw: CalendarWorld) -> None:
    key = cw.home.key
    hidden = [f"version:{key}/1.4.0", f"sprint:{key}/Sprint 12", f"pattern:{key}/{cw.pattern.id}"]
    missing = ["version:RPLQQ/1.4.0", "sprint:RPLQQ/Sprint 12", "pattern:RPLQQ/1"]
    await resolve_refs(db_session, cw.omar, hidden)  # warm-up
    with recorded_statements(db_session) as for_hidden:
        await resolve_refs(db_session, cw.omar, hidden)
    with recorded_statements(db_session) as for_missing:
        await resolve_refs(db_session, cw.omar, missing)
    assert len(for_hidden) == len(for_missing), (for_hidden, for_missing)


async def test_issue_tracking_off_hides_the_plans(db_session: AsyncSession, cw: CalendarWorld) -> None:
    refs = list(_refs(cw).values())
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == cw.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()
    clear_role_cache(db_session)
    assert not any(a.visible for a in await resolve_refs(db_session, cw.alex, refs))


async def test_a_project_limited_key_sees_only_its_projects(db_session: AsyncSession, cw: CalendarWorld) -> None:
    refs = list(_refs(cw).values())
    with bound_scope(ProjectScope(frozenset({cw.world.hidden.id}))):
        assert not any(a.visible for a in await resolve_refs(db_session, cw.alex, refs))
    with bound_scope(ProjectScope(frozenset({cw.home.id}))):
        assert all(a.visible for a in await resolve_refs(db_session, cw.alex, refs))


async def test_every_ref_the_agenda_prints_resolves_for_its_reader(db_session: AsyncSession, cw: CalendarWorld) -> None:
    sprint = Sprint(project_id=cw.home.id, name="Sprint #13", status="planned", start_date=date(2026, 12, 7))
    # A second "1.4.0", younger: its name names the older one, so its ref is its id.
    twin = Version(project_id=cw.home.id, name="1.4.0", status="open", effective_date=date(2026, 12, 20))
    db_session.add_all([sprint, twin])
    await db_session.flush()
    # A version named with another version's id digits takes that id form away.
    clash = Version(project_id=cw.home.id, name="placeholder", status="open", effective_date=date(2026, 12, 22))
    db_session.add(clash)
    await db_session.flush()
    named_like_clash = Version(project_id=cw.home.id, name=str(clash.id), status="open")
    clash.name = "Release #2"
    db_session.add(named_like_clash)
    await db_session.commit()
    for reader in (cw.alex, cw.priya):
        window = parse_window("2026-12-01", "2026-12-31", tz=reader.timezone)
        result = await CalendarService().items(
            db_session, reader, f"project:{cw.home.key}", window, [VERSION, SPRINT, RECURRING], now=NOW
        )
        plans = [item for item in result.items if item.kind in (VERSION, SPRINT, RECURRING)]
        assert {item.kind for item in plans} == {VERSION, SPRINT, RECURRING}
        refs_by_id = {(item.kind, item.source_id): item.ref for item in plans}
        assert refs_by_id[(VERSION, twin.id)] == f"version:{cw.home.key}/{twin.id}"
        # Neither its name ("#") nor its id (another version's name) would name it: no ref rather than a wrong one.
        assert refs_by_id[(VERSION, clash.id)] is None
        plans = [item for item in plans if item.source_id != clash.id]
        assert all(item.ref for item in plans)
        # "Sprint #13" cannot be written in a ref: it is named by its id.
        assert f"sprint:{cw.home.key}/{sprint.id}" in {item.ref for item in plans}
        answers = await resolve_refs(db_session, reader, sorted({item.ref for item in plans if item.ref}))
        by_ref = {a.ref: a for a in answers}
        for item in plans:
            assert by_ref[item.ref].visible, item.ref
            assert by_ref[item.ref].url == item.url
