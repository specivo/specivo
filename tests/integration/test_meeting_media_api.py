"""Meeting media over REST: upload, playback with range requests, delete keeping the transcript, visibility.

Runs with the attachments directory in a temporary directory, so every test
asserts what is on disk after the request: a refused upload leaves nothing.
Recordings are served by the meeting's own routes (``.../media/stream/``,
``.../media/download/``; test_meeting_media_routes); the generic attachment
routes (metadata, download, thumbnail, change, delete, the project's
attachment map and search) refuse them to everyone.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.core.config import get_settings
from specivo.models.attachment import Attachment
from specivo.models.project import EnabledModule
from specivo.models.search import SearchSource
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service
from specivo.services.attachment_service import AttachmentService
from specivo.services.permission_service import clear_role_cache
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.meeting import conversation_id_of
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting, forget_audit_throttle
from tests.integration.project_purge_helpers import run_batches

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

VTT = (
    b"WEBVTT\n\n"
    b"00:00:01.000 --> 00:00:04.000\n<v Alex Kim>We ship on Friday.</v>\n\n"
    b"00:00:04.500 --> 00:00:06.000\n<v Priya Nair>Agreed.</v>\n"
)
SANDBOX = "sandbox; default-src 'none'; frame-ancestors 'none'"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MMD")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def _as(
    client: AsyncClient, world: World, who: str | None, method: str, path: str, *, headers: dict[str, str], **kw: object
) -> Response:
    """One request as *who* with extra *headers* (``call`` sets only the credentials)."""
    if who is not None:
        headers = {**headers, "Authorization": f"Bearer {world.keys[who]}"}
    return await client.request(method, path, headers=headers, **kw)  # type: ignore[arg-type]


def _media_url(world: World, number: int) -> str:
    return f"{world.base}{number}/media/"


async def _upload(
    client: AsyncClient,
    world: World,
    who: str | None,
    number: int,
    content: bytes,
    *,
    filename: str = "call.mp3",
    content_type: str = "audio/mpeg",
) -> Response:
    files = {"file": (filename, content, content_type)}
    return await call(client, world, who, "POST", _media_url(world, number), files=files)


async def _meeting(client: AsyncClient, world: World, **fields: object) -> int:
    return int((await create_meeting(client, world, **fields))["number"])


async def _restricted(client: AsyncClient, world: World, *extra: str) -> int:
    people = [{"user_id": world.user(name).id} for name in ("participant", *extra)]
    return await _meeting(client, world, title="Board call", visibility="participants", participants=people)


async def _audit_rows(db: AsyncSession, event: str, **where: object) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == event)
    for name, value in where.items():
        stmt = stmt.where(getattr(SecurityAuditLog, name) == value)
    return list((await db.execute(only_own_audit_rows(stmt.order_by(SecurityAuditLog.id)))).scalars())


# ---------------------------------------------------------------------------
# Upload and playback
# ---------------------------------------------------------------------------


async def test_upload_attaches_and_plays_with_ranges(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number = await _meeting(client, world)
    content = samples.mp3(3 * 1024 * 1024)
    resp = await _upload(client, world, "author", number, content, filename="../../weekly call.mp3")
    assert resp.status_code == 201, resp.text
    media = resp.json()["media"]
    assert media["content_type"] == "audio/mpeg"
    assert media["filesize"] == len(content)
    assert media["filename"] == "weekly call.mp3"
    stored = _files(upload_dir)
    assert len(stored) == 1 and stored[0].suffix == ".mp3" and stored[0].read_bytes() == content

    got = await call(client, world, "member", "GET", f"{world.base}{number}/")
    url = got.json()["media"]["url"]
    assert url == f"{world.base}{number}/media/stream/"

    whole = await call(client, world, "member", "GET", url)
    assert whole.status_code == 200 and whole.content == content
    assert whole.headers["accept-ranges"] == "bytes"

    for header, start, end in (
        ("bytes=0-99", 0, 99),
        ("bytes=1000-1999", 1000, 1999),
        ("bytes=3000000-", 3000000, len(content) - 1),
        ("bytes=-500", len(content) - 500, len(content) - 1),
    ):
        part = await _as(client, world, "member", "GET", url, headers={"Range": header})
        assert part.status_code == 206, header
        assert part.content == content[start : end + 1], header
        assert part.headers["content-range"] == f"bytes {start}-{end}/{len(content)}"
        assert part.headers["content-type"] == "audio/mpeg"

    beyond = await _as(client, world, "member", "GET", url, headers={"Range": f"bytes={len(content) + 10}-"})
    assert beyond.status_code == 416
    assert beyond.headers["content-range"] == f"bytes */{len(content)}"


@pytest.mark.parametrize(
    ("content", "filename", "declared", "expected"),
    [
        (samples.mp4(b"M4A "), "voice.m4a", "audio/mp4", "audio/mp4"),
        (samples.mp4(b"isom"), "screen.mp4", "video/mp4", "video/mp4"),
        (samples.ogg(), "call.ogg", "audio/ogg", "audio/ogg"),
        (samples.wav(), "call.wav", "audio/wav", "audio/wav"),
        (samples.ebml(b"webm"), "call.webm", "audio/webm", "audio/webm"),
        (samples.ebml(b"webm"), "screen.webm", "video/webm", "video/webm"),
        # The name and the header do not decide: the bytes do.
        (samples.wav(), "call.mp3", "audio/mpeg", "audio/wav"),
    ],
    ids=["m4a", "mp4", "ogg", "wav", "webm-audio", "webm-video", "wav-named-mp3"],
)
async def test_each_allowed_type_is_stored_as_sniffed(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    content: bytes,
    filename: str,
    declared: str,
    expected: str,
) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, "author", number, content, filename=filename, content_type=declared)
    assert resp.status_code == 201, resp.text
    assert resp.json()["media"]["content_type"] == expected
    assert [p.read_bytes() for p in _files(upload_dir)] == [content]


async def test_media_headers_on_full_and_partial_responses(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, "author", number, samples.mp3(), content_type="text/html")
    url = resp.json()["media"]["url"]
    for headers, status in (({}, 200), ({"Range": "bytes=0-9"}, 206)):
        got = await _as(client, world, "member", "GET", url, headers=headers)
        assert got.status_code == status
        assert got.headers["content-type"] == "audio/mpeg"
        assert got.headers["x-content-type-options"] == "nosniff"
        assert got.headers.get_list("content-security-policy") == [SANDBOX]
        assert got.headers["cross-origin-resource-policy"] == "same-origin"
        assert got.headers["content-disposition"].startswith("inline;")


async def test_an_html_mp3_polyglot_is_never_served_as_html(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    number = await _meeting(client, world)
    # HTML first: not an MP3 by its first bytes, refused.
    refused = await _upload(
        client, world, "author", number, samples.html_then_mp3(), filename="page.html", content_type="text/html"
    )
    assert refused.status_code == 415 and refused.json()["errors"][0]["code"] == "media_type_not_allowed"
    assert _files(upload_dir) == []
    # Valid MP3 whose tag holds a page: stored, and only ever audio/mpeg in a sandbox.
    stored = await _upload(
        client, world, "author", number, samples.mp3_html_polyglot(), filename="page.html", content_type="text/html"
    )
    assert stored.status_code == 201, stored.text
    got = await call(client, world, "member", "GET", stored.json()["media"]["url"])
    assert got.status_code == 200
    assert got.headers["content-type"] == "audio/mpeg"
    assert "html" not in got.headers["content-type"]
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers.get_list("content-security-policy") == [SANDBOX]
    assert stored.json()["media"]["filename"] == "page.mp3"
    assert 'filename="page.mp3"' in got.headers["content-disposition"]
    assert not any(p.suffix == ".html" for p in _files(upload_dir))


async def test_a_stored_type_outside_the_allow_list_is_a_plain_download(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    """A backstop for a bug or a hand edit of the row: never inline, never the stored type."""
    number = await _meeting(client, world)
    resp = await _upload(client, world, "author", number, samples.mp3())
    attachment = await db_session.get(Attachment, resp.json()["media"]["attachment_id"])
    assert attachment is not None
    attachment.content_type = "text/html"
    await db_session.commit()
    got = await call(client, world, "member", "GET", resp.json()["media"]["url"])
    assert got.status_code == 200
    assert got.headers["content-type"] == "application/octet-stream"
    assert got.headers["content-disposition"].startswith("attachment;")
    assert got.headers.get_list("content-security-policy") == [SANDBOX]


async def test_pages_allow_media_from_self(client: AsyncClient, world: World) -> None:
    number = await _meeting(client, world)
    for path in (f"{world.base}{number}/", "/auth/login/"):
        got = await call(client, world, "member", "GET", path)
        policy = got.headers.get_list("content-security-policy")
        assert len(policy) == 1, path
        assert "media-src 'self'" in policy[0], path


# ---------------------------------------------------------------------------
# Refusals: size and type, nothing left on disk
# ---------------------------------------------------------------------------


async def test_a_file_over_the_limit_is_413_and_leaves_nothing(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_size_mb", 1)
    number = await _meeting(client, world)
    big = samples.mp3(1024 * 1024 + 10)
    resp = await _upload(client, world, "author", number, big)
    assert resp.status_code == 413 and resp.json()["errors"][0]["code"] == "media_too_large"
    assert _files(upload_dir) == []

    # Without a Content-Length the limit holds while the body streams in.
    boundary = "media-boundary"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="big.mp3"\r\n'
        "Content-Type: audio/mpeg\r\n\r\n"
    ).encode()

    async def body() -> AsyncIterator[bytes]:
        yield head
        for start in range(0, len(big), 64 * 1024):
            yield big[start : start + 64 * 1024]
        yield f"\r\n--{boundary}--\r\n".encode()

    streamed = await _as(
        client,
        world,
        "author",
        "POST",
        _media_url(world, number),
        content=body(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert streamed.status_code == 413 and streamed.json()["errors"][0]["code"] == "media_too_large"
    assert _files(upload_dir) == []
    meeting = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    assert meeting["media"] is None

    # Just under the limit is fine.
    ok = await _upload(client, world, "author", number, samples.mp3(1024 * 1024))
    assert ok.status_code == 201, ok.text


async def test_a_pdf_named_mp3_is_415_and_leaves_nothing(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, "author", number, samples.pdf(), filename="call.mp3")
    assert resp.status_code == 415 and resp.json()["errors"][0]["code"] == "media_type_not_allowed"
    assert _files(upload_dir) == []


async def test_bad_forms_are_refused(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number = await _meeting(client, world)
    url = _media_url(world, number)
    empty = await _upload(client, world, "author", number, b"")
    assert empty.status_code == 422
    wrong_field = await call(client, world, "author", "POST", url, files={"recording": ("a.mp3", samples.mp3())})
    assert wrong_field.status_code == 422
    two = await call(
        client,
        world,
        "author",
        "POST",
        url,
        files=[("file", ("a.mp3", samples.mp3(), "audio/mpeg")), ("file", ("b.mp3", samples.mp3(), "audio/mpeg"))],
    )
    assert two.status_code == 422
    raw = await _as(client, world, "author", "POST", url, content=samples.mp3(), headers={"Content-Type": "audio/mpeg"})
    assert raw.status_code == 415 and raw.json()["errors"][0]["code"] == "unsupported_media_type"
    assert _files(upload_dir) == []


async def test_the_ordinary_attachment_limit_still_applies_to_issues(
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(attachment_service, "_max_file_size", 1024 * 1024)
    monkeypatch.setattr(get_settings(), "meeting_media_max_size_mb", 5)
    issue = await add_issue(db_session, world, "notes")
    content = samples.mp3(2 * 1024 * 1024)
    to_issue = await call(
        client,
        world,
        "author",
        "POST",
        "/api/v1/attachments/",
        files={"file": ("call.mp3", content, "application/octet-stream")},
        data={"container_type": "Issue", "container_id": str(issue.id)},
    )
    assert to_issue.status_code == 422, to_issue.text
    number = await _meeting(client, world)
    assert (await _upload(client, world, "author", number, content)).status_code == 201


# ---------------------------------------------------------------------------
# Visibility: the meetings routes and the generic attachment routes
# ---------------------------------------------------------------------------


async def test_a_reader_who_may_not_open_the_meeting_gets_404_everywhere(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number = await _restricted(client, world)
    resp = await _upload(client, world, "author", number, samples.mp3(), filename="board-secret.mp3")
    assert resp.status_code == 201, resp.text
    attachment_id = resp.json()["media"]["attachment_id"]
    stream = f"{world.base}{number}/media/stream/"
    paths = (
        stream,
        f"{world.base}{number}/media/download/",
        f"/api/v1/attachments/{attachment_id}/download/",
        f"/api/v1/attachments/{attachment_id}/",
        f"/api/v1/attachments/{attachment_id}/thumbnail/",
    )
    for who in ("member", "issues_only", "outsider", "manager", "scoped", "agent_for_deleter", None):
        for path in paths:
            got = await _as(client, world, who, "GET", path, headers={"Range": "bytes=0-9"})
            assert got.status_code in (401, 404), (who, path, got.status_code)
            assert "board-secret" not in got.text
        meeting = await call(client, world, who, "GET", f"{world.base}{number}/")
        assert meeting.status_code in (401, 404), who
    for who in ("author", "participant", "admin"):
        got = await _as(client, world, who, "GET", stream, headers={"Range": "bytes=0-9"})
        assert got.status_code == 206, who

    # The module switched off hides it from administrators too.
    module = await db_session.scalar(
        select(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "meetings")
    )
    await db_session.delete(module)
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await call(client, world, "admin", "GET", stream)).status_code == 404


async def test_media_is_never_in_attachment_lists_or_search(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, "author", number, samples.mp3(), filename="quarterly-recording.mp3")
    attachment_id = resp.json()["media"]["attachment_id"]
    admin = world.user("admin")
    files = await AttachmentService().build_project_attachment_map(db_session, world.project, admin)
    assert "quarterly-recording.mp3" not in files
    indexed = await db_session.scalar(
        select(SearchSource.id).where(SearchSource.source_type == "attachment", SearchSource.entity_id == attachment_id)
    )
    assert indexed is None
    found = await call(
        client,
        world,
        "admin",
        "GET",
        "/api/v1/search/",
        params={"q": "quarterly-recording", "scope": "attachments", "project_key": world.project.key},
    )
    assert found.status_code == 200
    assert found.json()["total_count"] == 0


async def test_media_cannot_be_changed_through_the_generic_attachment_routes(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    number = await _meeting(client, world)
    resp = await _upload(client, world, "author", number, samples.mp3())
    meeting_id = resp.json()["id"]
    attachment_id = resp.json()["media"]["attachment_id"]
    for who in ("author", "manager", "admin"):
        deleted = await call(client, world, who, "DELETE", f"/api/v1/attachments/{attachment_id}/")
        assert deleted.status_code == 404, who
        patched = await call(
            client, world, who, "PATCH", f"/api/v1/attachments/{attachment_id}/", json={"description": "x"}
        )
        assert patched.status_code == 404, who
    direct = await call(
        client,
        world,
        "author",
        "POST",
        "/api/v1/attachments/",
        files={"file": ("call.mp3", samples.mp3(), "audio/mpeg")},
        data={"container_type": "Meeting", "container_id": str(meeting_id)},
    )
    assert direct.status_code == 422
    assert len(_files(upload_dir)) == 1


# ---------------------------------------------------------------------------
# Permissions and "on behalf of"
# ---------------------------------------------------------------------------


async def test_writes_need_manage_meetings(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number = await _meeting(client, world)
    assert (await _upload(client, world, "member", number, samples.mp3())).status_code == 403
    assert (await _upload(client, world, "outsider", number, samples.mp3())).status_code == 404
    assert (await _upload(client, world, None, number, samples.mp3())).status_code == 401
    # A key limited to another project does not reach this one.
    assert (await _upload(client, world, "scoped", number, samples.mp3())).status_code == 404
    assert _files(upload_dir) == []
    assert (await _upload(client, world, "author", number, samples.mp3())).status_code == 201
    for who, status in (("member", 403), ("outsider", 404), ("scoped", 404)):
        got = await call(client, world, who, "DELETE", _media_url(world, number))
        assert got.status_code == status, who
    assert len(_files(upload_dir)) == 1


async def test_an_agent_whose_person_lacks_manage_meetings_is_refused(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    """The agent is an editor, the member it works for only views meetings: 403 ``on_behalf_of_not_permitted``."""
    number = await _meeting(client, world)
    resp = await _upload(client, world, "agent", number, samples.mp3())
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    assert _files(upload_dir) == []
    assert (await _upload(client, world, "author", number, samples.mp3())).status_code == 201
    deleted = await call(client, world, "agent", "DELETE", _media_url(world, number))
    assert deleted.status_code == 403 and deleted.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    assert len(_files(upload_dir)) == 1


async def test_an_agent_for_a_non_participant_gets_404_and_is_audited(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    """The account is a participant and may manage meetings; its person is not a participant: 404, audited."""
    await forget_audit_throttle()
    number = await _restricted(client, world, "agent_for_deleter")
    resp = await _upload(client, world, "agent_for_deleter", number, samples.mp3())
    assert resp.status_code == 404
    assert _files(upload_dir) == []
    agent_id = world.user("agent_for_deleter").id
    refusals = await _audit_rows(db_session, "on_behalf_of_refused", user_id=agent_id)
    assert refusals and refusals[-1].details["reason"] == "on_behalf_of_not_permitted"

    assert (await _upload(client, world, "author", number, samples.mp3())).status_code == 201
    await forget_audit_throttle()
    deleted = await call(client, world, "agent_for_deleter", "DELETE", _media_url(world, number))
    assert deleted.status_code == 404
    assert len(_files(upload_dir)) == 1
    assert len(await _audit_rows(db_session, "on_behalf_of_refused", user_id=agent_id)) == len(refusals) + 1


async def test_an_agent_records_its_person(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    assert (await _upload(client, world, "agent_for_author", number, samples.mp3())).status_code == 201
    assert (await call(client, world, "agent_for_author", "DELETE", _media_url(world, number))).status_code == 200
    agent_id = world.user("agent_for_author").id
    for event in ("meeting_media_uploaded", "meeting_media_deleted"):
        rows = await _audit_rows(db_session, event, user_id=agent_id)
        assert len(rows) == 1, event
        assert rows[0].details["on_behalf_of"] == world.user("author").id
        assert rows[0].details["number"] == number
        assert "call.mp3" not in str(rows[0].details)


# ---------------------------------------------------------------------------
# Replace and delete
# ---------------------------------------------------------------------------


async def test_a_second_upload_replaces_the_first(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    first = await _upload(client, world, "author", number, samples.mp3())
    first_id = first.json()["media"]["attachment_id"]
    second_content = samples.wav()
    second = await _upload(client, world, "author", number, second_content, filename="call.wav")
    assert second.status_code == 201
    assert second.json()["media"]["attachment_id"] != first_id
    assert [p.read_bytes() for p in _files(upload_dir)] == [second_content]
    assert await db_session.get(Attachment, first_id) is None
    played = await call(client, world, "author", "GET", f"{world.base}{number}/media/stream/")
    assert played.status_code == 200 and played.content == second_content
    rows = await _audit_rows(db_session, "meeting_media_uploaded", project_id=world.project.id)
    assert [row.details["replaced"] for row in rows] == [False, True]


async def test_delete_removes_the_file_and_keeps_the_transcript(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    imported = await call(
        client, world, "author", "POST", f"{world.base}{number}/transcript/", files={"file": ("c.vtt", VTT, "text/vtt")}
    )
    assert imported.status_code == 201, imported.text
    uploaded = await _upload(client, world, "author", number, samples.mp3())
    attachment_id = uploaded.json()["media"]["attachment_id"]

    deleted = await call(client, world, "author", "DELETE", _media_url(world, number))
    assert deleted.status_code == 200, deleted.text
    body = deleted.json()
    assert body["media"] is None and body["media_deleted_at"] is not None
    assert body["media_deleted_by"]["id"] == world.user("author").id
    assert _files(upload_dir) == []
    assert await db_session.get(Attachment, attachment_id) is None
    for path in ("stream", "download"):
        gone = await call(client, world, "author", "GET", f"{world.base}{number}/media/{path}/")
        assert gone.status_code == 404

    passages = (
        await db_session.execute(
            select(Passage.number, Passage.start_ms, Passage.end_ms, Passage.text)
            .where(Passage.conversation_id == conversation_id_of(body["id"]))
            .order_by(Passage.position)
        )
    ).all()
    assert [tuple(p) for p in passages] == [(1, 1000, 4000, "We ship on Friday."), (2, 4500, 6000, "Agreed.")]
    listed = await call(client, world, "member", "GET", f"{world.base}{number}/passages/")
    assert [(p["start_ms"], p["end_ms"]) for p in listed.json()["items"]] == [(1000, 4000), (4500, 6000)]
    again = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()
    assert again["media_deleted_at"] == body["media_deleted_at"]

    assert (await call(client, world, "author", "DELETE", _media_url(world, number))).status_code == 404
    rows = await _audit_rows(db_session, "meeting_media_deleted", project_id=world.project.id)
    assert len(rows) == 1 and rows[0].user_id == world.user("author").id

    # A new upload clears the deletion mark.
    fresh = await _upload(client, world, "author", number, samples.mp3())
    assert fresh.json()["media_deleted_at"] is None and fresh.json()["media"] is not None


async def test_deleting_the_meeting_removes_its_file(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    uploaded = await _upload(client, world, "author", number, samples.mp3())
    attachment_id = uploaded.json()["media"]["attachment_id"]
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{number}/")
    assert resp.status_code == 204
    assert _files(upload_dir) == []
    assert await db_session.get(Attachment, attachment_id) is None


# ---------------------------------------------------------------------------
# media_url, offset, the list's byte total, the retention setting
# ---------------------------------------------------------------------------


async def test_media_url_and_offset(client: AsyncClient, world: World) -> None:
    created = await create_meeting(client, world, media_url="https://recordings.example.com/call/1")
    number = created["number"]
    assert created["media_url"] == "https://recordings.example.com/call/1" and created["media"] is None
    patched = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/",
        json={"lock_version": created["lock_version"], "media_offset_ms": -1500},
    )
    assert patched.status_code == 200 and patched.json()["media_offset_ms"] == -1500
    for bad in ("javascript:alert(1)", "ftp://example.com/a.mp3", "https://", "https://example.com/a b"):
        resp = await call(
            client,
            world,
            "author",
            "PATCH",
            f"{world.base}{number}/",
            json={"lock_version": patched.json()["lock_version"], "media_url": bad},
        )
        assert resp.status_code == 422, bad


async def test_the_list_reports_media_bytes_of_meetings_the_reader_may_open(
    client: AsyncClient, world: World, upload_dir: Path
) -> None:
    open_number = await _meeting(client, world)
    hidden = await _restricted(client, world)
    small, large = samples.mp3(5000), samples.mp3(9000)
    await _upload(client, world, "author", open_number, small)
    await _upload(client, world, "author", hidden, large)
    member = await call(client, world, "member", "GET", world.base)
    assert member.json()["media_bytes"] == len(small)
    participant = await call(client, world, "participant", "GET", world.base, params={"status": "cancelled"})
    assert participant.json()["total_count"] == 0
    assert participant.json()["media_bytes"] == len(small) + len(large)


async def test_the_retention_setting_is_a_project_setting(client: AsyncClient, world: World) -> None:
    url = f"/api/v1/projects/{world.project.key}/"
    assert (await call(client, world, "manager", "GET", url)).json()["meeting_media_retention_days"] == 0
    set_30 = await call(client, world, "manager", "PATCH", url, json={"meeting_media_retention_days": 30})
    assert set_30.status_code == 200, set_30.text
    assert (await call(client, world, "manager", "GET", url)).json()["meeting_media_retention_days"] == 30
    negative = await call(client, world, "manager", "PATCH", url, json={"meeting_media_retention_days": -1})
    assert negative.status_code == 422


# ---------------------------------------------------------------------------
# Bounded parsing: part headers and the whole streamed body
# ---------------------------------------------------------------------------

_BOUNDARY = "media-boundary"


async def _post_stream(client: AsyncClient, world: World, number: int, pieces: list[bytes]) -> Response:
    """POST *pieces* as a chunked multipart body (no Content-Length)."""

    async def body() -> AsyncIterator[bytes]:
        for piece in pieces:
            yield piece

    return await _as(
        client,
        world,
        "author",
        "POST",
        _media_url(world, number),
        content=body(),
        headers={"Content-Type": f"multipart/form-data; boundary={_BOUNDARY}"},
    )


def _part_head(*extra_headers: str) -> bytes:
    lines = [
        f"--{_BOUNDARY}",
        'Content-Disposition: form-data; name="file"; filename="call.mp3"',
        "Content-Type: audio/mpeg",
        *extra_headers,
    ]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


_END = f"\r\n--{_BOUNDARY}--\r\n".encode()


async def test_an_oversized_part_header_is_413(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number = await _meeting(client, world)
    resp = await _post_stream(client, world, number, [_part_head("X-Pad: " + "a" * 20_000), samples.mp3(), _END])
    assert resp.status_code == 413 and resp.json()["errors"][0]["code"] == "media_too_large"
    assert _files(upload_dir) == []


async def test_too_many_part_headers_is_413(client: AsyncClient, world: World, upload_dir: Path) -> None:
    number = await _meeting(client, world)
    headers = [f"X-Extra-{i}: {i}" for i in range(10)]
    resp = await _post_stream(client, world, number, [_part_head(*headers), samples.mp3(), _END])
    assert resp.status_code == 413 and resp.json()["errors"][0]["code"] == "media_too_large"
    assert _files(upload_dir) == []


async def test_a_chunked_body_over_the_bound_is_413_with_the_file_in_limit(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file itself is within the limit; the bytes after the form's end push the body past its bound."""
    monkeypatch.setattr(get_settings(), "meeting_media_max_size_mb", 1)
    number = await _meeting(client, world)
    epilogue = [b"x" * (64 * 1024) for _ in range(20)]
    resp = await _post_stream(client, world, number, [_part_head(), samples.mp3(512 * 1024), _END, *epilogue])
    assert resp.status_code == 413 and resp.json()["errors"][0]["code"] == "media_too_large"
    assert _files(upload_dir) == []
    meeting = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    assert meeting["media"] is None


