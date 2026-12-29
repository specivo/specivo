"""The clients pages: who gets in, what each reader is shown, and that nothing tells of the rest.

``author`` manages the clients of the project, ``other_member`` those of the
other one, ``manager`` both; ``member`` sees clients and manages none.
"""

from __future__ import annotations

import html
import re

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.client import Client, ClientProject
from specivo.testing.no_ai import AiGuard
from tests.integration.admin_pages_world import Browser, frame_is_whole, value_of
from tests.integration.chat_world import chat as chat_path
from tests.integration.chat_world import create_chat
from tests.integration.client_world import NOTES, both, build_client_world, make_client, of
from tests.integration.meeting_world import World, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CLIENTS = "/clients/"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_client_world(db_session, "CLP")
    world.project.is_public = world.other.is_public = False
    await db_session.commit()
    return world


@pytest.fixture
def browser(client: AsyncClient, world: World) -> Browser:
    return Browser(client, world)


def _links(page: str) -> list[str]:
    return re.findall(r'data-testid="client-project" data-project="([^"]+)"', page)


# ---------------------------------------------------------------------------
# Who gets in
# ---------------------------------------------------------------------------


async def test_only_who_manages_clients_somewhere_gets_in(client: AsyncClient, world: World, browser: Browser) -> None:
    made = await make_client(client, world, "Harbour Lines")
    one = f"{CLIENTS}{made['key']}/"
    gets = [CLIENTS, CLIENTS + "_new/", CLIENTS + "_projects/", one, one + "edit/", one + "projects/"]
    posts = [CLIENTS, one + "edit/", one + "projects/", one + "archive/"]
    for who in ("member", "issues_only"):
        assert [(await browser.get(who, url)).status_code for url in gets] == [403] * len(gets), who
        assert [(await browser.post(who, url)).status_code for url in posts] == [403] * len(posts), who
        assert "sidebar-clients" not in (await browser.get(who, "/projects/")).text
    for who in ("author", "manager", "admin"):
        assert [(await browser.get(who, url)).status_code for url in gets] == [200] * len(gets), who
        assert "sidebar-clients" in (await browser.get(who, "/projects/")).text
    for headers in ({}, {"Authorization": f"Bearer {world.keys['author']}"}):
        for url in gets:
            assert (await client.get(url, headers=headers, follow_redirects=False)).headers["location"] == "/login/"


async def test_a_manager_of_clients_opens_nothing_of_the_administration(browser: Browser) -> None:
    for url in ("/admin/", "/admin/conversations/sources/", "/admin/conversations/erasure/"):
        assert (await browser.get("author", url)).status_code == 403


# ---------------------------------------------------------------------------
# What is hidden reads like nothing
# ---------------------------------------------------------------------------


async def test_a_hidden_client_reads_like_one_that_does_not_exist(
    client: AsyncClient, world: World, browser: Browser
) -> None:
    made = await make_client(client, world, "Harbour Lines", notes=NOTES)
    for tail in ("", "edit/", "projects/"):
        hidden = await browser.get("other_member", f"{CLIENTS}{made['key']}/{tail}")
        missing = await browser.get("other_member", f"{CLIENTS}no-such-client/{tail}")
        assert hidden.status_code == missing.status_code == 404
        assert "Harbour" not in hidden.text
    for tail in ("edit/", "projects/", "archive/"):
        hidden = await browser.post("other_member", f"{CLIENTS}{made['key']}/{tail}", name="x", lock_version="1")
        assert hidden.status_code == 404
    assert "Harbour" not in await browser.page("other_member", CLIENTS)
    assert "Harbour" not in await browser.page("other_member", CLIENTS + "?q=harbour&archived=true")


