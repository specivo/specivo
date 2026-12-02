"""Transcript preview, import and the passage list over REST.

Bodies (multipart and JSON), the size limit, the 422 shape, plain-text
passages, "on behalf of" on import, the parse running off the event loop for
a 5 MiB upload, and the visibility matrix as non-admin users: for every
refusal the passage text and the speaker label of the restricted meeting are
absent from the response body.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.passage import Passage, PassageRevision
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import transcripts
from specivo.services.permission_service import clear_role_cache
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET_TEXT = "The acquisition closes in March"
SECRET_SPEAKER = "Chanida Boonmee"
VTT = (
    b"WEBVTT\n\n"
    b"00:00:01.000 --> 00:00:04.000\n<v Alex Kim>We ship on Friday.</v>\n\n"
    b"00:00:04.500 --> 00:00:06.000\n<v Priya Nair>Agreed.</v>\n"
)
SECRET_VTT = (f"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n<v {SECRET_SPEAKER}>{SECRET_TEXT}.</v>\n").encode()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MTR")


def _url(world: World, number: int, tail: str) -> str:
    return f"{world.base}{number}/{tail}"


async def _upload(
    client: AsyncClient,
    world: World,
    who: str | None,
    number: int,
    content: bytes,
    *,
    preview: bool = False,
    **fields: str,
) -> Response:
    tail = "transcript/preview/" if preview else "transcript/"
    files = {"file": ("call.vtt", content, "text/vtt")}
    return await call(client, world, who, "POST", _url(world, number, tail), files=files, data=fields)


def _hidden(resp: Response) -> None:
    assert SECRET_TEXT not in resp.text
    assert SECRET_SPEAKER not in resp.text


async def _restricted(client: AsyncClient, world: World, *extra: str) -> int:
    """A participants-only meeting of the author and the participant (and *extra*), with the secret transcript."""
    people = [{"user_id": world.user(name).id} for name in ("participant", *extra)]
    meeting = await create_meeting(client, world, title="Board call", visibility="participants", participants=people)
    resp = await _upload(client, world, "author", meeting["number"], SECRET_VTT)
    assert resp.status_code == 201, resp.text
    return int(meeting["number"])


# ---------------------------------------------------------------------------
# Bodies, responses, limits
# ---------------------------------------------------------------------------


async def test_multipart_preview_import_and_list(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = (await create_meeting(client, world))["number"]

    preview = await _upload(client, world, "author", number, VTT, preview=True)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["format"] == "vtt" and body["passage_count"] == 2
    assert [(p["speaker"], p["text"], p["line"]) for p in body["passages"]] == [
        ("Alex Kim", "We ship on Friday.", 4),
        ("Priya Nair", "Agreed.", 7),
    ]
    assert await db_session.scalar(select(Passage.id).where(Passage.project_id == world.project.id)) is None

    imported = await _upload(client, world, "author", number, VTT, mode="replace")
    assert imported.status_code == 201, imported.text
    out = imported.json()
    assert (out["imported"], out["first_number"], out["last_number"], out["transcript_status"]) == (2, 1, 2, "imported")
    assert out["speakers"] == [{"label": "Alex Kim", "count": 1}, {"label": "Priya Nair", "count": 1}]

    listed = await call(client, world, "member", "GET", _url(world, number, "passages/"))
    assert listed.status_code == 200
    assert listed.json()["total_count"] == 2
    assert [(p["number"], p["speaker"], p["start_ms"], p["end_ms"], p["text"]) for p in listed.json()["items"]] == [
        (1, "Alex Kim", 1000, 4000, "We ship on Friday."),
        (2, "Priya Nair", 4500, 6000, "Agreed."),
    ]
    meeting = await call(client, world, "member", "GET", _url(world, number, ""))
    assert meeting.json()["status"] == "held" and meeting.json()["transcript_status"] == "imported"


async def test_json_body_with_append_and_offset(client: AsyncClient, world: World) -> None:
    number = (await create_meeting(client, world))["number"]
    first = await call(
        client, world, "author", "POST", _url(world, number, "transcript/"), json={"content": VTT.decode()}
    )
    assert first.status_code == 201, first.text

    second = await call(
        client,
        world,
        "author",
        "POST",
        _url(world, number, "transcript/"),
        json={"content": VTT.decode(), "mode": "append", "offset_ms": 3_600_000, "format": "vtt"},
    )
    assert second.status_code == 201, second.text
    assert (second.json()["first_number"], second.json()["passage_count"]) == (3, 4)
    listed = await call(client, world, "author", "GET", _url(world, number, "passages/"), params={"from_number": 3})
    assert [(p["number"], p["position"], p["start_ms"]) for p in listed.json()["items"]] == [
        (3, 3, 3_601_000),
        (4, 4, 3_604_500),
    ]


async def test_passage_text_is_plain_text_in_json(client: AsyncClient, world: World) -> None:
    number = (await create_meeting(client, world))["number"]
    script = "<script>alert(1)</script> & <img src=x onerror=alert(2)>"
    content = json.dumps({"passages": [{"speaker": "Alex <b>Kim</b>", "start_ms": 0, "end_ms": 1, "text": script}]})
    preview = await call(
        client, world, "author", "POST", _url(world, number, "transcript/preview/"), json={"content": content}
    )
    assert preview.json()["passages"][0]["text"] == script
    assert (
        await call(client, world, "author", "POST", _url(world, number, "transcript/"), json={"content": content})
    ).status_code == 201

    listed = await call(client, world, "author", "GET", _url(world, number, "passages/"))
    assert listed.headers["content-type"].startswith("application/json")
    item = listed.json()["items"][0]
    assert (item["text"], item["speaker"]) == (script, "Alex <b>Kim</b>")


async def test_size_limit_and_body_shapes(client: AsyncClient, world: World) -> None:
    number = (await create_meeting(client, world))["number"]
    url = _url(world, number, "transcript/")
    over = b"WEBVTT\n\n" + b"x" * (5 * 1024 * 1024)

    resp = await _upload(client, world, "author", number, over)
    assert resp.status_code == 413 and resp.json()["errors"][0]["code"] == "transcript_too_large"
    resp = await call(client, world, "author", "POST", url, json={"content": over.decode()})
    assert resp.status_code == 413
    resp = await client.post(
        url, content=b"WEBVTT", headers={"Authorization": f"Bearer {world.keys['author']}", "Content-Type": "text/vtt"}
    )
    assert resp.status_code == 415
    resp = await call(client, world, "author", "POST", url, data={"mode": "append"}, files={"other": ("a", b"b")})
    assert resp.status_code == 422
    resp = await call(client, world, "author", "POST", url, json={"content": "WEBVTT", "mode": "merge"})
    assert resp.status_code == 422 and resp.json()["errors"][0]["field"] == "mode"
    resp = await call(client, world, "author", "POST", url, json={"content": "WEBVTT", "offset_ms": -1})
    assert resp.status_code == 422
    assert (await call(client, world, "author", "GET", _url(world, number, "passages/"))).json()["total_count"] == 0


async def test_a_fatal_parse_error_is_422_with_lines_and_codes(client: AsyncClient, world: World) -> None:
    number = (await create_meeting(client, world))["number"]
    segments = [{"start": "1.5", "end": 2, "text": f"Segment {i}"} for i in range(30)]
    broken = json.dumps({"segments": segments})
    expected = transcripts.parse(broken.encode(), "call.json")

    for tail in ("transcript/preview/", "transcript/"):
        resp = await call(
            client,
            world,
            "author",
            "POST",
            _url(world, number, tail),
            json={"content": broken, "filename": "call.json"},
        )
        assert resp.status_code == 422, resp.text
        error = resp.json()["errors"][0]
        assert error["code"] == "transcript_invalid"
        assert error["details"]["error_count"] == 30
        assert error["details"]["errors"] == [e.to_dict() for e in expected.errors[:20]]
        assert {e["code"] for e in error["details"]["errors"]} == {"invalid_structure"}

    resp = await call(
        client,
        world,
        "author",
        "POST",
        _url(world, number, "transcript/"),
        files={"file": ("call.json", b'{"segments": [\n{"start": 1,,}\n')},
    )
    assert resp.status_code == 422
    assert [(e["line"], e["code"]) for e in resp.json()["errors"][0]["details"]["errors"]] == [(2, "invalid_json")]
    assert (await call(client, world, "author", "GET", _url(world, number, "passages/"))).json()["total_count"] == 0


async def test_a_five_mebibyte_upload_imports_without_blocking_other_requests(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = (await create_meeting(client, world))["number"]
    other = (await create_meeting(client, world, title="Other"))["number"]
    padding = "word " * 52
    segments = [
        {"start": i, "end": i + 0.5, "text": f"Segment {i} {padding}", "speaker": f"SPEAKER_0{i % 3}"}
        for i in range(15_000)
    ]
    content = json.dumps({"segments": segments}).encode()
    assert 4.9 * 1024 * 1024 < len(content) <= 5 * 1024 * 1024

    # Hold the parse until another request has been answered: if the parse ran on the
    # event loop, nothing else could be answered and the wait would time out.
    answered = threading.Event()
    real = transcripts.parse

    def held(*args: object) -> object:
        assert answered.wait(20), "another request could not be answered while a transcript was parsed"
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(transcripts, "parse", held)
    task = asyncio.create_task(
        call(
            client, world, "author", "POST", _url(world, number, "transcript/"), files={"file": ("call.json", content)}
        )
    )
    await asyncio.sleep(0.2)
    meanwhile = await call(client, world, "member", "GET", _url(world, other, ""))
    assert meanwhile.status_code == 200
    answered.set()
    resp = await task
    assert resp.status_code == 201, resp.text[:500]
    assert resp.json()["imported"] == 15_000
    assert resp.json()["speakers"] == [{"label": f"SPEAKER_0{i}", "count": 5_000} for i in range(3)]


# ---------------------------------------------------------------------------
# Who imported, on whose behalf
# ---------------------------------------------------------------------------


async def _revision(db: AsyncSession, world: World, number: int) -> PassageRevision:
    from specivo.models.meeting import Meeting

    meeting_id = await db.scalar(
        select(Meeting.id).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    rows = (
        await db.execute(
            select(PassageRevision).where(PassageRevision.meeting_id == meeting_id).order_by(PassageRevision.id.desc())
        )
    ).scalars()
    return next(iter(rows))


async def test_a_personal_key_records_its_person_and_an_agent_its_person(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = (await create_meeting(client, world))["number"]
    assert (await _upload(client, world, "author", number, VTT)).status_code == 201
    revision = await _revision(db_session, world, number)
    author = world.user("author")
    assert (revision.user_id, revision.on_behalf_of_id, revision.autonomous) == (author.id, author.id, False)
    assert revision.api_key_id is not None

    assert (await _upload(client, world, "agent_for_author", number, VTT, mode="append")).status_code == 201
    revision = await _revision(db_session, world, number)
    agent = world.user("agent_for_author")
    assert (revision.user_id, revision.on_behalf_of_id, revision.autonomous) == (agent.id, author.id, False)

    audit = (
        await db_session.execute(
            select(SecurityAuditLog.details).where(
                SecurityAuditLog.event_type == "meeting_transcript_imported", SecurityAuditLog.user_id == agent.id
            )
        )
    ).scalar_one()
    assert audit["on_behalf_of"] == author.id and audit["force"] is False and audit["mode"] == "append"
    assert "We ship" not in json.dumps(audit) and "Alex" not in json.dumps(audit)


async def test_an_agent_participant_cannot_import_for_a_person_who_cannot_open_the_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The service account is a participant; the person it works for manages meetings but is not one."""
    number = await _restricted(client, world, "agent_for_deleter")
    assert (await call(client, world, "agent_for_deleter", "GET", _url(world, number, ""))).status_code == 200
    for preview in (True, False):
        resp = await _upload(client, world, "agent_for_deleter", number, VTT, preview=preview, mode="append")
        assert resp.status_code == 403, resp.text
        assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
        _hidden(resp)
        assert "We ship" not in resp.text
    count = await db_session.scalar(
        select(PassageRevision.id).where(PassageRevision.user_id == world.user("agent_for_deleter").id)
    )
    assert count is None


