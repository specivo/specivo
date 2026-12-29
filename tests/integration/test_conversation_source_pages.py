"""Administration → Conversations → Sources, and who gets into the section.

- Every page and form of the section is for global administrators.
- A new source makes a service account that may send messages and nothing
  else, and shows its key once: on no later page, and nowhere in the log.
- A refused form names its fields, keeps what was typed, and keeps the frame
  of the page. Nothing of it is stored.
"""

from __future__ import annotations

import html
import re

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.source import Source
from specivo.core.exceptions import ConflictError, PermissionDeniedError
from specivo.models.auth import ApiKey
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import account_admin
from specivo.services.conversation_bots import NewKey
from specivo.testing.no_ai import AiGuard
from tests.integration.admin_pages_world import ADMIN, Browser, frame_is_whole, value_of
from tests.integration.browser_session import replayed_headers, token_headers
from tests.integration.client_world import build_client_world
from tests.integration.ingest_world import make_code
from tests.integration.meeting_world import World, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SOURCES = ADMIN + "sources/"
PAGES = [
    ADMIN,
    SOURCES,
    SOURCES + "new/",
    SOURCES + "projects/",
    SOURCES + "accounts/",
    SOURCES + "1/",
    ADMIN + "notice/",
    ADMIN + "notice/en/",
    ADMIN + "notice/add/?language=th",
    ADMIN + "retention/",
    ADMIN + "erasure/",
    ADMIN + "erasure/new/",
    ADMIN + "erasure/people/",
    ADMIN + "erasure/1/",
]
FORMS = [
    SOURCES,
    SOURCES + "1/",
    SOURCES + "1/status/",
    SOURCES + "1/key/",
    ADMIN + "notice/details/",
    ADMIN + "notice/en/",
    ADMIN + "erasure/",
    ADMIN + "erasure/1/confirm/",
]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_client_world(db_session, "CSP")


@pytest.fixture
def browser(client: AsyncClient, world: World) -> Browser:
    return Browser(client, world)


def _form(world: World, **changes: object) -> dict:
    return {
        "kind": "telegram",
        "name": "Harbour bot",
        "account": "new",
        "login": "harbour-bot",
        "projects": [world.project.key],
        "require_notice": "1",
        "on_source_delete": "purge",
        "default_access": "members",
        **changes,
    }


async def _count(db: AsyncSession, model: type) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


def _key_in(page: str) -> str:
    return value_of(html.unescape(page).replace('type="text" readonly', 'name="key"').replace("\n", " "), "key")


# ---------------------------------------------------------------------------
# Who gets in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["manager", "author", "member"])
async def test_only_administrators_open_the_section(browser: Browser, who: str) -> None:
    """``manager`` holds every permission of a project, ``author`` manages its clients."""
    refused = [(await browser.get(who, url)).status_code for url in PAGES]
    assert refused == [403] * len(PAGES)
    refused = [(await browser.post(who, url)).status_code for url in FORMS]
    assert refused == [403] * len(FORMS)


async def test_a_visitor_is_sent_to_sign_in_and_a_key_opens_nothing(client: AsyncClient, world: World) -> None:
    for headers in ({}, {"Authorization": f"Bearer {world.keys['admin']}"}):
        for url in PAGES:
            resp = await client.get(url, headers=headers, follow_redirects=False)
            assert (resp.status_code, resp.headers["location"]) == (307, "/login/"), url
        for url in FORMS:
            assert (await client.post(url, headers=headers, follow_redirects=False)).status_code in (307, 403), url


async def test_a_login_token_of_an_administrator_opens_nothing(client: AsyncClient, world: World) -> None:
    """Neither sent as a header nor replayed as the cookie: the pages name people, as the erasure API does."""
    login = world.user("admin").login
    for headers in (await token_headers(client, login), await replayed_headers(client, login)):
        for url in PAGES:
            assert (await client.get(url, headers=headers, follow_redirects=False)).status_code == 403, url
        for url in FORMS:
            assert (await client.post(url, headers=headers, follow_redirects=False)).status_code == 403, url


async def test_an_administrator_opens_the_section_from_the_dashboard(browser: Browser) -> None:
    assert f'href="{ADMIN}"' in (await browser.get("admin", "/admin/")).text
    assert (await browser.get("admin", ADMIN)).headers["location"] == SOURCES
    assert "No bot is connected yet" in await browser.page("admin", SOURCES)


# ---------------------------------------------------------------------------
# A new source
# ---------------------------------------------------------------------------


