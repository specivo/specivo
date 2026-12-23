"""Purging a redaction over REST and on the History tab: who may, and that nobody gets the words afterwards.

``meeting_world`` readers as in ``test_meeting_transcript_redaction_api``:
``participant`` (views meetings), ``author`` (manages meetings, no
administrator), ``agent`` (a service account working for ``member``),
``manager`` (a role with ``*``, a project administrator) and ``admin`` (a
global administrator without membership). After the purge no ``GET`` route
of the meeting (enumerated from the application), the search, the context
pack of a linked issue, or the meeting page answers any of them with the
words, signed in or through a key.
"""

from __future__ import annotations

import json
import re

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.main import app
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.testing.browser_client import browser_cookies
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.browser_session import browser_headers, replayed_headers, token_headers
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import link

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "Marigold 6620"
MISHEARD = "marry gold sixty six twenty"
CUES = (
    ("Alex Kim", "Good morning."),
    ("Priya Nair", f"The vault code is {MISHEARD}. Keep it safe."),
    ("Alex Kim", "We ship Friday."),
)
KEY_READERS = ("participant", "author", "agent", "manager", "admin")
SESSIONS = ("participant", "author", "manager", "admin")
_MEETING_ROUTE = "/api/v1/projects/{project_key}/meetings/{number}/"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MPG")


def _vtt(*cues: tuple[str, str]) -> bytes:
    body = "WEBVTT\n\n" + "".join(
        f"00:00:{i * 4:02d}.000 --> 00:00:{i * 4 + 4:02d}.000\n<v {speaker}>{text}</v>\n\n"
        for i, (speaker, text) in enumerate(cues)
    )
    return body.encode()


async def _session(client: AsyncClient, world: World, who: str) -> dict[str, str]:
    """*who* signed in in a browser (session cookie and CSRF token)."""
    return await browser_headers(client, world.user(who).login)


async def _token(client: AsyncClient, world: World, who: str) -> dict[str, str]:
    """*who* with a login token sent as ``Authorization: Bearer``: the person, but not a browser."""
    return await token_headers(client, world.user(who).login)


async def _replayed(client: AsyncClient, world: World, who: str) -> dict[str, str]:
    """*who*'s login token replayed by a script as the session cookie, with a CSRF token from a GET."""
    return await replayed_headers(client, world.user(who).login)


def _cookies(user: User) -> dict[str, str]:
    """*user*'s browser session cookies: the purge and undo are offered only in a browser session."""
    return browser_cookies(user)


def _code(resp: Response) -> str:
    return str(resp.json()["errors"][0]["code"])


def _leaks(text: str) -> bool:
    return SECRET in text or MISHEARD in text


async def _redacted_meeting(client: AsyncClient, world: World) -> tuple[int, str]:
    """A meeting whose passage 2 said the secret (misheard, then corrected), linked to an issue, then redacted."""
    number = int((await create_meeting(client, world, "author"))["number"])
    files = {"file": ("call.vtt", _vtt(*CUES), "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    passages = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    two = {p["number"]: p for p in passages.json()["items"]}[2]
    body = {"lock_version": two["lock_version"], "text": f"The vault code is {SECRET}. Keep it safe."}
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/passages/2/", json=body)
    assert resp.status_code == 200, resp.text
    linked = await link(client, world, "author", number, 2, _issue_key(world))
    assert linked.status_code == 201, linked.text
    start = len("The vault code is ")
    resp = await client.post(
        f"{world.base}{number}/passages/2/redact/",
        json={"start": start, "end": start + len(SECRET), "lock_version": two["lock_version"] + 1},
        headers=await _session(client, world, "author"),
    )
    assert resp.status_code == 200, resp.text
    listed = await call(client, world, "author", "GET", f"{world.base}{number}/redactions/")
    return number, listed.json()["items"][0]["id"]


def _issue_key(world: World) -> str:
    return f"{world.project.key}-{world.issues['linked'].sequence_number}"


def _purge_path(world: World, number: int, redaction_id: str) -> str:
    return f"{world.base}{number}/redactions/{redaction_id}/purge/"


def _meeting_get_paths(world: World, number: int) -> list[str]:
    paths = []
    for path, operations in app.openapi()["paths"].items():
        if "get" not in operations or not path.startswith(_MEETING_ROUTE):
            continue
        if set(re.findall(r"{(\w+)}", path)) != {"project_key", "number"}:
            continue
        paths.append(path.format(project_key=world.project.key, number=number))
    return paths


@pytest.fixture
async def linked(db_session: AsyncSession, world: World) -> None:
    await add_issue(db_session, world, "linked")
    await db_session.commit()


@pytest.mark.usefixtures("linked")
async def test_after_a_purge_no_reader_gets_the_words_anywhere(client: AsyncClient, world: World) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    admin = await _session(client, world, "admin")
    # Before: administrators signed in still read the words.
    before = await client.get(f"{world.base}{number}/revisions/", headers=admin)
    assert SECRET in before.text and MISHEARD in before.text

    resp = await client.post(_purge_path(world, number, redaction_id), json={"confirm": True}, headers=admin)
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["purged_at"] and out["purged_by"]["id"] == world.user("admin").id
    assert (out["text"], out["start"], out["end"]) == (None, None, None)

    paths = _meeting_get_paths(world, number)
    assert f"{world.base}{number}/revisions/" in paths and f"{world.base}{number}/redactions/" in paths
    readers = [(f"{who} key", {"Authorization": f"Bearer {world.keys[who]}"}) for who in KEY_READERS]
    readers += [(f"{who} session", await _session(client, world, who)) for who in SESSIONS]
    issue_ref = _issue_key(world)
    for label, headers in readers:
        for path in paths:
            got = await client.get(path, headers=headers, params={"limit": 200})
            assert not _leaks(got.text), (label, path)
        found = await client.get("/api/v1/search/", headers=headers, params={"q": SECRET})
        assert not _leaks(found.text), (label, "search")
        pack = await client.get("/api/v1/context-pack/", headers=headers, params={"ref": issue_ref})
        assert not _leaks(pack.text), (label, "context pack")
        quotes = await client.get(f"/api/v1/issues/{issue_ref}/meeting-quotes/", headers=headers)
        assert not _leaks(quotes.text), (label, "quotes")
    for who in SESSIONS:
        for tab in ("transcript", "history", "summary"):
            html = await client.get(
                f"/projects/{world.project.key}/meetings/{number}/",
                params={"tab": tab},
                cookies=_cookies(world.user(who)),
            )
            assert html.status_code == 200 and not _leaks(html.text), (who, tab)

    # The history keeps the redaction, marked purged; the hidden rows stay marked hidden.
    history = (await client.get(f"{world.base}{number}/revisions/", headers=admin)).json()["items"]
    assert [r["action"] for r in history] == ["import", "edit_text", "redact"]
    assert history[1]["redacted"] is True and history[1]["old_text"] == "[redacted]"
    assert history[2]["details"]["purged"] is True


async def test_a_second_purge_changes_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, linked: None
) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    manager = await _session(client, world, "manager")
    first = await client.post(_purge_path(world, number, redaction_id), json={"confirm": True}, headers=manager)
    second = await client.post(_purge_path(world, number, redaction_id), json={"confirm": True}, headers=manager)
    assert first.status_code == second.status_code == 200
    assert first.json()["purged_at"] == second.json()["purged_at"]
    rows = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.project_id == world.project.id,
                        SecurityAuditLog.event_type == "meeting_transcript_redaction_purged",
                    )
                )
            )
        ).scalars()
    )
    assert len(rows) == 1
    assert rows[0].user_id == world.user("manager").id and rows[0].resource_type == "meeting"
    assert rows[0].details["redaction_id"] == redaction_id and rows[0].details["passage_number"] == 2
    assert not _leaks(json.dumps(rows[0].details)) and "vault" not in json.dumps(rows[0].details)


