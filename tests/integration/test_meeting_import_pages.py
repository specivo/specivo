"""The import dialog and the speaker mapping screen of a meeting (web routes).

The world is :mod:`tests.integration.meeting_world` (prefix ``MIM``):
``author`` manages meetings, ``member`` and ``participant`` only view them,
``manager`` holds every permission but is no participant of a restricted
meeting. The dialog posts multipart forms as the browser does (session
cookie, CSRF token, ``HX-Request``). Hidden things are checked to be absent
from the HTML, and a preview is checked to have stored nothing.
"""

from __future__ import annotations

import json
import re

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage, Speaker
from specivo.models.meeting import ExternalParticipant, Meeting
from specivo.models.security_audit import SecurityAuditLog
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting, forget_audit_throttle
from tests.integration.passage_link_helpers import link
from tests.integration.test_meeting_pages import cookies, get

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

INJECTED = "<img src=x onerror=alert(1)>"

GOOD_VTT = (
    "WEBVTT\n\n"
    "00:00:01.000 --> 00:00:04.000\n<v Alex Kim>Shall we start with the delivery dates?</v>\n\n"
    "00:00:05.000 --> 00:00:08.000\n<v Priya Nair>Yes, the warehouse confirmed Tuesday.</v>\n\n"
    "00:00:09.000 --> 00:00:12.000\n<v Alex Kim>Then the pallets go out on Wednesday.</v>\n"
)
# Line 6 holds an unreadable timing: a warning, the cue is kept without times.
BROKEN_VTT = (
    "WEBVTT\n\n"
    "00:00:01.000 --> 00:00:04.000\n<v Alex Kim>Shall we start?</v>\n\n"
    "00:00:xx.000 --> 00:00:08.000\n<v Priya Nair>Broken timing here.</v>\n\n"
    "00:00:09.000 --> 00:00:12.000\n<v Priya Nair>Next item.</v>\n"
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MIM")


def page_url(world: World, number: int) -> str:
    return f"/projects/{world.project.key}/meetings/{number}/"


async def csrf_for(client: AsyncClient, world: World, who: str) -> str:
    page = await client.get(f"/projects/{world.project.key}/meetings/", cookies=cookies(world.user(who)))
    for key, value in page.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith("csrf_token="):
            return value.split("=", 1)[1].split(";")[0].strip()
    raise AssertionError("no CSRF cookie")


async def post(
    client: AsyncClient,
    world: World,
    who: str,
    url: str,
    data: dict[str, str],
    files: dict[str, tuple[str, bytes, str]] | None = None,
) -> Response:
    """A browser post of the dialog or a speaker row: session cookie, CSRF token, htmx."""
    csrf = await csrf_for(client, world, who)
    # A multipart body even without a file, as the dialog's form sends (hx-encoding).
    files = files or {"file": ("", b"", "application/octet-stream")}
    return await client.post(
        url,
        data={"csrf_token": csrf, **data},
        files=files,
        cookies={**cookies(world.user(who)), "csrf_token": csrf},
        headers={"x-csrf-token": csrf, "hx-request": "true"},
        follow_redirects=False,
    )


async def admin_post(client: AsyncClient, world: World, url: str, content: bytes, **data: str) -> Response:
    """A post of the dialog by the instance administrator signed in in a browser (session with its binding)."""
    headers = await browser_headers(client, world.user("admin").login)
    client.cookies.clear()
    return await client.post(
        url,
        data={"csrf_token": headers["x-csrf-token"], "source": "file", **data},
        files={"file": ("call.vtt", content, "application/octet-stream")},
        headers={**headers, "hx-request": "true"},
        follow_redirects=False,
    )


async def preview_file(
    client: AsyncClient, world: World, number: int, name: str, content: bytes, who: str = "author", **data: str
) -> Response:
    return await post(
        client,
        world,
        who,
        page_url(world, number) + "import/preview/",
        {"source": "file", **data},
        {"file": (name, content, "application/octet-stream")},
    )


async def import_file(
    client: AsyncClient, world: World, number: int, name: str, content: bytes, who: str = "author", **data: str
) -> Response:
    return await post(
        client,
        world,
        who,
        page_url(world, number) + "import/",
        {"source": "file", **data},
        {"file": (name, content, "application/octet-stream")},
    )


def _checkbox(html: str, consequence: str) -> str:
    """The attributes of the confirmation checkbox of *consequence* between ``type`` and its test id."""
    found = re.search(rf'<input type="checkbox" (.*?) data-testid="import-confirm-{consequence}">', html)
    assert found is not None, html
    return found.group(1)


def _submit_disabled(html: str) -> bool:
    """Whether the report's Import button starts disabled (until every confirmation shown is ticked)."""
    found = re.search(r'<button type="button" class="sp-btn sp-btn-(?:primary|danger)" (disabled)?', html)
    assert found is not None, html
    return found.group(1) is not None


async def stored(db: AsyncSession, meeting_number: int, world: World) -> tuple[int, int, str]:
    """The meeting's passages, speaker rows and transcript status, read from the database."""
    meeting = await db.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == meeting_number)
    )
    assert meeting is not None
    await db.refresh(meeting)
    passages = await db.scalar(select(func.count(Passage.id)).where(Passage.conversation_id == meeting.conversation_id))
    speakers = await db.scalar(select(func.count(Speaker.id)).where(Speaker.conversation_id == meeting.conversation_id))
    return int(passages or 0), int(speakers or 0), meeting.transcript_status


