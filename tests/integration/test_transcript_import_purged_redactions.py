"""After a purge of a redaction no transcript import is taken, from anyone (REST and the import dialog).

Purging makes the hidden words unrecoverable, and undoing a purged
redaction is refused; importing the original file again would bring them
back by another route. So once a redaction of a meeting was purged, every
import is refused with 403 ``transcript_purged_redactions``: the instance
administrator in a browser too, replace and append alike, with or without
the confirmation flags (the 409 that asks for them does not come first: no
flag can help). Nothing is stored and each refused attempt leaves one
``meeting_transcript_import_refused`` row with codes only. A meeting whose
redactions were not purged keeps the earlier rule: the administrator in a
browser may import over them.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, build_world, forget_audit_throttle
from tests.integration.test_meeting_import_pages import admin_post, import_file, page_url, preview_file, stored
from tests.integration.test_transcript_import_redaction_right import (
    BOTH,
    REFUSED,
    Headers,
    _person,
    _post,
    _redacted_meeting,
    _refusals,
    _texts,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PURGED = "transcript_purged_redactions"
#: Every principal that may manage the meeting, the administrator in a browser first: none may import after a purge.
PRINCIPALS: dict[str, tuple[Headers, str]] = {
    "admin-browser": (_person(browser_headers, "admin"), "admin"),
    **{name: REFUSED[name] for name in ("admin-key", "manager-browser", "agent-key")},
}
VTT = (
    b"WEBVTT\n\n"
    b"00:00:01.000 --> 00:00:04.000\n<v Alex Kim>Shall we start with the delivery dates?</v>\n\n"
    b"00:00:05.000 --> 00:00:08.000\n<v Priya Nair>The vault code is 4417, keep it safe.</v>\n"
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "TIP")


async def _purge_all(client: AsyncClient, world: World, number: int) -> None:
    """Purge every redaction of meeting *number* as the administrator in a browser."""
    admin = await browser_headers(client, world.user("admin").login)
    listed = await client.get(f"{world.base}{number}/redactions/", headers=admin)
    assert listed.status_code == 200, listed.text
    for item in listed.json()["items"]:
        path = f"{world.base}{number}/redactions/{item['id']}/purge/"
        resp = await client.post(path, json={"confirm": True}, headers=admin)
        assert resp.status_code == 200, resp.text


async def _purged_meeting(client: AsyncClient, world: World) -> int:
    number = await _redacted_meeting(client, world)
    await _purge_all(client, world, number)
    return number


@pytest.mark.parametrize("flags", [BOTH, {}], ids=["confirmed", "unconfirmed"])
@pytest.mark.parametrize("mode", ["replace", "append"])
@pytest.mark.parametrize("principal", list(PRINCIPALS), ids=list(PRINCIPALS))
async def test_nobody_imports_over_a_purged_redaction(
    client: AsyncClient, world: World, db_session: AsyncSession, principal: str, mode: str, flags: dict[str, str]
) -> None:
    make, who = PRINCIPALS[principal]
    number = await _purged_meeting(client, world)
    before = await _texts(client, world, number)
    assert "4417" not in " ".join(before)
    await forget_audit_throttle()

    resp = await _post(client, world, number, await make(client, world), mode=mode, **flags)

    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == PURGED
    assert "purged" in resp.json()["errors"][0]["message"]
    assert await _texts(client, world, number) == before
    rows = await _refusals(db_session, world.user(who).id)
    assert len(rows) == 1
    row = rows[0]
    assert (row.resource_type, row.project_id) == ("meeting", world.project.id)
    assert {k: row.details[k] for k in ("number", "code", "mode", "force_links", "force_redactions")} == {
        "number": number,
        "code": PURGED,
        "mode": mode,
        "force_links": bool(flags),
        "force_redactions": bool(flags),
    }
    assert "4417" not in str(row.details) and "call.vtt" not in str(row.details)


async def test_the_rest_preview_reports_the_purge(client: AsyncClient, world: World) -> None:
    number = await _purged_meeting(client, world)
    files = {"file": ("call.vtt", VTT, "text/vtt")}
    headers = await browser_headers(client, world.user("admin").login)

    resp = await client.post(f"{world.base}{number}/transcript/preview/", files=files, headers=headers)

    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == PURGED


async def test_unpurged_redactions_keep_the_administrator_import(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Purging one meeting's redaction leaves another meeting's unpurged redaction under the earlier rule."""
    purged = await _purged_meeting(client, world)
    number = await _redacted_meeting(client, world)
    headers = await browser_headers(client, world.user("admin").login)

    unconfirmed = await _post(client, world, number, headers, mode="append")
    assert unconfirmed.status_code == 409, unconfirmed.text
    resp = await _post(client, world, number, headers, mode="append", **BOTH)

    assert resp.status_code == 201, resp.text
    assert (await _texts(client, world, number))[-1] == "The vault code is 4417, keep it safe."
    assert await _refusals(db_session, world.user("admin").id) == []
    refused = await _post(client, world, purged, headers, mode="append", **BOTH)
    assert refused.status_code == 403 and refused.json()["errors"][0]["code"] == PURGED


async def test_the_dialog_names_the_purge_and_offers_no_import(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _purged_meeting(client, world)
    before = await stored(db_session, number, world)
    url = page_url(world, number)
    await forget_audit_throttle()

    for mode in ("replace", "append"):
        # The administrator in a browser, who may import over unpurged redactions, is told up front.
        preview = await admin_post(client, world, url + "import/preview/", VTT, mode=mode)
        assert preview.status_code == 200, preview.text
        assert 'data-testid="import-redactions-purged"' in preview.text
        assert "purged" in preview.text
        assert 'data-testid="import-confirm-redactions"' not in preview.text
        assert 'data-testid="import-submit"' not in preview.text

        # A hand-made form with every flag is refused, said in the dialog, and nothing is stored.
        refused = await admin_post(
            client, world, url + "import/", VTT, mode=mode, force_links="1", force_redactions="1"
        )
        assert refused.status_code == 200, refused.text
        assert 'data-testid="import-redactions-purged"' in refused.text
        assert 'data-testid="import-submit"' not in refused.text
        assert await stored(db_session, number, world) == before

    # The meeting's manager sees the purge too, not the "administrators only" sentence.
    preview = await preview_file(client, world, number, "call.vtt", VTT)
    assert 'data-testid="import-redactions-purged"' in preview.text
    assert 'data-testid="import-redactions-forbidden"' not in preview.text
    refused = await import_file(client, world, number, "call.vtt", VTT, force_redactions="1")
    assert 'data-testid="import-redactions-purged"' in refused.text
    assert await stored(db_session, number, world) == before
    rows = await _refusals(db_session, world.user("admin").id)
    assert [r.details["code"] for r in rows] == [PURGED]  # one a minute per actor and meeting
