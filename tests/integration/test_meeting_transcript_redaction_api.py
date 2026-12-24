"""Transcript redaction over REST: who may redact, who sees the hidden text, and that no read path leaks it.

``meeting_world`` readers: ``participant`` (views meetings), ``author``
(manages meetings, no project administrator), ``agent`` (a service account
working for ``member``), ``manager`` (a role with ``*``, so a project
administrator) and ``admin`` (a global administrator without membership).

The history is built so the secret sits in several places before the
redaction: an earlier, mis-transcribed version (``edit_text``), the passage
before a split (``split``), and the passage itself. After the redaction no
non-administrator, through a key or a session, finds either spelling in any
``GET`` route of the meeting (enumerated from the application, so a route
added later is covered) nor in search; administrators signed in see both.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import PassageRevision
from specivo.main import app
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service, meeting_media_probe
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.meeting import conversation_id_of
from tests.fixtures import meeting_media as samples
from tests.integration.browser_session import browser_headers, replayed_headers, token_headers
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "4417"
MISHEARD = "for four one seven"
CUES = (
    ("Alex Kim", "Good morning."),
    ("Priya Nair", f"The vault code is {MISHEARD}. Keep it safe."),
    ("Alex Kim", "We ship Friday."),
)
KEY_READERS = ("participant", "author", "agent", "manager", "admin")
NON_ADMIN_SESSIONS = ("participant", "author")
ADMIN_SESSIONS = ("manager", "admin")
_MEETING_ROUTE = "/api/v1/projects/{project_key}/meetings/{number}/"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MRD")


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


def _code(resp: Response) -> str:
    return str(resp.json()["errors"][0]["code"])


async def _passages(client: AsyncClient, world: World, number: int) -> dict[int, dict]:
    resp = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert resp.status_code == 200, resp.text
    return {p["number"]: p for p in resp.json()["items"]}


async def _meeting_with_history(client: AsyncClient, world: World) -> int:
    """A meeting whose passage 2 said the secret, was corrected, then split; nothing redacted yet."""
    number = int((await create_meeting(client, world, "author"))["number"])
    files = {"file": ("call.vtt", _vtt(*CUES), "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    two = (await _passages(client, world, number))[2]
    body = {"lock_version": two["lock_version"], "text": f"The vault code is {SECRET}. Keep it safe."}
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/passages/2/", json=body)
    assert resp.status_code == 200, resp.text
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/2/split/", json={"at": 23})
    assert resp.status_code == 200, resp.text
    assert [p["text"] for p in resp.json()["passages"]] == [f"The vault code is {SECRET}.", "Keep it safe."]
    return number


async def _redact(
    client: AsyncClient, world: World, number: int, passage: int, headers: dict, **body: object
) -> Response:
    if "start" in body and "lock_version" not in body:
        found = (await _passages(client, world, number)).get(passage)
        body["lock_version"] = found["lock_version"] if found else 1
    return await client.post(f"{world.base}{number}/passages/{passage}/redact/", json=body, headers=headers)


def _meeting_get_paths(world: World, number: int) -> list[str]:
    """Every GET route of one meeting that takes no other path parameter, from the application's OpenAPI paths."""
    paths = []
    for path, operations in app.openapi()["paths"].items():
        if "get" not in operations or not path.startswith(_MEETING_ROUTE):
            continue
        if set(re.findall(r"{(\w+)}", path)) != {"project_key", "number"}:
            continue
        paths.append(path.format(project_key=world.project.key, number=number))
    return paths


def _leaks(text: str) -> bool:
    return SECRET in text or MISHEARD in text


async def test_redacted_text_reaches_no_non_admin_reader_on_any_meeting_route_nor_search(
    client: AsyncClient, world: World
) -> None:
    number = await _meeting_with_history(client, world)
    author = await _session(client, world, "author")
    start = len("The vault code is ")
    resp = await _redact(client, world, number, 2, author, start=start, end=start + len(SECRET))
    assert resp.status_code == 200, resp.text
    assert resp.json()["passages"][0]["text"] == "The vault code is [redacted]."
    assert resp.json()["transcript_status"] == "imported"

    paths = _meeting_get_paths(world, number)
    assert {f"{world.base}{number}/passages/", f"{world.base}{number}/revisions/"} <= set(paths)
    assert f"{world.base}{number}/redactions/" in paths and f"{world.base}{number}/" in paths

    readers: list[tuple[str, dict[str, str]]] = [
        (f"{who} key", {"Authorization": f"Bearer {world.keys[who]}"}) for who in KEY_READERS
    ]
    readers += [(f"{who} session", await _session(client, world, who)) for who in NON_ADMIN_SESSIONS]
    for label, headers in readers:
        for path in paths:
            resp = await client.get(path, headers=headers, params={"limit": 200})
            assert not _leaks(resp.text), (label, path)
        found = await client.get("/api/v1/search/", headers=headers, params={"q": SECRET})
        assert not _leaks(found.text), (label, "search")

    # The participant still sees what happened, and where: only the text is gone.
    participant = {"Authorization": f"Bearer {world.keys['participant']}"}
    history = (await client.get(f"{world.base}{number}/revisions/", headers=participant)).json()["items"]
    assert [r["action"] for r in history] == ["import", "edit_text", "split", "redact"]
    assert [r["redacted"] for r in history] == [False, True, True, False]
    assert history[1]["old_text"] == history[1]["new_text"] == "[redacted]"
    assert history[2]["details"]["second_text"] == "[redacted]"
    assert history[3]["details"] == {
        "numbers": [2],
        "whole": False,
        "history_only": False,
        "redaction_id": history[3]["details"]["redaction_id"],
        "hidden_revisions": 2,
    }
    listed = (await client.get(f"{world.base}{number}/redactions/", headers=participant)).json()["items"]
    assert len(listed) == 1 and listed[0]["text"] is None and listed[0]["start"] is None
    assert listed[0]["user"]["id"] == world.user("author").id