async def test_a_hidden_project_is_named_nowhere_not_even_in_a_refused_form(
    client: AsyncClient, world: World, browser: Browser
) -> None:
    made = await make_client(client, world, "Harbour Lines", who="manager", projects=both(world))
    page = await browser.page("author", f"{CLIENTS}{made['key']}/")
    assert _links(page) == [world.project.key]
    for url in (f"{CLIENTS}{made['key']}/", f"{CLIENTS}{made['key']}/projects/", CLIENTS):
        shown = await browser.page("author", url)
        assert world.other.name not in shown, url
        assert world.other.key not in shown, url
    offered = (await browser.get("author", CLIENTS + "_projects/")).json()
    assert [row["id"] for row in offered] == [world.project.key]

    answers = []
    for key in (world.other.key, "NOSUCH"):
        refused = await browser.post("author", CLIENTS, name="Quay", projects=[world.project.key, key])
        assert refused.status_code == 422
        assert world.other.name not in refused.text
        assert world.project.name in refused.text
        answers.append(re.sub(r'(csrf_token" value|nonce)="[^"]*"', "", refused.text).replace(key, "KEY"))
    assert answers[0] == answers[1]


async def test_the_page_lists_and_counts_only_chats_its_reader_may_open(
    client: AsyncClient, world: World, browser: Browser
) -> None:
    made = await make_client(client, world, "Harbour Lines")
    for title, fields in (("Berth plan", {"access": "project"}), ("Secret tariff", {"members": ["author"]})):
        chat = await create_chat(client, world, title=title, **fields)
        body = {"client_id": made["id"], "lock_version": chat["lock_version"]}
        linked = await call(client, world, "author", "PATCH", chat_path(world, chat["number"]), json=body)
        assert linked.status_code == 200, linked.text
    await create_chat(client, world, title="Another matter", access="project")
    url = f"{CLIENTS}{made['key']}/"
    for who, titles in (
        ("author", {"Berth plan", "Secret tariff"}),
        ("manager", {"Berth plan"}),
        ("admin", {"Berth plan"}),
    ):
        page = await browser.page(who, url)
        shown = {title for title in ("Berth plan", "Secret tariff", "Another matter") if title in page}
        rows = page.count('data-testid="client-chat"')
        if who == "admin":
            assert "Another matter" not in shown
            assert f"Chats you can open ({rows})" in page
            continue
        assert shown == titles, who
        assert rows == len(titles)
        assert f"Chats you can open ({len(titles)})" in page, who


async def test_notes_are_for_who_may_change_the_client(client: AsyncClient, world: World, browser: Browser) -> None:
    """``other_member`` manages clients of the other project alone: they use this client and change nothing."""
    made = await make_client(client, world, "Harbour Lines", who="manager", projects=both(world), notes=NOTES)
    url = f"{CLIENTS}{made['key']}/"
    assert NOTES in await browser.page("author", url)
    page = await browser.page("other_member", url)
    assert "Harbour Lines" in page
    assert NOTES not in page
    assert 'data-testid="client-edit"' not in page
    assert world.project.key + '"' not in page
    for tail in ("edit/", "projects/", "archive/"):
        assert (await browser.post("other_member", url + tail, name="Mine")).status_code == 403


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------


async def test_a_client_is_made_changed_and_archived(world: World, db_session: AsyncSession, browser: Browser) -> None:
    where = await browser.saved(
        "manager",
        CLIENTS,
        name="Harbour Lines",
        notes=NOTES,
        projects=[world.project.key, world.other.key],
        dedicated=[world.other.key],
        home_project=world.other.key,
    )
    assert where == f"{CLIENTS}harbour-lines/?notice=created"
    url = CLIENTS + "harbour-lines/"
    page = await browser.page("manager", where)
    assert 'data-testid="client-notice"' in page
    assert _links(page) == sorted([world.project.key, world.other.key])
    row = (await db_session.scalars(select(Client))).one()
    assert row.home_project_id == world.other.id
    links = await db_session.scalars(select(ClientProject).where(ClientProject.dedicated))
    assert [link.project_id for link in links] == [world.other.id]

    form = await browser.page("manager", url + "edit/")
    stale = value_of(form, "lock_version")
    await browser.saved("manager", url + "edit/", name="Harbour Group", notes="", lock_version=stale)
    refused = await browser.post("manager", url + "edit/", name="Too late", lock_version=stale)
    assert refused.status_code == 422
    assert "changed by someone else" in refused.text
    assert 'value="Too late"' in refused.text
    assert frame_is_whole(refused.text)

    page = await browser.page("manager", url)
    where = await browser.saved("manager", url + "archive/", archived="1", lock_version=value_of(page, "lock_version"))
    page = await browser.page("manager", where)
    assert 'data-testid="client-archived"' in page
    assert "Harbour Group" not in await browser.page("manager", CLIENTS)
    assert "Harbour Group" in await browser.page("manager", CLIENTS + "?archived=true")
    await browser.saved("manager", url + "archive/", archived="0", lock_version=value_of(page, "lock_version"))
    assert "Harbour Group" in await browser.page("manager", CLIENTS)