async def test_a_source_gets_an_account_that_only_sends_and_its_key_once(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    resp = await browser.post("admin", SOURCES, **_form(world))
    assert resp.status_code == 201, resp.text
    raw_key = _key_in(resp.text)
    assert raw_key.startswith("spv_")
    assert "read nothing there" in resp.text
    assert frame_is_whole(resp.text)

    source = (await db_session.scalars(select(Source))).one()
    assert (source.kind, source.name, source.status) == ("telegram", "Harbour bot", "active")
    account = await db_session.get(User, source.service_account_id)
    assert account is not None
    assert (account.login, account.is_service_account, account.password_hash) == ("harbour-bot", True, None)
    held = await db_session.execute(
        select(Member.project_id, Role.permissions)
        .join(MemberRole, MemberRole.member_id == Member.id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(Member.user_id == account.id)
    )
    assert held.tuples().all() == [(world.project.id, ["ingest_conversations"])]
    key = (await db_session.scalars(select(ApiKey).where(ApiKey.user_id == account.id))).one()
    assert key.scopes == {"projects": [world.project.id]}

    # Never again: not on its page, not in the list, not in the audit log.
    for url in (f"{SOURCES}{source.id}/", SOURCES, f"/admin/users/{account.id}/"):
        assert raw_key not in (await browser.get("admin", url)).text, url
    rows = await db_session.scalars(select(SecurityAuditLog))
    assert raw_key not in str([row.details for row in rows])

    # The key does what it is for: the bot connects a chat with a code, and reads nothing.
    code = await make_code(client, world)
    bot = {"Authorization": f"Bearer {raw_key}"}
    chat = f"/api/v1/conversation-sources/{source.id}/chats/-100200/"
    body = {"title": "Berth plan", "type": "group", "connect_code": code}
    connected = await client.put(chat, json=body, headers=bot)
    assert connected.status_code in (200, 201), connected.text
    listing = await client.get(f"/api/v1/projects/{world.project.key}/conversations/", headers=bot)
    assert listing.status_code in (403, 404)
    row = html.unescape((await browser.get("admin", SOURCES)).text)
    assert re.search(r'data-testid="source-chats">1<', row)


async def test_every_step_is_audited(world: World, db_session: AsyncSession, browser: Browser) -> None:
    assert (await browser.post("admin", SOURCES, **_form(world))).status_code == 201
    rows = list(await db_session.scalars(select(SecurityAuditLog).order_by(SecurityAuditLog.id)))
    mine = [r for r in rows if r.user_id == world.user("admin").id]
    actions = [(r.event_type, r.details.get("action")) for r in mine]
    for wanted in (
        ("member_change", "user_created"),
        ("member_change", "added"),
        ("conversation_source_created", None),
        ("member_change", "api_key_created"),
    ):
        assert wanted in actions, wanted


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"name": "  "}, "source-name"),
        ({"name": "x" * 101}, "source-name"),
        ({"login": "Harbour Bot"}, "source-login"),
        ({"login": ""}, "source-login"),
        ({"projects": []}, "source-projects"),
        ({"projects": ["NOSUCH"]}, "source-projects"),
        ({"projects": [f"P{n}" for n in range(51)]}, "source-projects"),
        ({"kind": "pigeon"}, "source-kind"),
        ({"on_source_delete": "shred"}, "source-delete"),
        ({"default_access": "world"}, "source-access"),
        ({"account": "existing", "service_account_id": ""}, "source-account"),
        ({"account": "existing", "service_account_id": "999999"}, "source-account"),
    ],
)
async def test_a_refused_form_names_the_field_and_stores_nothing(
    world: World, db_session: AsyncSession, browser: Browser, changes: dict, field: str
) -> None:
    before = [await _count(db_session, model) for model in (User, Source, ApiKey, Member)]
    resp = await browser.post("admin", SOURCES, **_form(world, **changes))
    assert resp.status_code == 422, resp.text
    assert f'id="{field}-error"' in resp.text
    assert "Harbour bot" in resp.text or "name" in changes
    assert frame_is_whole(resp.text)
    assert [await _count(db_session, model) for model in (User, Source, ApiKey, Member)] == before


async def test_a_login_that_is_taken_is_said_at_the_login(world: World, browser: Browser) -> None:
    resp = await browser.post("admin", SOURCES, **_form(world, login=world.user("member").login))
    assert resp.status_code == 422
    assert 'id="source-login-error"' in resp.text