def whisperx(*segments: tuple[str, str]) -> bytes:
    return json.dumps(
        {
            "segments": [
                {"start": i * 2.0, "end": i * 2.0 + 1.5, "text": t, "speaker": s} for i, (s, t) in enumerate(segments)
            ]
        }
    ).encode()


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


async def test_preview_of_a_valid_file_stores_nothing(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world)
    guests_before = await db_session.scalar(select(func.count(ExternalParticipant.id)))

    resp = await preview_file(client, world, meeting["number"], "call.vtt", GOOD_VTT.encode())

    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'data-testid="import-format-found">WebVTT<' in html
    assert re.search(r'data-testid="import-passage-count">3<', html)
    assert re.search(r'data-testid="import-speaker-count">2<', html)
    assert html.count('data-testid="import-passage"') == 3
    assert "Then the pallets go out on Wednesday." in html
    labels = re.findall(r'data-testid="import-speaker-label">([^<]*)<', html)
    assert labels == ["Alex Kim", "Priya Nair"]
    assert 'data-testid="import-submit"' in html
    # Nothing was stored: no passage, no speaker row, no guest, the meeting still has no transcript.
    assert await stored(db_session, meeting["number"], world) == (0, 0, "none")
    assert await db_session.scalar(select(func.count(ExternalParticipant.id))) == guests_before
    passages = await call(client, world, "author", "GET", f"{world.base}{meeting['number']}/passages/")
    assert passages.json()["total_count"] == 0


async def test_preview_proposes_the_member_a_label_names(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world)
    content = whisperx(("MIM member", "I can take that."), ("SPEAKER_01", "Agreed."))

    resp = await preview_file(client, world, meeting["number"], "call.json", content)

    rows = re.findall(r'data-testid="import-speaker">(.*?)</tr>', resp.text, re.S)
    assert len(rows) == 2
    assert 'data-testid="import-speaker-match">MIM member<' in rows[0]
    assert "matched by name" in rows[0]
    assert "Not mapped yet" in rows[1]


async def test_a_broken_cue_is_a_warning_with_its_line(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world)

    resp = await preview_file(client, world, meeting["number"], "call.vtt", BROKEN_VTT.encode())

    html = resp.text
    group = re.search(r'data-testid="import-warning" data-code="bad_timestamp">(.*?)</li>\s*</ul>', html, re.S)
    assert group is not None, html
    assert re.findall(r'data-testid="import-warning-line">([^<]*)<', group.group(1)) == ["Line 6"]
    assert 'data-testid="import-submit"' in html
    assert await stored(db_session, meeting["number"], world) == (0, 0, "none")

    done = await import_file(client, world, meeting["number"], "call.vtt", BROKEN_VTT.encode())
    assert done.status_code == 204, done.text
    assert (await stored(db_session, meeting["number"], world))[0] == 3