async def test_the_home_moves_to_a_project_linked_in_the_same_form(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    """From one project to the other in one save: the new link first, then the home, then the old link."""
    made = await make_client(client, world, "Harbour Lines", who="manager")
    url = f"{CLIENTS}{made['key']}/projects/"
    version = value_of(await browser.page("manager", url), "lock_version")
    gone = await browser.post("manager", url, projects=[world.other.key], lock_version=version)
    assert gone.status_code == 422
    assert "The home project stays linked" in gone.text
    await browser.saved("manager", url, projects=[world.other.key], home_project=world.other.key, lock_version=version)
    row = (await db_session.scalars(select(Client).execution_options(populate_existing=True))).one()
    assert row.home_project_id == world.other.id
    assert _links(await browser.page("manager", f"{CLIENTS}{made['key']}/")) == [world.other.key]


async def test_projects_the_reader_cannot_see_stay_linked(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    made = await make_client(client, world, "Harbour Lines", who="manager", projects=both(world))
    url = f"{CLIENTS}{made['key']}/projects/"
    version = value_of(await browser.page("author", url), "lock_version")
    await browser.saved(
        "author",
        url,
        projects=[world.project.key],
        dedicated=[world.project.key],
        home_project=world.project.key,
        lock_version=version,
    )
    links = await db_session.scalars(select(ClientProject.project_id))
    assert set(links) == {world.project.id, world.other.id}


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"name": " "}, "client-name"),
        ({"name": "x" * 201}, "client-name"),
        ({"notes": "x" * 20_001}, "client-notes"),
        ({"projects": []}, "client-projects"),
    ],
)
async def test_a_refused_form_names_the_field(world: World, browser: Browser, changes: dict, field: str) -> None:
    form = {"name": "Quay", "notes": "", "projects": [world.project.key], **changes}
    refused = await browser.post("author", CLIENTS, **form)
    assert refused.status_code == 422
    assert f'id="{field}-error"' in refused.text
    assert frame_is_whole(refused.text)


async def test_a_name_that_is_taken_is_said_at_the_name(client: AsyncClient, world: World, browser: Browser) -> None:
    await make_client(client, world, "Harbour Lines")
    refused = await browser.post("author", CLIENTS, name="harbour lines", projects=[world.project.key])
    assert refused.status_code == 422
    assert 'id="client-name-error"' in refused.text


async def test_clients_without_a_home_have_a_place_for_administrators(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    await make_client(client, world, "Quay Services", projects=of(world))
    assert 'data-testid="clients-without-home"' not in await browser.page("admin", CLIENTS)
    made = await make_client(client, world, "Harbour Lines")
    await db_session.execute(update(Client).where(Client.key == made["key"]).values(home_project_id=None))
    await db_session.commit()
    assert "1 client was deleted" in await browser.page("admin", CLIENTS)
    lost = await browser.page("admin", CLIENTS + "?without_home=true")
    assert "Harbour Lines" in lost
    assert "Quay Services" not in lost
    page = await browser.page("author", CLIENTS + "?without_home=true")
    assert 'data-testid="clients-without-home"' not in page
    assert "Quay Services" in page  # the filter is not theirs

    url = f"{CLIENTS}{made['key']}/projects/"
    version = value_of(await browser.page("admin", url), "lock_version")
    await browser.saved(
        "admin", url, projects=[world.project.key], home_project=world.project.key, lock_version=version
    )
    assert 'data-testid="clients-without-home"' not in await browser.page("admin", CLIENTS)


async def test_words_of_a_client_are_escaped(world: World, browser: Browser) -> None:
    name = "<img src=x onerror=alert(1)>"
    where = await browser.saved("author", CLIENTS, name=name, notes=name, projects=[world.project.key])
    resp = await browser.get("author", where)
    assert name not in resp.text
    assert name in html.unescape(resp.text)
