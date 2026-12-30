"""The leak sweep over the canary world in two other states: a public project, and the meetings module off.

- **Public project.** Anonymous visitors and signed-in non-members (the outsider, the neighbour) get meetings
  through the project's anonymous permissions and the Non member role. They may list the open meeting (the
  positive control: the list counts it for them) and still get nothing of the restricted ones.
- **Module off.** With the meetings module switched off in the project, no reader gets anything of the restricted
  meetings, their participants included.

Every API, web and calendar surface of ``leak_surfaces`` runs; each chunk of surfaces builds its own world (see
``test_meetings_leak_sweep``).
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import MODULE_MEETINGS
from specivo.models.project import EnabledModule
from specivo.models.role import NON_MEMBER_ROLE_NAME, Role, RoleBuiltin
from specivo.services.permission_service import clear_role_cache
from tests.integration import leak_world
from tests.integration.leak_harness import Surface, check, report
from tests.integration.leak_surfaces import SURFACES
from tests.integration.leak_world import (
    OPEN_MARKER,
    READERS,
    REDACTED,
    CanaryWorld,
    Reader,
    build_canary_world,
    prepare,
)
from tests.integration.meeting_world import call
from tests.integration.test_meetings_leak_sweep import _no_search_budget  # noqa: F401 -- applies to this module too

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PUBLIC_PERMISSIONS = ["view_issues", "view_wiki", "view_meetings"]
#: What a project may grant anonymous visitors (``ck_projects_anonymous_permissions``): never meetings.
ANONYMOUS_PERMISSIONS = ["view_issues", "view_wiki"]
#: The readers of the public project: two who may open the meetings, and the public.
PUBLIC_READERS = tuple(r for r in READERS if r.name in ("participant", "author", "anonymous", "outsider", "neighbour"))
#: The readers of the project without the module: its participants (people and agents), a manager, a member and
#: an administrator (checked like everyone: the module is off for administrators too).
MODULE_OFF_READERS = tuple(
    dataclasses.replace(r, may_open=False, controls=True)
    for r in READERS
    if r.name in ("participant", "author", "agent_T", "autonomous", "agent_admin", "manager", "member", "admin")
)
CHUNK = 10


def _chunks() -> list[tuple[Surface, ...]]:
    return [SURFACES[i : i + CHUNK] for i in range(0, len(SURFACES), CHUNK)]


def _ids(chunk: tuple[Surface, ...]) -> str:
    return f"{chunk[0].id}..{chunk[-1].id}"


def _plain(chunk: tuple[Surface, ...]) -> tuple[Surface, ...]:
    """*chunk* without the flip controls: they need the main sweep's readers (whose rows a flip changes)."""
    return tuple(dataclasses.replace(s, flip=False) for s in chunk)


async def _make_public(db: AsyncSession, cw: CanaryWorld) -> None:
    cw.world.project.is_public = True
    cw.world.project.anonymous_permissions = ANONYMOUS_PERMISSIONS
    role = await db.scalar(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    if role is None:
        role = Role(name=NON_MEMBER_ROLE_NAME, builtin=RoleBuiltin.NON_MEMBER, permissions=[])
        db.add(role)
    role.permissions = sorted({*(role.permissions or []), *PUBLIC_PERMISSIONS})
    await db.commit()
    clear_role_cache(db)


async def _sweep(client: AsyncClient, cw: CanaryWorld, chunk: tuple[Surface, ...], readers: tuple[Reader, ...]) -> None:
    problems: list[str] = []
    for surface in chunk:
        problems += await check(client, cw, surface, readers, never=(REDACTED,))
    assert not problems, report(problems)


@pytest.mark.parametrize("chunk", _chunks(), ids=_ids)
async def test_the_public_of_a_public_project_gets_nothing_of_the_restricted_meeting(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld, chunk: tuple[Surface, ...]
) -> None:
    await _make_public(db_session, canary)
    await _sweep(client, canary, _plain(chunk), PUBLIC_READERS)


async def test_the_public_of_a_public_project_lists_the_open_meeting(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld
) -> None:
    """The positive control of the public sweep: the public does reach the project's meetings."""
    await _make_public(db_session, canary)
    path = f"/api/v1/projects/{canary.key}/meetings/"
    allowed = await call(client, canary.world, "participant", "GET", path)
    assert allowed.status_code == 200, allowed.text
    for who in ("outsider", "neighbour"):
        resp = await call(client, canary.world, who, "GET", path)
        assert resp.status_code == 200, (who, resp.text)
        assert OPEN_MARKER in resp.text, who
        assert resp.json()["total_count"] == allowed.json()["total_count"] - 2, who
    # A project never grants meetings to anonymous visitors (``ck_projects_anonymous_permissions``).
    anonymous = await client.get(path)
    assert anonymous.status_code in (200, 401, 403, 404), anonymous.text
    assert OPEN_MARKER not in anonymous.text


@pytest.mark.parametrize("chunk", _chunks(), ids=_ids)
async def test_with_the_meetings_module_off_nobody_gets_the_restricted_meeting(
    client: AsyncClient, db_session: AsyncSession, canary: CanaryWorld, chunk: tuple[Surface, ...]
) -> None:
    canary.world.project.settings = {**canary.world.project.settings, "requests_on_calendar": False}
    await db_session.execute(
        delete(EnabledModule).where(
            EnabledModule.project_id == canary.world.project.id, EnabledModule.name == MODULE_MEETINGS
        )
    )
    await db_session.commit()
    clear_role_cache(db_session)
    # Nobody may open the meetings now, so no count has a reader to compare with.
    await _sweep(client, canary, tuple(dataclasses.replace(s, count=None) for s in _plain(chunk)), MODULE_OFF_READERS)


async def test_the_canary_world_is_named_after_the_xdist_worker(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two workers must not build the world under one project key, or their open transactions wait on each other.

    The fake suffix is one no real worker (gw<n>) produces, so this test never shares a key with another worker.
    """
    monkeypatch.setattr(leak_world, "WORKER_SUFFIX", "zz")
    cw = await build_canary_world(client, db_session, prepare(monkeypatch, tmp_path))
    assert cw.key == "LKSZZ"
    assert cw.world.project.key == "LKSZZ"