# ---------------------------------------------------------------------------
# Permissions and visibility
# ---------------------------------------------------------------------------


async def test_a_viewer_lists_passages_but_cannot_preview_or_import(client: AsyncClient, world: World) -> None:
    number = (await create_meeting(client, world))["number"]
    assert (await _upload(client, world, "author", number, VTT)).status_code == 201
    assert (await call(client, world, "member", "GET", _url(world, number, "passages/"))).status_code == 200
    for preview in (True, False):
        resp = await _upload(client, world, "member", number, VTT, preview=preview)
        assert resp.status_code == 403
        assert resp.json()["errors"][0]["code"] == "permission_denied"
        assert "We ship" not in resp.text


async def test_visibility_matrix_of_a_restricted_meeting(client: AsyncClient, world: World) -> None:
    number = await _restricted(client, world, "agent")
    routes = (
        ("GET", "passages/", None),
        ("POST", "transcript/preview/", SECRET_VTT),
        ("POST", "transcript/", SECRET_VTT),
    )

    async def answers(who: str | None) -> list[Response]:
        out = []
        for method, tail, content in routes:
            files = {"file": ("call.vtt", content)} if content else None
            out.append(await call(client, world, who, method, _url(world, number, tail), files=files))
        return out

    # A participant reads the transcript; without manage_meetings it may not import.
    listed, preview, imported = await answers("participant")
    assert listed.status_code == 200 and SECRET_TEXT in listed.text and SECRET_SPEAKER in listed.text
    for resp in (preview, imported):
        assert resp.status_code == 403
        _hidden(resp)

    # Members who may not open it, a manager who is no participant, a member without
    # view_meetings, a non-member and a key limited to another project: 404 everywhere.
    for who in ("member", "manager", "issues_only", "outsider", "scoped"):
        for resp in await answers(who):
            assert resp.status_code == 404, (who, resp.status_code, resp.text)
            _hidden(resp)
    for resp in await answers(None):
        assert resp.status_code == 401
        _hidden(resp)

    # A service account that is a participant itself, working for a member who may not open the
    # meeting: preview and import are refused (the person's rights bind every write) with nothing
    # of the meeting in the body. Reading follows the account's own rights, as for the meeting
    # itself (design, open question 9: the person's rights bind the writes that stamp provenance).
    listed, preview, imported = await answers("agent")
    assert listed.status_code == 200
    for resp in (preview, imported):
        assert resp.status_code == 403
        assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
        _hidden(resp)

    # Service accounts that are no participants: 404, whoever they work for (here the author).
    for who in ("agent_for_author", "agent_for_meeting_only"):
        for resp in await answers(who):
            assert resp.status_code == 404, (who, resp.text)
            _hidden(resp)


