"""A project the caller cannot reach answers exactly like a missing one, naming the key as the caller wrote it.

World: a private project ``HPNEW`` (renamed from ``HPOLD``) that the signed-in
caller of ``auth_client`` is no member of. A retired key, the current key in
lower case and a key naming nothing get the same 404 with the key as given:
the stored key would show the project exists and what it is called now.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.models.project import ProjectKeyAlias
from specivo.services.project_service import ProjectService
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ROUTES = (
    "/api/v1/projects/{key}/versions/",
    "/api/v1/projects/{key}/tags/",
    "/api/v1/projects/{key}/saved-filters/",
    "/api/v1/projects/{key}/time-entries/",
)


@pytest.fixture
async def hidden(db_session: AsyncSession) -> None:
    admin = AdminUserFactory.build(login="hpnf_admin", status="active")
    project = ProjectFactory.build(key="HPNEW", identifier="hpnew", is_public=False)
    db_session.add_all([admin, project])
    await db_session.flush()
    db_session.add(ProjectKeyAlias(old_key="HPOLD", project_id=project.id, renamed_by_id=admin.id))
    await db_session.commit()


def _message(resp) -> str:
    assert resp.status_code == 404, resp.text
    return str(resp.json()["errors"][0]["message"])


@pytest.mark.parametrize("route", ROUTES)
async def test_a_hidden_project_answers_like_a_missing_one(auth_client: AsyncClient, hidden: None, route: str) -> None:
    missing = _message(await auth_client.get(route.format(key="HPNONE")))
    assert missing == "Project 'HPNONE' not found"
    for key in ("HPOLD", "HPNEW"):
        assert _message(await auth_client.get(route.format(key=key))) == f"Project '{key}' not found", key
    assert "HPNEW" not in _message(await auth_client.get(route.format(key="HPOLD")))


async def test_get_readable_by_key_names_the_key_as_written(
    auth_client: AsyncClient, db_session: AsyncSession, hidden: None
) -> None:
    user = auth_client.state.user
    for key in ("hpnew", "HPOLD", "hpnone"):
        with pytest.raises(NotFoundError) as caught:
            await ProjectService().get_readable_by_key(db_session, key, user)
        assert caught.value.message == f"Project '{key}' not found", key


async def test_logging_time_in_a_hidden_project_names_the_key_as_written(
    auth_client: AsyncClient, hidden: None
) -> None:
    body = {"hours": 1, "spent_on": "2026-12-01", "activity_id": 1}
    for key in ("HPOLD", "hpnew", "HPNONE"):
        resp = await auth_client.post(f"/api/v1/projects/{key}/time-entries/", json=body)
        assert _message(resp) == f"Project '{key.upper()}' not found", key