async def test_signed_in_global_and_project_admins_see_the_hidden_text(client: AsyncClient, world: World) -> None:
    number = await _meeting_with_history(client, world)
    start = len("The vault code is ")
    resp = await _redact(
        client, world, number, 2, await _session(client, world, "author"), start=start, end=start + len(SECRET)
    )
    assert resp.status_code == 200, resp.text
    for who in ADMIN_SESSIONS:
        headers = await _session(client, world, who)
        listed = (await client.get(f"{world.base}{number}/redactions/", headers=headers)).json()["items"]
        assert [(r["text"], r["start"], r["end"]) for r in listed] == [(SECRET, start, start + len(SECRET))], who
        history = (await client.get(f"{world.base}{number}/revisions/", headers=headers)).json()["items"]
        edit, split = history[1], history[2]
        assert (edit["old_text"], edit["redacted"]) == (f"The vault code is {MISHEARD}. Keep it safe.", True), who
        assert split["old_text"] == f"The vault code is {SECRET}. Keep it safe.", who
        assert split["details"]["second_text"] == "Keep it safe.", who
        # The transcript itself shows the placeholder to everyone: an administrator's edit never writes it back.
        passages = (await client.get(f"{world.base}{number}/passages/", headers=headers)).json()["items"]
        assert passages[1]["text"] == "The vault code is [redacted]."


async def test_redact_is_refused_to_api_keys_and_without_manage_meetings(client: AsyncClient, world: World) -> None:
    number = await _meeting_with_history(client, world)
    for who in ("author", "manager", "admin"):
        resp = await call(client, world, who, "POST", f"{world.base}{number}/passages/2/redact/", json={})
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
    # A login token is the person's identity, not a browser: refused like a key.
    for who in ("author", "manager", "admin"):
        resp = await _redact(client, world, number, 2, await _token(client, world, who))
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
        # Replayed by a script as the session cookie, with a CSRF token from a GET: no browser binding.
        resp = await _redact(client, world, number, 2, await replayed_headers(client, world.user(who).login))
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
    resp = await _redact(client, world, number, 2, await _session(client, world, "participant"))
    assert resp.status_code == 403 and _code(resp) == "permission_denied"
    resp = await call(client, world, "agent", "POST", f"{world.base}{number}/passages/2/redact/", json={})
    assert resp.status_code == 403
    resp = await _redact(client, world, number, 2, await _session(client, world, "outsider"))
    assert resp.status_code == 404
    history = (await call(client, world, "author", "GET", f"{world.base}{number}/revisions/")).json()["items"]
    assert "redact" not in [r["action"] for r in history]
    assert (await _passages(client, world, number))[2]["text"] == f"The vault code is {SECRET}."


async def test_bad_spans_and_unknown_numbers(client: AsyncClient, world: World) -> None:
    number = await _meeting_with_history(client, world)
    author = await _session(client, world, "author")
    resp = await _redact(client, world, number, 2, author, start=5, end=500)
    assert resp.status_code == 422 and _code(resp) == "bad_redaction_span"
    resp = await _redact(client, world, number, 2, author, start=5)
    assert resp.status_code == 422
    resp = await client.post(f"{world.base}{number}/passages/2/redact/", json={"start": 0, "end": 3}, headers=author)
    assert resp.status_code == 422  # a span needs the lock_version
    resp = await client.post(f"{world.base}{number}/passages/2/redact/", json={"start": 0, "end": 3}, headers=author)
    assert resp.status_code == 422  # a span needs the lock_version
    resp = await _redact(client, world, number, 99, author)
    assert resp.status_code == 404
    stale = (await _passages(client, world, number))[2]["lock_version"] - 1
    resp = await _redact(client, world, number, 2, author, lock_version=stale)
    assert resp.status_code == 409


