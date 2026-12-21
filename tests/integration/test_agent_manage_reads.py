"""Reads gated on a write permission bind an agent to its person (world: ``on_behalf_setup_world``).

In ``home`` every agent holds ``manage_project`` and ``delete_wiki_pages``.
``dana`` only reads there, so her agent ``for_dana`` must not read what
those permissions gate: a project's webhooks and their deliveries, its
repository integrations and their deliveries, its (and an issue's) agent
sessions and API client windows, its computed metadata, concept extraction,
link graph and search status, metadata schemas and presets, and the wiki
trash. Each such read answers ``for_dana`` the
403 a person without the permission gets, with the guard's code, audited as
``on_behalf_of_refused`` and naming the permission. A list that only shows
more to holders (API client windows) is empty for her instead, unaudited.
``for_alex`` (for a member who holds them) and ``loner`` (autonomous) read
as before; ``for_priya``'s person cannot reach ``home``: 404, as for every
project read. (Billing rates are read with ``view_time_entries``, a read
permission bound in ``check_permission``, and their router is not served.)
"""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.webhook_service import WebhookService
from tests.integration.on_behalf_rest import headers, hidden, refused, send
from tests.integration.on_behalf_setup_world import ALLOWED, Setup, build_setup_world
from tests.integration.on_behalf_writes_world import REFUSED, grant, refusals

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Reads gated on ``manage_project``. ``{home}`` is ``home``'s key, ``{hook}`` its webhook, ``{schema}``
#: its metadata schema, ``{seed}`` an issue every person here sees. An id that does not exist is
#: enough where the permission is checked before the lookup.
MANAGE_PROJECT_READS = (
    "/projects/{home}/webhooks/",
    "/projects/{home}/webhooks/{hook}/deliveries/",
    "/projects/{home}/repositories/",
    "/projects/{home}/repositories/999999/",
    "/projects/{home}/repositories/999999/deliveries/",
    "/projects/{home}/agent-sessions/999999/",
    "/projects/{home}/agent-sessions/999999/events/",
    "/projects/{home}/agent-sessions/by-connection/999999/",
    "/issues/{seed}/agent-sessions/",
    "/projects/{home}/concept-extraction/",
    "/projects/{home}/links/rebuild/status/",
    "/projects/{home}/links/stats/",
    "/projects/{home}/search/fts/",
    "/projects/{home}/search/reindex/status/",
    "/admin/projects/{home}/metadata-schemas/",
    "/admin/projects/{home}/metadata-schemas/{schema}/",
    "/admin/projects/{home}/metadata-schemas/{schema}/usage/",
    "/admin/projects/{home}/metadata-presets/",
)


#: The id of ``home``'s webhook, set by the fixture (a plain value survives a rollback).
_HOOK: dict[str, int] = {}


@pytest.fixture
async def setup(db_session: AsyncSession) -> Setup:
    s = await build_setup_world(db_session, "AMR")
    hook, _secret = await WebhookService().register(
        db_session, project_id=s.w.home.id, url="https://hooks.example.com/amr", events=["issue.created"]
    )
    await db_session.commit()
    _HOOK["id"] = hook.id
    return s


def _url(s: Setup, path: str) -> str:
    """*path* filled in; a path without a leading ``/projects/`` or ``/issues/`` is relative to ``home``."""
    if not path.startswith(("/projects/", "/issues/", "/admin/")):
        path = "/projects/{home}" + path
    return path.format(home=s.w.home.key, hook=_HOOK.get("id", 0), schema=s.schema_id, seed=s.w.seed_key)


async def _assert_refused_for(db: AsyncSession, s: Setup, who: str, permission: str) -> None:
    rows = await refusals(db, s.w.user(who))
    assert rows, "the refusal is audited"
    assert {(r.project_id, r.permission, r.details["reason"]) for r in rows} == {(s.w.home.id, permission, REFUSED)}
    assert {r.details["on_behalf_of"] for r in rows} == {s.w.user("dana").id}


@pytest.mark.parametrize("path", MANAGE_PROJECT_READS)
async def test_a_manage_project_read_is_refused_when_the_person_may_not_manage(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, path: str
) -> None:
    s = setup
    resp = await send(client, s.w, "for_dana", "GET", _url(s, path))
    refused(resp, "hooks.example.com")
    assert "may not see this" in resp.text
    await _assert_refused_for(db_session, s, "for_dana", "manage_project")
    # The person herself gets the plain 403 of a missing permission.
    own = await send(client, s.w, "dana", "GET", _url(s, path))
    assert own.status_code == 403, own.text
    assert own.json()["errors"][0]["code"] != REFUSED


