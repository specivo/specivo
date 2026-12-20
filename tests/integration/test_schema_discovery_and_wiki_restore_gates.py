"""REST and MCP gate the same reads alike: metadata schema discovery and the wiki restore.

World: a private project ``SDG`` with issue tracking and wiki on, one metadata
schema and one page in the trash. ``reader`` reads issues only, ``janitor``
may delete wiki pages but not read the wiki, ``keeper`` holds both wiki
permissions. Discovery needs ``view_issues`` on both surfaces; restoring a
page needs ``view_wiki`` as well as ``delete_wiki_pages``, as the trash does.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import PermissionDeniedError
from specivo.mcp.tools.metadata import _list_metadata_schemas
from specivo.mcp.tools.wiki import _restore_wiki
from specivo.models.member import Member, MemberRole
from specivo.models.metadata_schema import MetadataSchema
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.integration.browser_session import token_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_PEOPLE = {
    "reader": ["view_issues"],
    "janitor": ["delete_wiki_pages"],
    "keeper": ["view_wiki", "delete_wiki_pages"],
}


@dataclass
class World:
    project: Project
    users: dict[str, User]
    slug: str


async def _member(db: AsyncSession, project: Project, user: User, permissions: list[str]) -> None:
    role = Role(name=f"SDG {user.login}", permissions=permissions, builtin=0)
    member = Member(user_id=user.id, project_id=project.id)
    db.add_all([role, member])
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    project = ProjectFactory.build(key="SDG", identifier="sdg", is_public=False)
    db_session.add(project)
    await db_session.flush()
    db_session.add_all([EnabledModule(project_id=project.id, name=m) for m in ("issue_tracking", "wiki")])
    db_session.add(
        MetadataSchema(
            project_id=project.id,
            name="Review",
            content_type="issue",
            schema_definition={"type": "object", "properties": {"reviewer": {"type": "string"}}},
        )
    )
    users: dict[str, User] = {}
    for name, permissions in _PEOPLE.items():
        user = UserFactory.build(login=f"sdg_{name}", status="active")
        db_session.add(user)
        await db_session.flush()
        await _member(db_session, project, user, permissions)
        users[name] = user
    author = UserFactory.build(login="sdg_author", status="active", is_admin=True)
    db_session.add(author)
    await db_session.flush()
    page, _content = await WikiService().create_page(db_session, project.id, "Old notes", "Text", author)
    await WikiService().delete_page(db_session, page.id, author)
    await db_session.commit()
    clear_role_cache(db_session)
    return World(project=project, users=users, slug=page.slug)


async def test_schema_discovery_needs_view_issues_on_rest_and_mcp(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    url = "/api/v1/projects/SDG/metadata-schemas/"
    resp = await client.get(url, headers=await token_headers(client, "sdg_reader"))
    assert resp.status_code == 200, resp.text
    assert [s["name"] for s in resp.json()] == ["Review"]
    assert "Review" in await _list_metadata_schemas(db_session, world.users["reader"], "SDG")

    resp = await client.get(url, headers=await token_headers(client, "sdg_keeper"))
    assert resp.status_code == 403, resp.text
    with pytest.raises(PermissionDeniedError):
        await _list_metadata_schemas(db_session, world.users["keeper"], "SDG")


async def test_restoring_a_page_needs_view_wiki_on_rest_and_mcp(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    url = f"/api/v1/projects/SDG/wiki/{world.slug}/restore/"
    resp = await client.post(url, headers=await token_headers(client, "sdg_janitor"))
    assert resp.status_code == 403, resp.text
    assert "Old notes" not in resp.text
    with pytest.raises(PermissionDeniedError):
        await _restore_wiki(db_session, world.users["janitor"], "SDG", world.slug)

    resp = await client.post(url, headers=await token_headers(client, "sdg_keeper"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "Old notes"