@pytest.mark.parametrize(
    ("name", "content", "code", "line"),
    [
        ("call.vtt", b"\x00\x01\x02\xff\xfe" * 50, "not_text", "Whole file"),
        (
            "call.json",
            b'{"segments": [\n{"start": 1, "end": 2, "text": "hi", "speaker": "A"},\n',
            "invalid_json",
            "Line 3",
        ),
    ],
)
async def test_a_fatal_file_lists_its_errors_and_offers_no_import(
    client: AsyncClient, db_session: AsyncSession, world: World, name: str, content: bytes, code: str, line: str
) -> None:
    meeting = await create_meeting(client, world)

    resp = await preview_file(client, world, meeting["number"], name, content)

    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'data-testid="import-fatal"' in html
    error = re.search(rf'data-testid="import-error" data-code="{code}"><span class="sp-import-where">([^<]*)<', html)
    assert error is not None, html
    assert error.group(1) == line
    for control in ("import-submit", "import-confirm-links", "import-confirm-redactions"):
        assert f'data-testid="{control}"' not in html
    assert await stored(db_session, meeting["number"], world) == (0, 0, "none")


async def test_label_markup_is_text_in_the_preview_and_the_mapping_table(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world)
    content = whisperx((INJECTED, "<script>alert(2)</script> is just text."))

    resp = await preview_file(client, world, meeting["number"], "call.json", content)
    assert "<img src=x" not in resp.text
    assert "<script>alert(2)" not in resp.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in resp.text

    done = await import_file(client, world, meeting["number"], "call.json", content)
    assert done.status_code == 204, done.text
    page = await get(client, world, "author", page_url(world, meeting["number"]) + "speakers/")
    assert page.status_code == 200
    assert "<img src=x" not in page.text
    assert "<script>alert(2)" not in page.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in page.text


async def test_pasted_plain_text_is_previewed_and_imported(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world)
    text = "MIM member: The budget table is ready.\nMIM author: Thanks, I will review it today.\r\n"
    url = page_url(world, meeting["number"])

    preview = await post(client, world, "author", url + "import/preview/", {"source": "paste", "content": text})
    assert re.search(r'data-testid="import-passage-count">2<', preview.text), preview.text
    assert 'data-testid="import-format-found">Plain text<' in preview.text

    done = await post(client, world, "author", url + "import/", {"source": "paste", "content": text})
    # Both labels matched a member: nothing left to map, back to the meeting.
    assert done.status_code == 204, done.text
    assert done.headers["hx-redirect"].endswith(url + "?notice=imported")
    assert (await stored(db_session, meeting["number"], world))[0] == 2


async def test_a_missing_file_or_a_bad_offset_is_said(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world)
    url = page_url(world, meeting["number"]) + "import/preview/"

    empty = await post(client, world, "author", url, {"source": "file"})
    assert 'data-testid="import-problem"' in empty.text
    assert "Choose a transcript file first." in empty.text

    offset = await preview_file(client, world, meeting["number"], "c.vtt", GOOD_VTT.encode(), offset="1:75")
    assert "Enter the offset as seconds, m:ss or h:mm:ss." in offset.text


# ---------------------------------------------------------------------------
# Import, replace, append
# ---------------------------------------------------------------------------


async def test_an_import_with_unmapped_labels_opens_the_speaker_screen(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world)

    done = await import_file(client, world, meeting["number"], "call.vtt", GOOD_VTT.encode())

    assert done.status_code == 204, done.text
    target = page_url(world, meeting["number"]) + "speakers/?notice=imported"
    assert done.headers["hx-redirect"].endswith(target)
    page = await get(client, world, "author", target)
    assert 'data-testid="speakers-imported"' in page.text
    assert page.text.count('data-testid="speaker-unmapped"') == 2