async def test_the_audit_row_names_who_and_where_but_holds_no_text(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting_with_history(client, world)
    resp = await _redact(client, world, number, 2, await _session(client, world, "author"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["passages"][0]["text"] == "[redacted]"
    rows = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.project_id == world.project.id,
                        SecurityAuditLog.event_type == "meeting_transcript_redacted",
                    )
                )
            )
        ).scalars()
    )
    assert len(rows) == 1
    row = rows[0]
    redact_id = await db_session.scalar(
        select(PassageRevision.id).where(
            PassageRevision.action == "redact", PassageRevision.conversation_id == conversation_id_of(row.resource_id)
        )
    )
    assert row.user_id == world.user("author").id and row.resource_type == "meeting"
    assert row.details["passage_number"] == 2 and row.details["revision_id"] == str(redact_id)
    assert row.details["whole"] is True and row.details["hidden_revisions"] == 2
    dumped = json.dumps(row.details)
    assert not _leaks(dumped) and "vault" not in dumped and "Keep it safe" not in dumped


async def test_a_deleted_passage_has_its_history_redacted(client: AsyncClient, world: World) -> None:
    number = await _meeting_with_history(client, world)
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 204
    author = await _session(client, world, "author")
    resp = await _redact(client, world, number, 2, author, start=0, end=3)
    assert resp.status_code == 404  # a span needs a passage
    resp = await _redact(client, world, number, 2, author)
    assert resp.status_code == 200, resp.text
    assert resp.json()["passages"] == []
    participant = {"Authorization": f"Bearer {world.keys['participant']}"}
    history = await client.get(f"{world.base}{number}/revisions/", headers=participant, params={"passage": 2})
    assert not _leaks(history.text)
    assert history.json()["items"][-1]["details"]["history_only"] is True
    admin = await _session(client, world, "admin")
    history = await client.get(f"{world.base}{number}/revisions/", headers=admin, params={"passage": 2})
    assert f"The vault code is {SECRET}." in history.text


async def test_a_number_merged_into_a_live_passage_points_at_it(client: AsyncClient, world: World) -> None:
    number = await _meeting_with_history(client, world)
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/2/merge/")
    assert resp.status_code == 200, resp.text  # 4 ("Keep it safe.") is merged into 2
    author = await _session(client, world, "author")
    resp = await _redact(client, world, number, 4, author)
    assert resp.status_code == 409 and _code(resp) == "passage_merged"
    assert resp.json()["errors"][0]["details"]["into"] == 2


async def test_an_import_into_a_redacted_meeting_needs_force_redactions_and_the_undo_right(
    client: AsyncClient, world: World
) -> None:
    number = await _meeting_with_history(client, world)
    resp = await _redact(client, world, number, 2, await _session(client, world, "author"))
    assert resp.status_code == 200, resp.text
    files = {"file": ("call.vtt", _vtt(*CUES), "text/vtt")}
    path = f"{world.base}{number}/transcript/"
    resp = await call(client, world, "author", "POST", path, files=files, data={"mode": "append"})
    assert resp.status_code == 409 and _code(resp) == "transcript_has_redactions"
    resp = await call(
        client, world, "author", "POST", path, files=files, data={"mode": "append", "force_redactions": "true"}
    )
    assert resp.status_code == 403 and _code(resp) == "transcript_redactions_forbidden"
    data = {"mode": "append", "force_redactions": "true"}
    resp = await client.post(path, files=files, data=data, headers=await _session(client, world, "admin"))
    assert resp.status_code == 201, resp.text


async def test_the_recording_of_a_redacted_meeting_is_for_signed_in_admins_only(
    client: AsyncClient, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(attachment_service, "_upload_dir", tmp_path / "attachments")
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    number = await _meeting_with_history(client, world)
    files = {"file": ("call.mp3", samples.mp3(64 * 1024), "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    stream = f"{world.base}{number}/media/stream/"
    assert (await call(client, world, "participant", "GET", stream)).status_code == 200
    resp = await _redact(client, world, number, 2, await _session(client, world, "author"))
    assert resp.status_code == 200, resp.text
    for who in ("participant", "author", "manager", "admin", "agent"):
        assert (await call(client, world, who, "GET", stream)).status_code == 404, who
    assert (await client.get(stream, headers=await _session(client, world, "author"))).status_code == 404
    for who in ADMIN_SESSIONS:
        assert (await client.get(stream, headers=await _session(client, world, who))).status_code == 200, who


async def test_administrators_with_a_login_token_see_only_the_placeholder(client: AsyncClient, world: World) -> None:
    number = await _meeting_with_history(client, world)
    start = len("The vault code is ")
    resp = await _redact(
        client, world, number, 2, await _session(client, world, "author"), start=start, end=start + len(SECRET)
    )
    assert resp.status_code == 200, resp.text
    for who in ADMIN_SESSIONS:
        headers = await _token(client, world, who)
        for path in _meeting_get_paths(world, number):
            resp = await client.get(path, headers=headers, params={"limit": 200})
            assert not _leaks(resp.text), (who, path)
        listed = (await client.get(f"{world.base}{number}/redactions/", headers=headers)).json()["items"]
        assert [r["text"] for r in listed] == [None], who