@pytest.mark.parametrize("path", MANAGE_PROJECT_READS)
@pytest.mark.parametrize("who", ALLOWED)
async def test_a_manage_project_read_works_for_an_agent_of_a_manager_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup, path: str, who: str
) -> None:
    s = setup
    resp = await send(client, s.w, who, "GET", _url(s, path))
    if "999999" in path:
        assert resp.status_code == 404, resp.text
    else:
        assert resp.status_code == 200, resp.text
    assert await refusals(db_session, s.w.user(who)) == []


async def test_the_webhook_list_shows_the_hook_to_an_allowed_agent_only(client: AsyncClient, setup: Setup) -> None:
    s = setup
    resp = await send(client, s.w, "for_alex", "GET", _url(s, "/webhooks/"))
    assert resp.status_code == 200, resp.text
    [hook] = resp.json()
    assert urlsplit(hook["url"]).hostname == "hooks.example.com"
    hidden(await send(client, s.w, "for_priya", "GET", _url(s, "/webhooks/")), "hooks.example.com")


async def test_api_client_windows_are_empty_for_an_agent_whose_person_may_not_manage(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    """``for_alex`` writes in ``home`` from curl, which opens an API client window there."""
    s = setup
    curl = {**headers(s.w, "for_alex"), "User-Agent": "curl/8.5.0"}
    made = await client.post(f"/api/v1{_url(s, '/versions/')}", json={"name": "v2"}, headers=curl)
    assert made.status_code == 201, made.text
    url = _url(s, "/agent-sessions/?kind=api")
    for who in ALLOWED:
        resp = await send(client, s.w, who, "GET", url)
        assert resp.status_code == 200 and resp.json()["total_count"] >= 1, (who, resp.text)
    resp = await send(client, s.w, "for_dana", "GET", url)
    assert resp.status_code == 200, resp.text
    assert resp.json()["total_count"] == 0 and resp.json()["items"] == []
    assert await refusals(db_session, s.w.user("for_dana")) == []


async def test_the_wiki_trash_is_refused_when_the_person_may_not_delete_pages(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    """``dana`` reads the wiki but may not delete pages: her agent reads no trash, though it may delete."""
    s = setup
    url = _url(s, "/wiki/trash/")
    refused(await send(client, s.w, "for_dana", "GET", url))
    await _assert_refused_for(db_session, s, "for_dana", "delete_wiki_pages")
    for who in ALLOWED:
        resp = await send(client, s.w, who, "GET", url)
        assert resp.status_code == 200, resp.text


async def test_computed_metadata_is_withheld_from_an_agent_whose_person_may_not_manage(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    """A widening: the project itself stays open, without the manager-only field, and nothing is audited."""
    s = setup
    url = _url(s, "/")
    for who in ALLOWED:
        resp = await send(client, s.w, who, "GET", url)
        assert resp.status_code == 200 and resp.json()["computed_metadata"] is not None, (who, resp.text)
    resp = await send(client, s.w, "for_dana", "GET", url)
    assert resp.status_code == 200, resp.text
    assert resp.json()["computed_metadata"] is None
    assert await refusals(db_session, s.w.user("for_dana")) == []


async def test_a_restore_does_not_tell_a_trashed_slug_from_a_missing_one(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    """``dana`` may not delete pages: her agent is refused before the trash is looked at."""
    s = setup
    resp = await send(client, s.w, "for_dana", "POST", _url(s, "/wiki/amr-no-such-page/restore/"))
    refused(resp, "amr-no-such-page")
    rows = await refusals(db_session, s.w.user("for_dana"))
    assert rows and {r.permission for r in rows} == {"delete_wiki_pages"}
    resp = await send(client, s.w, "for_alex", "POST", _url(s, "/wiki/amr-no-such-page/restore/"))
    assert resp.status_code == 404, resp.text


async def test_a_glossary_match_count_is_refused_as_a_read(
    client: AsyncClient, db_session: AsyncSession, setup: Setup
) -> None:
    s = setup
    for who in ("alex", "for_alex", "for_dana", "loner"):
        await grant(db_session, s.w, who, "home", ["manage_glossary"])
    url = _url(s, "/glossary/match-count/?term=Seed")
    for who in ALLOWED:
        resp = await send(client, s.w, who, "GET", url)
        assert resp.status_code == 200, (who, resp.text)
    resp = await send(client, s.w, "for_dana", "GET", url)
    refused(resp)
    assert "may not see this" in resp.text
    rows = await refusals(db_session, s.w.user("for_dana"))
    assert rows and {r.permission for r in rows} == {"manage_glossary"}