async def test_module_off_hides_every_route_from_everyone(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = (await create_meeting(client, world))["number"]
    assert (await _upload(client, world, "author", number, SECRET_VTT)).status_code == 201
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "meetings")
    )
    await db_session.commit()
    clear_role_cache(db_session)
    for who in ("author", "manager", "admin", "participant"):
        for method, tail in (("GET", "passages/"), ("POST", "transcript/preview/"), ("POST", "transcript/")):
            files = {"file": ("call.vtt", SECRET_VTT)} if method == "POST" else None
            resp = await call(client, world, who, method, _url(world, number, tail), files=files)
            assert resp.status_code == 404, (who, tail, resp.text)
            _hidden(resp)


# ---------------------------------------------------------------------------
# Review fixes: hostile JSON, slow bodies
# ---------------------------------------------------------------------------


async def test_deeply_nested_json_is_a_422_not_a_crash(client: AsyncClient, world: World) -> None:
    number = (await create_meeting(client, world))["number"]
    body = b"[" * 1_000_000
    resp = await client.post(
        _url(world, number, "transcript/"),
        content=body,
        headers={"Authorization": f"Bearer {world.keys['author']}", "Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text[:300]


async def test_a_body_that_arrives_too_slowly_is_408(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.api.v1 import transcript_upload

    monkeypatch.setattr(transcript_upload, "TRANSCRIPT_BODY_READ_SECONDS", 0.2)
    number = (await create_meeting(client, world))["number"]

    async def trickle():
        yield b'{"content": "WEBVTT'
        await asyncio.sleep(1)
        yield b'"}'

    resp = await client.post(
        _url(world, number, "transcript/"),
        content=trickle(),
        headers={"Authorization": f"Bearer {world.keys['author']}", "Content-Type": "application/json"},
    )
    assert resp.status_code == 408
    assert resp.json()["errors"][0]["code"] == "request_timeout"
