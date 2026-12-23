"""Shared setup for the link provenance read and review tests: people, agents, concept mentions.

Not a test module. Builds on ``link_graph_helpers`` (two projects, an admin and
a reader): Alex may edit issues, Priya may only read them, ``bot`` is a service
account working for Alex and ``loner`` one working for nobody. Mentions are
written as rows, the way an extraction run stores them, so no model is called.
"""

from __future__ import annotations

from dataclasses import dataclass

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.concept_extraction import ENABLED_SETTING, normalize_name
from specivo.services.permission_service import clear_role_cache
from specivo.services.provenance import AGENT_CONFIRM_SETTING
from specivo.testing.browser_client import browser_cookies
from tests.factories.user import TEST_PASSWORD, ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

EDITING = ["view_issues", "view_wiki", "edit_issues", "manage_issue_relations", "manage_wiki"]
READING = ["view_issues", "view_wiki"]


@dataclass
class Cast:
    world: World
    alex: User
    priya: User
    bot: User  # a service account working for Alex
    loner: User  # a service account working for nobody


async def build_cast(db: AsyncSession, prefix: str) -> Cast:
    """The world of *prefix*, with concept extraction on in its home project, and the four people."""
    world = await build_world(db, prefix)
    low = prefix.lower()
    alex = UserFactory.build(login=f"{low}_alex", status="active")
    priya = UserFactory.build(login=f"{low}_priya", status="active")
    db.add_all([alex, priya])
    await db.flush()
    bot = ServiceAccountFactory.build(login=f"{low}_bot", status="active", works_for_id=alex.id)
    loner = ServiceAccountFactory.build(login=f"{low}_loner", status="active")
    db.add_all([bot, loner])
    await db.commit()
    for user in (alex, bot, loner):
        await grant(db, user, world.home, EDITING)
    await grant(db, priya, world.home, READING)
    world.home.settings = {**(world.home.settings or {}), ENABLED_SETTING: True}
    await db.commit()
    return Cast(world, alex, priya, bot, loner)


async def add_permissions(db: AsyncSession, user: User, project: Project, permissions: list[str]) -> None:
    """Add *permissions* to the role ``grant`` gave *user* in *project*, or grant them when it gave none."""
    role = (await db.execute(select(Role).where(Role.name == f"role-{project.key}-{user.login}"))).scalar_one_or_none()
    if role is None:
        await grant(db, user, project, permissions)
        return
    role.permissions = sorted({*role.permissions, *permissions})
    await db.commit()
    clear_role_cache(db)


async def allow_agents(db: AsyncSession, project: Project, allowed: bool = True) -> None:
    project.settings = {**(project.settings or {}), AGENT_CONFIRM_SETTING: allowed}
    await db.commit()


async def mention(
    db: AsyncSession,
    source: Issue,
    name: str,
    *,
    on_behalf_of: User | None = None,
    autonomous: bool = False,
    confidence: float = 0.9,
) -> ConceptMention:
    """A concept mention as an extraction run stores it: origin ``llm``, unconfirmed."""
    normalized = normalize_name(name)
    assert normalized is not None
    concept = (
        await db.execute(
            select(EntityConcept).where(
                EntityConcept.project_id == source.project_id, EntityConcept.normalized == normalized
            )
        )
    ).scalar_one_or_none()
    if concept is None:
        concept = EntityConcept(project_id=source.project_id, name=name, normalized=normalized, kind="feature")
        db.add(concept)
        await db.flush()
        # Its name is its primary term, as extraction stores it.
        db.add(
            ConceptTerm(
                concept_id=concept.id, project_id=source.project_id, term=name, normalized=normalized, is_primary=True
            )
        )
    row = ConceptMention(
        concept_id=concept.id,
        source_issue_id=source.id,
        passage=name,
        span_start=0,
        span_end=len(name),
        confidence=confidence,
        origin="llm",
        origin_detail="small-model",
        created_on_behalf_of_id=on_behalf_of.id if on_behalf_of is not None else None,
        created_autonomous=autonomous,
    )
    db.add(row)
    await db.commit()
    return row


async def stored(db: AsyncSession, model: type, row_id: int):
    """The row as stored now (a request wrote it through its own session object)."""
    stmt = select(model).where(model.id == row_id).execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one()


def _forget_credentials(client: AsyncClient) -> None:
    client.cookies.clear()
    client.headers.pop("Authorization", None)
    client.headers.pop("x-csrf-token", None)


async def use_key(client: AsyncClient, db: AsyncSession, user: User, scopes: dict | None = None) -> int:
    key, raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key", scopes=scopes)
    await db.commit()
    _forget_credentials(client)
    client.headers["Authorization"] = f"Bearer {raw}"
    return key.id


async def _login_token(client: AsyncClient, user: User) -> str:
    _forget_credentials(client)
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def use_login_token(client: AsyncClient, user: User) -> None:
    """Sign in as a person with a login token sent as ``Authorization: Bearer``: the person, but not a browser."""
    client.headers["Authorization"] = f"Bearer {await _login_token(client, user)}"


async def use_browser(client: AsyncClient, user: User) -> None:
    """Sign in as a person in a browser: the session cookie and its binding, with the CSRF token a page sends."""
    for name, value in browser_cookies(user).items():
        client.cookies.set(name, value)
    resp = await client.get("/api/v1/auth/sessions/")
    assert resp.status_code == 200, resp.text
    # A client that already holds a CSRF cookie gets no new one: keep it.
    csrf = next(
        (
            value.split("=", 1)[1].split(";")[0].strip()
            for key, value in resp.headers.multi_items()
            if key.lower() == "set-cookie" and value.startswith("csrf_token=")
        ),
        client.cookies.get("csrf_token"),
    )
    assert csrf, "no CSRF token"
    client.cookies.set("csrf_token", csrf)
    client.headers["x-csrf-token"] = csrf
