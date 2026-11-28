"""The issue list remembers the List/Board choice of a signed-in reader.

- The List and Board buttons send ``view_set``: the choice is saved under
  ``issue_list_view`` and the browser is redirected to the same URL with one
  ``view`` and no ``view_set``.
- Opening a link with ``view`` shows that view and saves nothing.
- Precedence: ``view`` in the URL, then the saved choice, then List; an
  unknown stored or requested value falls back.
- Links the page writes (chips, pagination) carry the view on screen, so a
  List page reached by URL stays List for a reader who saved Board.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.services.issue_list_filters import ISSUE_LIST_VIEW_PREFERENCE
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

KEY = "ILVP"
LIST_ACTIVE = 'value="list" class="view-toggle-btn active"'
BOARD_ACTIVE = 'value="board" class="view-toggle-btn active"'


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    status = StatusFactory.build(name=f"{KEY} New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    db_session.add_all(
        [
            TrackerFactory.build(name=f"{KEY} Bug", default_status_id=status.id),
            PriorityFactory.build(name=f"{KEY} Normal", position=1),
        ]
    )
    project = ProjectFactory.build(key=KEY, identifier=KEY.lower(), name="View preference")
    db_session.add(project)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    await db_session.commit()
    return project


def _url(project: Project, query: str = "") -> str:
    return f"/projects/{project.key}/issues/" + (f"?{query}" if query else "")


async def _saved(db: AsyncSession, user: User) -> object:
    await db.refresh(user)
    return (user.preferences or {}).get(ISSUE_LIST_VIEW_PREFERENCE)


async def _set_pref(db: AsyncSession, user: User, value: object) -> None:
    await db.refresh(user)
    user.preferences = {**(user.preferences or {}), ISSUE_LIST_VIEW_PREFERENCE: value}
    await db.commit()


async def test_a_switch_saves_the_choice_and_redirects_to_one_view(
    admin_client: AsyncClient, db_session: AsyncSession, project: Project
) -> None:
    user = admin_client.state.user

    # What the filter form sends when Board is clicked on the list view.
    resp = await admin_client.get(_url(project, "status=all&view=list&view_set=board&offset=25&col_3_offset=10"))

    assert resp.status_code == 303
    location = urlsplit(resp.headers["location"])
    assert location.path == _url(project)
    query = parse_qs(location.query)
    assert query == {"status": ["all"], "view": ["board"]}
    assert await _saved(db_session, user) == "board"

    # And back to List.
    resp = await admin_client.get(_url(project, "view=board&view_set=list"))
    assert resp.status_code == 303
    assert parse_qs(urlsplit(resp.headers["location"]).query) == {"view": ["list"]}
    assert await _saved(db_session, user) == "list"


async def test_the_saved_choice_opens_when_the_url_names_no_view(
    admin_client: AsyncClient, db_session: AsyncSession, project: Project
) -> None:
    resp = await admin_client.get(_url(project))
    assert LIST_ACTIVE in resp.text

    await admin_client.get(_url(project, "view_set=board"))
    resp = await admin_client.get(_url(project))

    assert resp.status_code == 200
    assert BOARD_ACTIVE in resp.text


async def test_a_view_in_the_url_wins_and_is_not_saved(
    admin_client: AsyncClient, db_session: AsyncSession, project: Project
) -> None:
    user = admin_client.state.user
    await _set_pref(db_session, user, "board")

    resp = await admin_client.get(_url(project, "view=list"))

    assert resp.status_code == 200
    assert LIST_ACTIVE in resp.text
    assert await _saved(db_session, user) == "board"

    await _set_pref(db_session, user, "list")
    resp = await admin_client.get(_url(project, "view=board"))
    assert BOARD_ACTIVE in resp.text
    assert await _saved(db_session, user) == "list"


async def test_the_form_buttons_send_view_set_and_keep_one_view(admin_client: AsyncClient, project: Project) -> None:
    html = (await admin_client.get(_url(project))).text

    assert 'name="view_set" value="list"' in html
    assert 'name="view_set" value="board"' in html
    assert html.count('name="view"') == 1


async def test_links_keep_the_view_on_screen(
    admin_client: AsyncClient, db_session: AsyncSession, project: Project
) -> None:
    """A List page opened by URL keeps List in its links, though Board is saved."""
    await _set_pref(db_session, admin_client.state.user, "board")

    html = (await admin_client.get(_url(project, "view=list&status=all&fixed_version_id=none"))).text

    # The "No release" chip's clear link.
    assert f"/projects/{project.key}/issues/?status=all&amp;view=list" in html


@pytest.mark.parametrize("stored", ["kanban", 7, None, ""])
async def test_an_unknown_stored_value_falls_back_to_list(
    admin_client: AsyncClient, db_session: AsyncSession, project: Project, stored: object
) -> None:
    await _set_pref(db_session, admin_client.state.user, stored)

    resp = await admin_client.get(_url(project))

    assert resp.status_code == 200
    assert LIST_ACTIVE in resp.text


async def test_an_unknown_requested_value_uses_the_saved_choice(
    admin_client: AsyncClient, db_session: AsyncSession, project: Project
) -> None:
    user = admin_client.state.user
    await _set_pref(db_session, user, "board")

    resp = await admin_client.get(_url(project, "view=gantt&view_set=gantt"))

    assert resp.status_code == 200
    assert BOARD_ACTIVE in resp.text
    assert await _saved(db_session, user) == "board"


async def test_a_cross_site_switch_changes_the_view_but_saves_nothing(
    admin_client: AsyncClient, db_session: AsyncSession, project: Project
) -> None:
    user = admin_client.state.user
    await _set_pref(db_session, user, "list")

    resp = await admin_client.get(_url(project, "view_set=board"), headers={"Sec-Fetch-Site": "cross-site"})

    assert resp.status_code == 303
    assert parse_qs(urlsplit(resp.headers["location"]).query) == {"view": ["board"]}
    assert await _saved(db_session, user) == "list"