async def test_replacing_a_linked_transcript_needs_the_confirmation(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await add_issue(db_session, world, "budget")
    meeting = await create_meeting(client, world)
    number = meeting["number"]
    assert (await import_file(client, world, number, "call.vtt", GOOD_VTT.encode())).status_code == 204
    linked = await link(client, world, "author", number, 1, f"{world.project.key}-1")
    assert linked.status_code == 201, linked.text

    preview = await preview_file(client, world, number, "call.vtt", BROKEN_VTT.encode())
    assert 'data-testid="import-mode"' in preview.text
    assert 'data-testid="import-links-warning"' in preview.text
    assert "disabled" not in _checkbox(preview.text, "links")
    # Removing links is destructive: the danger button, described by the hint that says what to do.
    assert re.search(r'class="sp-btn sp-btn-danger" disabled\s+aria-describedby="sp-import-confirm-hint"', preview.text)
    assert 'data-testid="import-confirm-redactions"' not in preview.text
    assert _submit_disabled(preview.text)
    # Added after it, the links stay: that preview asks nothing and sends no links flag.
    appended = await preview_file(client, world, number, "call.vtt", BROKEN_VTT.encode(), mode="append")
    assert "disabled" in _checkbox(appended.text, "links") and not _submit_disabled(appended.text)

    # Without its confirmation the replace is refused and the report asks again; nothing changed.
    # The other flag does not stand in for it.
    for wrong in ({}, {"force_redactions": "1"}):
        refused = await import_file(client, world, number, "call.vtt", BROKEN_VTT.encode(), mode="replace", **wrong)
        assert refused.status_code == 200, refused.text
        assert 'data-testid="import-confirm-links"' in refused.text
        assert 'role="alert" data-sp-import-when="replace"' in refused.text
    texts = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert [p["text"] for p in texts.json()["items"]][0] == "Shall we start with the delivery dates?"

    forced = await import_file(client, world, number, "call.vtt", BROKEN_VTT.encode(), mode="replace", force_links="1")
    assert forced.status_code == 204, forced.text
    texts = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert [p["text"] for p in texts.json()["items"]][0] == "Shall we start?"


async def test_append_adds_after_the_transcript(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    meeting = await create_meeting(client, world)
    number = meeting["number"]
    assert (await import_file(client, world, number, "call.vtt", GOOD_VTT.encode())).status_code == 204

    preview = await preview_file(client, world, number, "part2.vtt", GOOD_VTT.encode(), mode="append", offset="0:30")
    assert 'value="append" checked' in preview.text
    assert "0:31" in preview.text  # the first passage, shifted by the offset

    done = await import_file(client, world, number, "part2.vtt", GOOD_VTT.encode(), mode="append", offset="0:30")
    assert done.status_code == 204, done.text
    assert (await stored(db_session, number, world))[0] == 6


# ---------------------------------------------------------------------------
# Speaker mapping
# ---------------------------------------------------------------------------


async def _imported(client: AsyncClient, world: World, *segments: tuple[str, str]) -> int:
    meeting = await create_meeting(client, world)
    resp = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{meeting['number']}/transcript/",
        files={"file": ("call.json", whisperx(*segments), "application/json")},
    )
    assert resp.status_code == 201, resp.text
    return int(meeting["number"])


async def _speaker_ids(client: AsyncClient, world: World, number: int) -> dict[str, int]:
    resp = await call(client, world, "author", "GET", f"{world.base}{number}/speakers/")
    return {s["label"]: s["id"] for s in resp.json()["items"]}


def _row(html: str, speaker_id: int) -> str:
    found = re.search(rf'<tr [^>]*id="sp-speaker-{speaker_id}".*?</tr>', html, re.S)
    assert found is not None, html
    return found.group(0)


async def test_mapping_rows_say_who_mapped_them(client: AsyncClient, world: World) -> None:
    number = await _imported(
        client,
        world,
        ("MIM member", "Auto matched."),
        ("Lead engineer", "Mapped by a person."),
        ("Night shift", "Mapped by an agent."),
        ("SPEAKER_03", "Nobody yet."),
    )
    ids = await _speaker_ids(client, world, number)
    url = page_url(world, number)
    person = await post(
        client,
        world,
        "author",
        url + f"speakers/{ids['Lead engineer']}/",
        {"target": f"u:{world.user('participant').id}"},
    )
    assert person.status_code == 200, person.text
    agent = await call(
        client,
        world,
        "agent_for_author",
        "PATCH",
        f"{world.base}{number}/speakers/{ids['Night shift']}/",
        json={"user_id": world.user("manager").id},
    )
    assert agent.status_code == 200, agent.text

    page = await get(client, world, "author", url + "speakers/")
    html = page.text
    assert "Matched automatically" in _row(html, ids["MIM member"])
    assert "Mapped by MIM author" in _row(html, ids["Lead engineer"])
    assert "MIM participant" in _row(html, ids["Lead engineer"])
    assert "Mapped by MIM agent for author on behalf of MIM author" in _row(html, ids["Night shift"])
    unmapped = _row(html, ids["SPEAKER_03"])
    assert "sp-speaker-row-unmapped" in unmapped and 'data-testid="speaker-unmapped"' in unmapped
    assert 'data-testid="speaker-quote">Nobody yet.<' in unmapped
    assert "sp-speaker-row-unmapped" not in _row(html, ids["MIM member"])


async def test_mapping_a_label_shows_the_name_in_the_transcript(client: AsyncClient, world: World) -> None:
    number = await _imported(client, world, ("SPEAKER_00", "We ship on Friday."))
    ids = await _speaker_ids(client, world, number)
    url = page_url(world, number)

    row = await post(
        client, world, "author", url + f"speakers/{ids['SPEAKER_00']}/", {"target": f"u:{world.user('member').id}"}
    )

    assert row.status_code == 200, row.text
    assert row.text.lstrip().startswith("<tr")
    assert 'data-testid="speaker-name">MIM member<' in row.text
    assert 'data-testid="speaker-saved"' in row.text
    page = await get(client, world, "author", url)
    assert re.search(r'data-testid="transcript-speaker">MIM member<', page.text)


async def test_a_new_external_person_is_created_and_mapped_in_one_step(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await _imported(client, world, ("SPEAKER_00", "Our supplier joined late."))
    ids = await _speaker_ids(client, world, number)

    row = await post(
        client,
        world,
        "author",
        page_url(world, number) + f"speakers/{ids['SPEAKER_00']}/",
        {"target": "n:Napat Srisuk"},
    )

    assert 'data-testid="speaker-name">Napat Srisuk<' in row.text
    guest = await db_session.scalar(
        select(ExternalParticipant).where(
            ExternalParticipant.project_id == world.project.id, ExternalParticipant.name == "Napat Srisuk"
        )
    )
    assert guest is not None
    speaker = await db_session.get(Speaker, ids["SPEAKER_00"], populate_existing=True)
    assert speaker is not None and speaker.external_participant_id == guest.id


async def test_a_bad_target_is_an_error_on_the_row(client: AsyncClient, world: World) -> None:
    number = await _imported(client, world, ("SPEAKER_00", "Hello."))
    ids = await _speaker_ids(client, world, number)
    url = page_url(world, number) + f"speakers/{ids['SPEAKER_00']}/"

    for target in ("u:999999999", "bogus"):
        row = await post(client, world, "author", url, {"target": target})
        assert row.status_code == 200
        assert 'data-testid="speaker-error"' in row.text
        assert 'data-testid="speaker-unmapped"' in row.text


async def test_people_suggestions_list_participants_first(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(
        client,
        world,
        participants=[{"user_id": world.user("participant").id}, {"external_name": "MIM guest Somchai"}],
    )
    url = page_url(world, meeting["number"]) + "speakers/people/"

    resp = await client.get(url, params={"q": "MIM"}, cookies=cookies(world.user("author")))

    assert resp.status_code == 200, resp.text
    items = resp.json()
    groups = [item["group"] for item in items]
    assert groups[:2] == ["participant", "participant"]
    assert {items[0]["label"], items[1]["label"]} == {"MIM participant", "MIM guest Somchai"}
    assert "member" in groups
    values = [item["value"] for item in items]
    assert len(values) == len(set(values)), "a participant is not listed again as a member"
    assert f"u:{world.user('agent').id}" not in values, "service accounts are not offered"
    assert items[-1] == {"value": "n:MIM", "label": "MIM", "group": "new"}


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


async def test_viewers_see_no_import_mapping_or_media_controls(client: AsyncClient, world: World) -> None:
    number = await _imported(client, world, ("SPEAKER_00", "Hello."))
    url = page_url(world, number)

    author = await get(client, world, "author", url)
    assert 'data-testid="import-dialog"' in author.text
    assert 'data-testid="media-control"' in author.text
    assert "up to 500 MB" in author.text

    page = await get(client, world, "member", url)
    speakers = await get(client, world, "member", url + "speakers/")
    assert page.status_code == 200 and speakers.status_code == 200
    for html in (page.text, speakers.text):
        for control in ("import-dialog", "transcript-import-open", "media-control", "speaker-form"):
            assert f'data-testid="{control}"' not in html
    assert 'data-testid="speaker-row"' in speakers.text
    ids = await _speaker_ids(client, world, number)
    refused = await post(client, world, "member", url + f"speakers/{ids['SPEAKER_00']}/", {"target": "none"})
    assert refused.status_code == 403
    refused = await preview_file(client, world, number, "call.vtt", GOOD_VTT.encode(), who="member")
    assert refused.status_code == 403


@pytest.mark.parametrize("who", ["member", "manager"])
async def test_every_route_is_404_for_a_non_participant_of_a_restricted_meeting(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    meeting = await create_meeting(
        client,
        world,
        title="Board compensation review",
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
    )
    number = meeting["number"]
    resp = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{number}/transcript/",
        files={"file": ("call.json", whisperx(("Secret label", "Salary bands for next year.")), "application/json")},
    )
    assert resp.status_code == 201, resp.text
    ids = await _speaker_ids(client, world, number)
    url = page_url(world, number)

    answers = [
        await preview_file(client, world, number, "call.vtt", GOOD_VTT.encode(), who=who),
        await import_file(client, world, number, "call.vtt", GOOD_VTT.encode(), who=who),
        await get(client, world, who, url + "speakers/"),
        await get(client, world, who, url + "speakers/people/?q=MIM"),
        await post(client, world, who, url + f"speakers/{ids['Secret label']}/", {"target": "none"}),
    ]
    for answer in answers:
        assert answer.status_code == 404, (answer.request.url, answer.status_code)
        assert "Secret label" not in answer.text
        assert "Salary bands" not in answer.text
        assert "Board compensation" not in answer.text
    # The refused import changed nothing.
    assert (await stored(db_session, number, world))[0] == 1
    participant = await get(client, world, "participant", url + "speakers/")
    assert "Secret label" in participant.text


async def test_a_second_preview_keeps_the_mappings_made(client: AsyncClient, world: World) -> None:
    number = await _imported(client, world, ("SPEAKER_00", "First take."), ("SPEAKER_01", "Second voice."))
    ids = await _speaker_ids(client, world, number)
    url = page_url(world, number)
    await post(
        client, world, "author", url + f"speakers/{ids['SPEAKER_00']}/", {"target": f"u:{world.user('member').id}"}
    )
    await post(client, world, "author", url + f"speakers/{ids['SPEAKER_01']}/", {"target": "none"})

    resp = await preview_file(
        client, world, number, "again.json", whisperx(("SPEAKER_00", "Again."), ("SPEAKER_01", "Again too."))
    )

    rows = re.findall(r'data-testid="import-speaker">(.*?)</tr>', resp.text, re.S)
    assert 'data-testid="import-speaker-match">MIM member<' in rows[0] and "mapped before" in rows[0]
    assert "Nobody (mapped before)" in rows[1]


async def test_a_redacted_transcript_is_said_before_import_in_either_mode(client: AsyncClient, world: World) -> None:
    from tests.integration.test_meeting_transcript_redaction_api import _redact, _session

    meeting = await create_meeting(client, world)
    number = meeting["number"]
    assert (await import_file(client, world, number, "call.vtt", GOOD_VTT.encode())).status_code == 204
    redacted = await _redact(client, world, number, 1, await _session(client, world, "author"))
    assert redacted.status_code == 200, redacted.text
    url = page_url(world, number)

    for mode in ("replace", "append"):
        preview = await admin_post(client, world, url + "import/preview/", GOOD_VTT.encode(), mode=mode)
        # Said up front, with its own checkbox; Import waits for it.
        assert 'data-testid="import-redactions"' in preview.text
        assert 'name="force_redactions" value="1" data-sp-import-confirm' in preview.text
        assert 'data-testid="import-confirm-links"' not in preview.text
        assert 'data-testid="import-redactions-forbidden"' not in preview.text
        assert _submit_disabled(preview.text)

    # The links flag does not confirm the redactions; their own flag does.
    refused = await admin_post(client, world, url + "import/", GOOD_VTT.encode(), mode="append", force_links="1")
    assert refused.status_code == 200, refused.text
    assert 'role="alert" data-testid="import-redactions"' in refused.text
    done = await admin_post(client, world, url + "import/", GOOD_VTT.encode(), mode="append", force_redactions="1")
    assert done.status_code == 204, done.text


async def test_a_manager_is_told_only_an_administrator_imports_over_redactions(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from tests.integration.test_meeting_transcript_redaction_api import _redact, _session

    number = (await create_meeting(client, world))["number"]
    assert (await import_file(client, world, number, "call.vtt", GOOD_VTT.encode())).status_code == 204
    redacted = await _redact(client, world, number, 1, await _session(client, world, "author"))
    assert redacted.status_code == 200, redacted.text
    before = await stored(db_session, number, world)
    await forget_audit_throttle()

    for mode in ("replace", "append"):
        preview = await preview_file(client, world, number, "call.vtt", GOOD_VTT.encode(), mode=mode)
        assert 'data-testid="import-redactions-forbidden"' in preview.text
        assert 'data-testid="import-confirm-redactions"' not in preview.text
        assert 'data-testid="import-submit"' not in preview.text

        # Posting the flags anyway (a hand-made form) is refused too, said in the dialog, and nothing is stored.
        sent = {"mode": mode, "force_links": "1", "force_redactions": "1"}
        refused = await import_file(client, world, number, "call.vtt", GOOD_VTT.encode(), **sent)
        assert refused.status_code == 200, refused.text
        assert 'data-testid="import-redactions-forbidden"' in refused.text
        assert 'data-testid="import-submit"' not in refused.text
        assert await stored(db_session, number, world) == before
    texts = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert [p["text"] for p in texts.json()["items"]][0] == "[redacted]"
    rows = await db_session.scalars(
        select(SecurityAuditLog.details).where(
            SecurityAuditLog.event_type == "meeting_transcript_import_refused",
            SecurityAuditLog.user_id == world.user("author").id,
        )
    )
    assert [d["code"] for d in rows] == ["transcript_redactions_forbidden"]  # one a minute per actor and meeting


async def test_a_redaction_made_after_the_preview_is_said_on_import(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from tests.integration.test_meeting_transcript_redaction_api import _redact, _session

    number = (await create_meeting(client, world))["number"]
    assert (await import_file(client, world, number, "call.vtt", GOOD_VTT.encode())).status_code == 204
    preview = await preview_file(client, world, number, "call.vtt", GOOD_VTT.encode(), mode="append")
    assert 'data-testid="import-submit"' in preview.text
    assert 'data-testid="import-redactions"' not in preview.text
    redacted = await _redact(client, world, number, 2, await _session(client, world, "author"))
    assert redacted.status_code == 200, redacted.text
    before = await stored(db_session, number, world)

    refused = await import_file(client, world, number, "call.vtt", GOOD_VTT.encode(), mode="append")

    assert refused.status_code == 200, refused.text
    assert 'role="alert" data-testid="import-redactions"' in refused.text
    assert 'data-testid="import-redactions-forbidden"' in refused.text
    assert 'data-testid="import-submit"' not in refused.text
    assert await stored(db_session, number, world) == before


async def test_a_linked_and_redacted_transcript_asks_for_both_confirmations(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from tests.integration.test_meeting_transcript_redaction_api import _redact, _session

    await add_issue(db_session, world, "budget")
    number = (await create_meeting(client, world))["number"]
    assert (await import_file(client, world, number, "call.vtt", GOOD_VTT.encode())).status_code == 204
    assert (await link(client, world, "author", number, 1, f"{world.project.key}-1")).status_code == 201
    redacted = await _redact(client, world, number, 3, await _session(client, world, "author"))
    assert redacted.status_code == 200, redacted.text
    url = page_url(world, number)

    preview = await admin_post(client, world, url + "import/preview/", BROKEN_VTT.encode())
    assert 'data-testid="import-confirm-links"' in preview.text
    assert 'data-testid="import-confirm-redactions"' in preview.text
    assert _submit_disabled(preview.text)

    # Neither, or one of the two: refused, and the report marks what is still to confirm.
    for sent, alerts in (
        ({}, ("links", "redactions")),
        ({"force_links": "1"}, ("redactions",)),
        ({"force_redactions": "1"}, ("links",)),
    ):
        refused = await admin_post(client, world, url + "import/", BROKEN_VTT.encode(), **sent)
        assert refused.status_code == 200, refused.text
        assert ('role="alert" data-sp-import-when="replace"' in refused.text) == ("links" in alerts), sent
        assert ('role="alert" data-testid="import-redactions"' in refused.text) == ("redactions" in alerts), sent
    texts = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert [p["text"] for p in texts.json()["items"]][0] == "Shall we start with the delivery dates?"

    both = await admin_post(client, world, url + "import/", BROKEN_VTT.encode(), force_links="1", force_redactions="1")
    assert both.status_code == 204, both.text
    texts = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert [p["text"] for p in texts.json()["items"]][0] == "Shall we start?"


async def test_pasted_text_over_a_mebibyte_is_accepted(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world)
    line = "MIM member: " + "The pallets go out on Wednesday. " * 6 + "\r\n"
    text = line * (1_500_000 // len(line))
    url = page_url(world, meeting["number"]) + "import/preview/"

    preview = await post(client, world, "author", url, {"source": "paste", "content": text})

    assert preview.status_code == 200
    assert 'data-testid="import-format-found">Plain text<' in preview.text, preview.text[:2000]