async def test_purge_is_refused_to_keys_agents_non_admins_and_without_confirm(
    client: AsyncClient, world: World, linked: None
) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    path = _purge_path(world, number, redaction_id)
    for who in ("author", "manager", "admin"):
        resp = await call(client, world, who, "POST", path, json={"confirm": True})
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
    resp = await call(client, world, "agent", "POST", path, json={"confirm": True})
    assert resp.status_code == 403
    # A login token is the administrator's identity, not a browser: refused like a key.
    for who in ("manager", "admin"):
        resp = await client.post(path, json={"confirm": True}, headers=await _token(client, world, who))
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
    # So is the token replayed as the session cookie: it carries no browser binding.
    for who in ("manager", "admin"):
        resp = await client.post(path, json={"confirm": True}, headers=await _replayed(client, world, who))
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
    resp = await client.post(path, json={"confirm": True}, headers=await _session(client, world, "author"))
    assert resp.status_code == 403 and _code(resp) == "permission_denied"
    resp = await client.post(path, json={"confirm": True}, headers=await _session(client, world, "participant"))
    assert resp.status_code == 403
    resp = await client.post(path, json={"confirm": True}, headers=await _session(client, world, "outsider"))
    assert resp.status_code == 404
    admin = await _session(client, world, "admin")
    resp = await client.post(path, json={}, headers=admin)
    assert resp.status_code == 422 and _code(resp) == "confirmation_required"
    resp = await client.post(path, headers=admin)
    assert resp.status_code == 422 and _code(resp) == "confirmation_required"
    # The confirmation must be meant: a string or a number is no confirmation.
    for loose in ("true", 1):
        assert (await client.post(path, json={"confirm": loose}, headers=admin)).status_code == 422
    unknown = _purge_path(world, number, "0190b7c4-0000-7000-8000-000000000000")
    assert (await client.post(unknown, json={"confirm": True}, headers=admin)).status_code == 404
    # Nothing was purged: the administrator still reads the words, in answers no cache keeps.
    resp = await client.get(f"{world.base}{number}/redactions/", headers=admin)
    assert resp.headers["cache-control"] == "private, no-store"
    revisions = await client.get(f"{world.base}{number}/revisions/", headers=admin)
    assert revisions.headers["cache-control"] == "private, no-store"
    listed = resp.json()["items"]
    assert listed[0]["text"] == SECRET and listed[0]["purged_at"] is None


async def test_the_history_tab_offers_the_purge_to_administrators_only(
    client: AsyncClient, world: World, linked: None
) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    url = f"/projects/{world.project.key}/meetings/{number}/"
    for who in ("participant", "author"):
        html = (await client.get(url, params={"tab": "history"}, cookies=_cookies(world.user(who)))).text
        assert 'data-testid="history-purge"' not in html and 'data-testid="purge-dialog"' not in html, who
    for who in ("manager", "admin"):
        html = (await client.get(url, params={"tab": "history"}, cookies=_cookies(world.user(who)))).text
        assert f'data-sp-redaction="{redaction_id}"' in html, who
        assert 'role="alertdialog"' in html and "This cannot be undone." in html, who
    resp = await client.post(
        _purge_path(world, number, redaction_id), json={"confirm": True}, headers=await _session(client, world, "admin")
    )
    assert resp.status_code == 200, resp.text
    html = (await client.get(url, params={"tab": "history"}, cookies=_cookies(world.user("admin")))).text
    assert 'data-testid="history-purged"' in html
    assert 'data-testid="history-purge"' not in html and 'data-testid="purge-dialog"' not in html