async def test_a_cut_off_upload_leaves_nothing(client: AsyncClient, world: World, upload_dir: Path) -> None:
    """The body ends in the middle of the file part: refused, and the partial file is gone."""
    number = await _meeting(client, world)
    resp = await _post_stream(client, world, number, [_part_head(), samples.mp3(200 * 1024)])
    assert resp.status_code == 422
    assert _files(upload_dir) == []


async def test_an_upload_that_pauses_too_long_is_408(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from specivo.services import meeting_media_upload

    monkeypatch.setattr(meeting_media_upload, "MEETING_MEDIA_BODY_IDLE_SECONDS", 0.05)
    number = await _meeting(client, world)

    async def body() -> AsyncIterator[bytes]:
        yield _part_head()
        yield samples.mp3(8 * 1024)
        await asyncio.sleep(0.5)
        yield _END

    resp = await _as(
        client,
        world,
        "author",
        "POST",
        _media_url(world, number),
        content=body(),
        headers={"Content-Type": f"multipart/form-data; boundary={_BOUNDARY}"},
    )
    assert resp.status_code == 408 and resp.json()["errors"][0]["code"] == "request_timeout"
    assert _files(upload_dir) == []


async def test_a_cookie_only_form_is_refused_without_reading_it_all(
    client: AsyncClient, world: World, upload_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CSRF check reads a form for its token only up to the attachment limit plus 1 MiB, before any sign-in."""
    monkeypatch.setattr(get_settings(), "attachment_max_size_mb", 1)
    number = await _meeting(client, world)
    sent = 0
    total = 6 * 1024 * 1024

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        yield _part_head()
        while sent < total:
            sent += 64 * 1024
            yield b"\xff" * (64 * 1024)
        yield _END

    resp = await client.post(
        _media_url(world, number),
        content=body(),
        headers={"Content-Type": f"multipart/form-data; boundary={_BOUNDARY}", "Cookie": "access_token=forged"},
    )
    assert resp.status_code == 403
    assert sent < total
    assert _files(upload_dir) == []


async def test_a_failure_after_the_file_is_in_place_keeps_the_old_recording(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import meeting_media_service

    number = await _meeting(client, world)
    first = await _upload(client, world, "author", number, samples.mp3())
    old_id = first.json()["media"]["attachment_id"]
    old_files = _files(upload_dir)

    async def broken(*_args: object) -> None:
        raise RuntimeError("hook failed")

    monkeypatch.setattr(meeting_media_service, "media_stored", broken)
    with pytest.raises(RuntimeError, match="hook failed"):
        await _upload(client, world, "author", number, samples.wav(), filename="call.wav")
    await db_session.rollback()
    assert _files(upload_dir) == old_files
    assert await db_session.get(Attachment, old_id) is not None
    meeting = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    assert meeting["media"]["attachment_id"] == old_id


async def test_a_meeting_deleted_while_the_body_arrives_leaves_nothing(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.api.v1 import meeting_media as route
    from specivo.models.meeting import Meeting

    number = await _meeting(client, world)
    receive = route.receive

    async def receive_then_delete(request: object, upload_dir_arg: Path, **kwargs: object) -> object:
        received = await receive(request, upload_dir_arg, **kwargs)  # type: ignore[arg-type]
        meeting = await db_session.scalar(
            select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
        )
        await db_session.delete(meeting)
        await db_session.commit()
        return received

    monkeypatch.setattr(route, "receive", receive_then_delete)
    resp = await _upload(client, world, "author", number, samples.mp3())
    assert resp.status_code == 404
    assert _files(upload_dir) == []


async def test_deleting_the_project_removes_its_recordings(
    client: AsyncClient, world: World, upload_dir: Path, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    uploaded = await _upload(client, world, "author", number, samples.mp3())
    attachment_id = uploaded.json()["media"]["attachment_id"]
    resp = await call(client, world, "admin", "DELETE", f"/api/v1/projects/{world.project.key}/")
    assert resp.status_code == 204, resp.text
    await run_batches(db_session, world.project.id)
    assert _files(upload_dir) == []
    assert await db_session.get(Attachment, attachment_id, populate_existing=True) is None