async def test_the_same_form_sent_twice_at_once(
    world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second passed the check before the first was stored: a conflict, and nothing else is lost."""

    async def free(*_args: object) -> None:
        return None

    twin = User(
        login=world.user("member").login.upper(), email="twin@example.com", display_name="Twin", status="active"
    )
    before = await _count(db_session, User)
    with monkeypatch.context() as patch:
        patch.setattr(db_session, "scalar", free)
        with pytest.raises(ConflictError):
            await account_admin.add_account(db_session, twin, world.user("admin"))
    assert await _count(db_session, User) == before


async def test_a_project_without_the_module_is_not_offered_and_is_refused(
    world: World, db_session: AsyncSession, browser: Browser
) -> None:
    module = await db_session.scalars(
        select(EnabledModule).where(EnabledModule.project_id == world.other.id, EnabledModule.name == "conversations")
    )
    await db_session.delete(module.one())
    await db_session.commit()
    offered = (await browser.get("admin", f"{SOURCES}projects/?q={world.prefix}")).json()
    assert [row["id"] for row in offered] == [world.project.key]
    resp = await browser.post("admin", SOURCES, **_form(world, projects=[world.other.key]))
    assert resp.status_code == 422
    assert "Turn on the Conversations module" in resp.text


async def test_an_account_there_is_keeps_its_keys_and_gets_no_new_one(
    world: World, db_session: AsyncSession, browser: Browser
) -> None:
    robot = world.user("autonomous")
    offered = (await browser.get("admin", f"{SOURCES}accounts/?q={robot.login}")).json()
    assert [row["id"] for row in offered] == [str(robot.id)]
    people = (await browser.get("admin", f"{SOURCES}accounts/?q={world.user('member').login}")).json()
    assert people == []
    keys = await _count(db_session, ApiKey)
    where = await browser.saved(
        "admin", SOURCES, **_form(world, account="existing", service_account_id=str(robot.id), projects=[])
    )
    assert "Source created." in await browser.page("admin", where)
    assert await _count(db_session, ApiKey) == keys


# ---------------------------------------------------------------------------
# One source
# ---------------------------------------------------------------------------


async def _made(world: World, db: AsyncSession, browser: Browser) -> Source:
    assert (await browser.post("admin", SOURCES, **_form(world))).status_code == 201
    return (await db.scalars(select(Source))).one()


async def _settings(browser: Browser, source: Source, **changes: object) -> dict:
    page = await browser.page("admin", f"{SOURCES}{source.id}/")
    form = {
        "lock_version": value_of(page, "lock_version"),
        "account": "existing",
        "name": source.name,
        "service_account_id": str(source.service_account_id),
        "require_notice": "1",
        "on_source_delete": "purge",
        "default_access": "members",
    }
    return {**form, **changes}


async def test_settings_are_saved_and_a_stale_form_is_refused(
    world: World, db_session: AsyncSession, browser: Browser
) -> None:
    source = await _made(world, db_session, browser)
    url = f"{SOURCES}{source.id}/"
    stale = await _settings(browser, source, name="Too late")
    form = await _settings(browser, source, name="Quay bot", on_source_delete="hide", default_access="project")
    del form["require_notice"]
    assert "Source saved." in await browser.page("admin", await browser.saved("admin", url, **form))
    await db_session.refresh(source)
    assert source.name == "Quay bot"
    assert source.settings == {"require_notice": False, "on_source_delete": "hide", "default_access": "project"}

    refused = await browser.post("admin", url, **stale)
    assert refused.status_code == 422
    assert "changed by someone else" in refused.text
    assert "Too late" in refused.text
    await db_session.refresh(source)
    assert source.name == "Quay bot"


async def test_a_source_is_paused_and_resumed(world: World, db_session: AsyncSession, browser: Browser) -> None:
    source = await _made(world, db_session, browser)
    url = f"{SOURCES}{source.id}/"
    version = value_of(await browser.page("admin", url), "lock_version")
    page = await browser.page(
        "admin", await browser.saved("admin", url + "status/", status="paused", lock_version=version)
    )
    assert "Source paused." in page
    assert 'data-status="paused"' in page
    refused = await browser.post("admin", url + "status/", status="active", lock_version=version)
    assert refused.status_code == 409
    await browser.saved("admin", url + "status/", status="active", lock_version=value_of(page, "lock_version"))
    await db_session.refresh(source)
    assert source.status == "active"


async def test_another_key_opens_more_projects_and_is_shown_once(
    world: World, db_session: AsyncSession, browser: Browser
) -> None:
    source = await _made(world, db_session, browser)
    url = f"{SOURCES}{source.id}/"
    resp = await browser.post("admin", url + "key/", projects=[world.other.key])
    assert resp.status_code == 201, resp.text
    raw_key = _key_in(resp.text)
    keys = list(
        await db_session.scalars(select(ApiKey).where(ApiKey.user_id == source.service_account_id).order_by(ApiKey.id))
    )
    assert [key.is_active for key in keys] == [True, True]
    assert set(keys[1].scopes["projects"]) == {world.project.id, world.other.id}
    page = await browser.page("admin", url)
    assert raw_key not in page
    assert f"{world.other.key}" in page
    assert 'data-testid="source-wide"' not in page


async def test_a_source_without_an_account_gets_no_key(
    world: World, db_session: AsyncSession, browser: Browser
) -> None:
    source = await _made(world, db_session, browser)
    account = await db_session.get_one(User, source.service_account_id)
    account.status = "locked"
    await db_session.commit()
    keys = await _count(db_session, ApiKey)
    resp = await browser.post("admin", f"{SOURCES}{source.id}/key/")
    assert resp.status_code == 422
    assert await _count(db_session, ApiKey) == keys

    # Everything else can still be changed; the source keeps the account it has.
    form = await _settings(browser, source, name="Quay bot", service_account_id="")
    await browser.saved("admin", f"{SOURCES}{source.id}/", **form)
    await db_session.refresh(source)
    assert (source.name, source.service_account_id) == ("Quay bot", account.id)


async def test_a_locked_account_goes_on_sending_and_the_page_says_so(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    """A lock stops passwords, not keys: only a deactivated or deleted account sends nothing."""
    made = await browser.post("admin", SOURCES, **_form(world))
    bot = {"Authorization": f"Bearer {_key_in(made.text)}"}
    source = (await db_session.scalars(select(Source))).one()
    account = await db_session.get_one(User, source.service_account_id)
    url = f"{SOURCES}{source.id}/"
    chat = f"/api/v1/conversation-sources/{source.id}/chats/-100200/"

    async def connects() -> int:
        body = {"title": "Berth plan", "type": "group", "connect_code": await make_code(client, world)}
        return (await client.put(chat, json=body, headers=bot)).status_code

    async def shown(page: str, testid: str) -> str:
        found = re.search(rf'data-testid="{testid}">(.*?)</dd>', page, re.DOTALL)
        assert found
        return found[1]

    account.status = "locked"
    await db_session.commit()
    assert await connects() in (200, 201)
    page = await browser.page("admin", url)
    facts = await shown(page, "source-service-account")
    assert f'href="/admin/users/{account.id}/">harbour-bot<' in facts
    assert "Locked: its API keys still work. Revoke them, or deactivate the account." in facts
    assert world.project.key in await shown(page, "source-sends-to")
    assert "nobody can send" not in page
    assert 'data-testid="source-key-form"' not in page
    listed = await browser.page("admin", SOURCES)
    assert "harbour-bot" in listed
    assert "Locked, can still send" in listed

    account.status = "deactivated"
    await db_session.commit()
    assert await connects() == 401
    page = await browser.page("admin", url)
    assert "Deactivated: nobody can send" in await shown(page, "source-service-account")
    assert "No project" in await shown(page, "source-sends-to")
    assert "Deactivated: nobody can send" in await browser.page("admin", SOURCES)

    source.service_account_id = None
    await db_session.commit()
    assert "None: nobody can send" in await shown(await browser.page("admin", url), "source-service-account")
    assert "None: nobody can send" in await browser.page("admin", SOURCES)


async def test_an_administrator_is_no_bot(world: World, db_session: AsyncSession, browser: Browser) -> None:
    source = await _made(world, db_session, browser)
    robot = world.user("autonomous")
    robot.is_admin = True
    await db_session.commit()
    assert (await browser.get("admin", f"{SOURCES}accounts/?q={robot.login}")).json() == []
    refused = await browser.post(
        "admin", SOURCES, **_form(world, account="existing", service_account_id=str(robot.id), projects=[])
    )
    assert refused.status_code == 422
    assert "is not an administrator" in refused.text
    url = f"{SOURCES}{source.id}/"
    form = await _settings(browser, source, service_account_id=str(robot.id))
    assert (await browser.post("admin", url, **form)).status_code == 422

    # One that became an administrator later: said, and no further key.
    account = await db_session.get_one(User, source.service_account_id)
    account.is_admin = True
    await db_session.commit()
    page = await browser.page("admin", url)
    assert "is an administrator, and no bot should be one" in page
    assert 'data-testid="source-key-form"' not in page
    keys = await _count(db_session, ApiKey)
    assert (await browser.post("admin", url + "key/")).status_code == 422
    assert await _count(db_session, ApiKey) == keys


async def test_a_form_sent_twice_counts_once(world: World, db_session: AsyncSession, browser: Browser) -> None:
    robot = world.user("autonomous")
    form = _form(world, account="existing", service_account_id=str(robot.id), projects=[])
    form["form_token"] = value_of(await browser.page("admin", SOURCES + "new/"), "form_token")
    # A refused form comes back with a token of its own, so it can be sent again once it is right.
    refused = await browser.post("admin", SOURCES, **{**form, "name": ""})
    assert value_of(refused.text, "form_token") != form["form_token"]
    where = await browser.saved("admin", SOURCES, **form)
    twice = await browser.post("admin", SOURCES, **form)
    assert twice.status_code == 422
    assert "sent already" in twice.text
    assert await _count(db_session, Source) == 1

    url = where.split("?")[0]
    token = value_of(await browser.page("admin", url), "form_token")
    keys = await _count(db_session, ApiKey)
    data = {"projects": [world.project.key], "form_token": token}
    # Refused, then right: the page of before, reached by going back, is as good as new.
    assert (await browser.post("admin", url + "key/", **{**data, "projects": ["NOSUCH"]})).status_code == 422
    assert (await browser.post("admin", url + "key/", **data)).status_code == 201
    twice = await browser.post("admin", url + "key/", **data)
    assert twice.status_code == 422
    assert "sent already" in twice.text
    assert await _count(db_session, ApiKey) == keys + 1


async def test_a_key_is_made_by_who_is_an_administrator_still(
    world: World, db_session: AsyncSession, browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked again once the source is locked: the page let them in a moment before."""
    source = await _made(world, db_session, browser)
    keys = await _count(db_session, ApiKey)

    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionDeniedError("Admin access required")

    monkeypatch.setattr("specivo.conversations.access.recheck_instance_admin", refuse)
    refused = await browser.post("admin", f"{SOURCES}{source.id}/key/", projects=[world.other.key])
    assert refused.status_code == 403
    assert 'data-testid="source-key-form"' not in refused.text
    assert await _count(db_session, ApiKey) == keys


async def test_a_nul_character_is_refused(world: World, db_session: AsyncSession, browser: Browser) -> None:
    for url in (SOURCES + "projects/", SOURCES + "accounts/", ADMIN + "erasure/people/"):
        assert (await browser.get("admin", url + "?q=a%00b")).status_code == 422, url
    for changes in ({"name": "Quay\x00bot"}, {"login": "quay\x00bot"}, {"projects": ["QUAY\x00"]}):
        assert (await browser.post("admin", SOURCES, **_form(world, **changes))).status_code == 422, changes
    assert await _count(db_session, Source) == 0


async def test_the_raw_key_is_in_no_repr(world: World) -> None:
    key = NewKey(1, "Quay bot", "quay-bot", "spv_secret", [], only_sends=True)
    assert "spv_secret" not in repr(key)


async def test_a_key_that_can_do_more_is_not_said_to_only_send(
    world: World, db_session: AsyncSession, browser: Browser
) -> None:
    """``autonomous`` is an Editor: a bot with its key could read the project."""
    robot = world.user("autonomous")
    form = _form(world, account="existing", service_account_id=str(robot.id), projects=[])
    await browser.saved("admin", SOURCES, **form)
    source = (await db_session.scalars(select(Source))).one()
    page = await browser.page("admin", f"{SOURCES}{source.id}/")
    assert page.index('data-testid="source-wide"') < page.index('data-testid="source-key-wide"')
    assert page.index('data-testid="source-key-wide"') < page.index('data-testid="source-new-key"')
    resp = await browser.post("admin", f"{SOURCES}{source.id}/key/", projects=[world.project.key])
    assert resp.status_code == 201, resp.text
    assert 'data-testid="source-minted-wide"' in resp.text
    assert "read nothing there" not in resp.text


async def test_an_unknown_source_is_not_found(browser: Browser) -> None:
    assert (await browser.get("admin", SOURCES + "999999/")).status_code == 404
    assert (await browser.post("admin", SOURCES + "999999/key/")).status_code == 404
