"""The meeting web pages: the list, the meeting page with its transcript, the form, links.

The world is :mod:`tests.integration.meeting_world` (prefix ``MPG``):
``author`` manages meetings, ``participant`` and ``member`` only view them,
``issues_only`` is a member without ``view_meetings``, ``outsider`` is no
member. Meetings and transcripts are made through REST, as in production.
Hidden things are checked to be absent from the whole HTML, not only by
status code.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.meeting import Meeting, MeetingLink
from specivo.models.project import EnabledModule
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

RESTRICTED = "Board compensation review"
OPEN = "Weekly planning"
WHEN = re.compile(r'<span class="sp-meeting-when" data-testid="meeting-when">(.*?)</span>\s*</p>', re.S)
ROW_WHEN = re.compile(r'data-testid="meeting-row-when">(.*?)</span>\s*(<span class="sp-meeting-location|</div>)', re.S)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MPG")
    await db_session.execute(
        update(User).where(User.id == w.user("author").id).values(timezone="Asia/Bangkok", language="en")
    )
    await db_session.execute(update(User).where(User.id == w.user("member").id).values(timezone="UTC"))
    await db_session.commit()
    return w


def cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def get(client: AsyncClient, world: World, who: str | None, url: str, **headers: str) -> Response:
    jar = cookies(world.user(who)) if who is not None else {}
    return await client.get(url, cookies=jar, headers=headers, follow_redirects=False)


async def post_form(
    client: AsyncClient, world: World, who: str, url: str, data: Mapping[str, object] | list[tuple[str, str]]
) -> Response:
    user = world.user(who)
    page = await client.get(f"/projects/{world.project.key}/meetings/", cookies=cookies(user))
    csrf = ""
    for key, value in page.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith("csrf_token="):
            csrf = value.split("=", 1)[1].split(";")[0].strip()
    body: dict[str, list[str]] = {"csrf_token": [csrf]}
    for key, value in data.items() if isinstance(data, Mapping) else data:
        body.setdefault(key, []).append(str(value))
    return await client.post(
        url,
        data=body,
        cookies={**cookies(user), "csrf_token": csrf},
        headers={"x-csrf-token": csrf},
        follow_redirects=False,
    )


def list_url(world: World) -> str:
    return f"/projects/{world.project.key}/meetings/"


def page_url(world: World, number: int) -> str:
    return f"/projects/{world.project.key}/meetings/{number}/"


def passage_ids(html: str) -> list[int]:
    return [int(n) for n in re.findall(r'<li id="p(\d+)" class="sp-transcript-passage', html)]


async def import_text(client: AsyncClient, world: World, number: int, content: str) -> None:
    resp = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{number}/transcript/",
        json={"content": content, "filename": "notes.txt"},
    )
    assert resp.status_code == 201, resp.text


def long_transcript(count: int) -> str:
    speakers = ("Alex Kim", "Priya Nair", "Somchai Wong")
    lines = []
    for n in range(count):
        minutes, seconds = divmod(n * 5, 60)
        lines.append(f"[00:{minutes:02d}:{seconds:02d}] {speakers[(n // 3) % 3]}: Line {n + 1} of the review.")
    return "\n".join(lines)


async def restricted_meeting(client: AsyncClient, world: World) -> dict:
    return await create_meeting(
        client,
        world,
        title=RESTRICTED,
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
        starts_at="2026-11-20T10:00:00",
    )


# ---------------------------------------------------------------------------
# Access and visibility
# ---------------------------------------------------------------------------


async def test_list_and_page_by_reader(client: AsyncClient, world: World) -> None:
    open_meeting = await create_meeting(client, world, title=OPEN, starts_at="2026-11-19T10:00:00")
    hidden = await restricted_meeting(client, world)

    member = await get(client, world, "member", list_url(world))
    assert member.status_code == 200, member.text
    assert OPEN in member.text
    assert RESTRICTED not in member.text
    assert f"/meetings/{hidden['number']}/" not in member.text
    assert 'data-testid="sidebar-project-meetings"' in member.text

    participant = await get(client, world, "participant", list_url(world))
    assert RESTRICTED in participant.text and OPEN in participant.text
    # The counts differ between the two readers too.
    assert len(re.findall(r'data-testid="meeting-row"', participant.text)) == 2
    assert len(re.findall(r'data-testid="meeting-row"', member.text)) == 1

    assert (await get(client, world, "participant", page_url(world, hidden["number"]))).status_code == 200
    refused = await get(client, world, "member", page_url(world, hidden["number"]))
    assert refused.status_code == 404
    assert RESTRICTED not in refused.text
    assert (await get(client, world, "member", page_url(world, open_meeting["number"]))).status_code == 200


@pytest.mark.parametrize("who", ["issues_only", "outsider"])
async def test_readers_without_view_meetings_get_404(client: AsyncClient, world: World, who: str) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    for url in (
        list_url(world),
        page_url(world, meeting["number"]),
        page_url(world, meeting["number"]) + "transcript/",
        list_url(world) + "new/",
    ):
        resp = await get(client, world, who, url)
        assert resp.status_code == 404, (url, resp.status_code)
        assert OPEN not in resp.text


async def test_anonymous_visitors_go_to_login(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    for url in (list_url(world), page_url(world, meeting["number"])):
        resp = await get(client, world, None, url)
        assert resp.status_code in (302, 303)
        assert "/login" in resp.headers["location"]


async def test_module_off_is_404_even_for_an_administrator(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    from sqlalchemy import delete

    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "meetings")
    )
    await db_session.commit()
    for url in (list_url(world), page_url(world, meeting["number"])):
        resp = await get(client, world, "admin", url)
        assert resp.status_code == 404
        assert OPEN not in resp.text


async def test_viewers_see_no_write_controls(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    viewer_list = await get(client, world, "member", list_url(world))
    assert 'data-testid="meeting-new"' not in viewer_list.text
    viewer_page = await get(client, world, "member", page_url(world, meeting["number"]) + "?tab=links")
    assert 'data-testid="meeting-edit"' not in viewer_page.text
    assert 'data-testid="meeting-link-form"' not in viewer_page.text

    author_list = await get(client, world, "author", list_url(world))
    assert 'data-testid="meeting-new"' in author_list.text
    author_page = await get(client, world, "author", page_url(world, meeting["number"]) + "?tab=links")
    assert 'data-testid="meeting-edit"' in author_page.text
    assert 'data-testid="meeting-link-form"' in author_page.text

    assert (await get(client, world, "member", list_url(world) + "new/")).status_code == 403
    assert (await get(client, world, "member", page_url(world, meeting["number"]) + "edit/")).status_code == 403
    refused = await post_form(client, world, "member", page_url(world, meeting["number"]) + "links/", {"target": "X-1"})
    assert refused.status_code == 403


# ---------------------------------------------------------------------------
# Time zones
# ---------------------------------------------------------------------------


async def test_ten_in_bangkok_reads_in_each_readers_zone(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(
        client, world, title=OPEN, starts_at="2026-12-03T10:00:00", ends_at="2026-12-03T11:00:00"
    )
    bangkok = await get(client, world, "author", page_url(world, meeting["number"]))
    when = re.search(
        r'<span class="sp-meeting-when" data-testid="meeting-when">(.*?)</span>\s*</p>', bangkok.text, re.S
    )
    assert when, bangkok.text
    assert ">10:00&ndash;11:00<" in when.group(1) or ">10:00–11:00<" in when.group(1)
    assert "Asia/Bangkok" in when.group(1)
    assert 'data-testid="meeting-planned"' not in when.group(1)

    utc = await get(client, world, "member", page_url(world, meeting["number"]))
    when = WHEN.search(utc.text)
    assert when, utc.text
    assert re.search(r">03:00(&ndash;|–)04:00<", when.group(1))
    assert "UTC" in when.group(1)
    planned = re.search(r'data-testid="meeting-planned">(.*?)</span>', when.group(1), re.S)
    assert planned and "10:00" in planned.group(1) and "Asia/Bangkok" in planned.group(1)

    # The list says the same.
    listed = await get(client, world, "member", list_url(world))
    row = re.search(
        r'data-testid="meeting-row-when">(.*?)</span>\s*(<span class="sp-meeting-location|</div>)', listed.text, re.S
    )
    assert row and "03:00" in row.group(1)
    assert "(10:00–11:00 Asia/Bangkok)" in row.group(1)


# ---------------------------------------------------------------------------
# The transcript
# ---------------------------------------------------------------------------


async def test_markup_in_passages_is_shown_literally(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    await import_text(
        client,
        world,
        meeting["number"],
        "[00:00:01] Alex Kim: <b>bold</b> and <script>alert(1)</script>\n"
        "[00:00:05] Priya Nair: See [the plan](https://example.com/plan) and **this**\n"
        '[00:00:09] <img src=x onerror="alert(2)">: hello\n',
    )
    resp = await get(client, world, "member", page_url(world, meeting["number"]))
    html = resp.text
    assert resp.status_code == 200, html
    assert "&lt;b&gt;bold&lt;/b&gt;" in html
    assert "<b>bold</b>" not in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "[the plan](https://example.com/plan) and **this**" in html
    assert 'href="https://example.com/plan"' not in html
    assert "<strong>this</strong>" not in html
    assert '<img src=x onerror="alert(2)">' not in html
    assert "onerror=&#34;alert(2)&#34;" in html or "onerror=&quot;alert(2)&quot;" in html


async def test_transcript_pages_of_200_through_the_partial(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    await import_text(client, world, meeting["number"], long_transcript(450))
    url = page_url(world, meeting["number"])

    first = await get(client, world, "member", url)
    assert passage_ids(first.text) == list(range(1, 201))
    assert "450 passages." in first.text
    assert re.search(r'data-sp-transcript-more data-url="[^"]*/transcript/\?page=2"', first.text)

    second = await get(client, world, "member", url + "transcript/?page=2", **{"HX-Request": "true"})
    assert second.status_code == 200
    assert passage_ids(second.text) == list(range(201, 401))
    assert "page=3" in second.text
    assert "<html" not in second.text

    last = await get(client, world, "member", url + "transcript/?page=3")
    assert passage_ids(last.text) == list(range(401, 451))
    assert "data-sp-transcript-more" not in last.text


async def test_a_turn_split_by_a_page_does_not_repeat_the_speaker(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    await import_text(client, world, meeting["number"], long_transcript(450))
    # Passages 199-201 are one turn (three lines per speaker): 201 opens the second page, 202 starts a new turn.
    second = await get(client, world, "member", page_url(world, meeting["number"]) + "transcript/?page=2")
    first_item = re.search(r'<li id="p201" class="([^"]+)"', second.text)
    assert first_item and "sp-transcript-turn" not in first_item.group(1)
    assert re.search(r'<li id="p202" class="[^"]*sp-transcript-turn', second.text)
    assert re.search(r'<li id="p203" class="[^"]*sp-transcript-turn', second.text) is None


async def test_a_deep_link_beyond_the_first_page_loads_through_it(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    await import_text(client, world, meeting["number"], long_transcript(1000))
    url = page_url(world, meeting["number"])
    # What transcript.js asks for on #p640: the rest of the transcript up to the end of 640's page.
    resp = await get(client, world, "member", url + "transcript/?page=2&through=640")
    ids = passage_ids(resp.text)
    assert ids == list(range(201, 801))
    assert 'id="p640"' in resp.text
    assert "page=5" in resp.text
    # A passage that does not exist is ignored: one page.
    resp = await get(client, world, "member", url + "transcript/?page=2&through=5000")
    assert passage_ids(resp.text) == list(range(201, 401))


async def test_the_partial_refuses_readers_who_may_not_open_the_meeting(client: AsyncClient, world: World) -> None:
    hidden = await restricted_meeting(client, world)
    await import_text(client, world, hidden["number"], "[00:00:01] Chanida Boonmee: The budget is final.\n")
    url = page_url(world, hidden["number"]) + "transcript/"
    refused = await get(client, world, "member", url)
    assert refused.status_code == 404
    assert "The budget is final" not in refused.text
    allowed = await get(client, world, "participant", url)
    assert "The budget is final" in allowed.text


async def test_search_lists_the_matches(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    await import_text(client, world, meeting["number"], long_transcript(30))
    url = page_url(world, meeting["number"])
    resp = await get(client, world, "member", url + "?q=Line+2")
    ids = passage_ids(resp.text)
    assert ids == [2, *range(20, 30)]
    assert "11 passages contain" in resp.text
    assert 'data-sp-transcript-context="20"' in resp.text
    partial = await get(client, world, "member", url + "transcript/?q=Line+3")
    assert passage_ids(partial.text) == [3, 30]


async def test_times_seek_with_the_media_offset(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN, media_offset_ms=1500)
    await import_text(client, world, meeting["number"], "[00:01:05] Alex Kim: Start.\n[00:01:10] Alex Kim: More.\n")
    html = (await get(client, world, "member", page_url(world, meeting["number"]))).text
    first = re.search(r'<li id="p1".*?</li>', html, re.S)
    assert first
    assert 'data-seek="66.500"' in first.group(0)
    assert ">1:05<" in first.group(0)
    # The second passage is the same speaker's turn: the name is kept for screen readers only.
    second = re.search(r'<li id="p2".*?</li>', html, re.S)
    assert second and "sp-transcript-speaker sp-visually-hidden" in second.group(0)
    # No recording: no player, so no play buttons, no key of the playback marks and no row hint.
    assert 'data-testid="meeting-player"' not in html
    assert "sp-transcript-play" not in html
    assert 'data-testid="player-key"' not in html
    assert "data-sp-playable" not in html
    assert 'aria-label="Passage at 1:05"' in first.group(0)


async def test_states_without_transcript_and_cancelled(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world, title=OPEN, status="cancelled")
    html = (await get(client, world, "member", page_url(world, meeting["number"]))).text
    assert 'data-testid="transcript-empty"' in html
    assert "does not record or transcribe" in html
    assert 'data-testid="meeting-cancelled"' in html
    assert 'data-status="cancelled"' in html
    hidden = await restricted_meeting(client, world)
    html = (await get(client, world, "participant", page_url(world, hidden["number"]))).text
    assert 'data-testid="meeting-restricted"' in html


async def test_history_tab_lists_the_import(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    await import_text(client, world, meeting["number"], "[00:00:01] Alex Kim: Hello.\n")
    html = (await get(client, world, "member", page_url(world, meeting["number"]) + "?tab=history")).text
    assert 'data-testid="meeting-history"' in html
    assert "Imported the transcript" in html


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------


def form_data(**overrides: str) -> list[tuple[str, str]]:
    data = {
        "title": "Quarterly review",
        "date": "2026-12-10",
        "start_time": "10:00",
        "end_time": "11:30",
        "timezone": "Asia/Bangkok",
        "location": "Room 4",
        "visibility": "project",
        "agenda": "1. Numbers\n2. Plans",
        **overrides,
    }
    return list(data.items())


async def test_create_from_the_form(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    body = [
        *form_data(),
        ("participant", f"u:attendee:{world.user('member').id}"),
        ("participant_label", "Member"),
        ("participant", "n:attendee:Napat Srisuk"),
        ("participant_label", "Napat Srisuk"),
    ]
    resp = await post_form(client, world, "author", list_url(world) + "new/", body)
    assert resp.status_code == 303, resp.text
    number = int(re.search(r"/meetings/(\d+)/", resp.headers["location"]).group(1))  # type: ignore[union-attr]
    meeting = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting is not None and meeting.title == "Quarterly review" and meeting.timezone == "Asia/Bangkok"
    assert meeting.starts_at.isoformat().startswith("2026-12-10T03:00")
    html = (await get(client, world, "author", page_url(world, number))).text
    assert "Napat Srisuk" in html and "Room 4" in html


async def test_form_errors_keep_the_values(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    body = [
        *form_data(start_time="25:99", location="Room <9>"),
        ("participant", "n:attendee:Napat Srisuk"),
        ("participant_label", "Napat Srisuk"),
    ]
    resp = await post_form(client, world, "author", list_url(world) + "new/", body)
    assert resp.status_code == 422
    assert 'value="Quarterly review"' in resp.text
    assert 'value="Room &lt;9&gt;"' in resp.text
    assert 'value="n:attendee:Napat Srisuk"' in resp.text
    assert 'data-testid="meeting-error-start_time"' in resp.text
    assert "1. Numbers\n2. Plans" in resp.text

    resp = await post_form(client, world, "author", list_url(world) + "new/", form_data(end_time="9 am"))
    assert resp.status_code == 422
    assert 'data-testid="meeting-error-end_time"' in resp.text
    assert 'value="9 am"' in resp.text

    resp = await post_form(client, world, "author", list_url(world) + "new/", form_data(sprint_id="99999999999"))
    assert resp.status_code == 422
    assert 'data-testid="meeting-error-sprint_id"' in resp.text

    resp = await post_form(client, world, "author", list_url(world) + "new/", form_data(timezone="Mars/Olympus"))
    assert resp.status_code == 422
    assert 'data-testid="meeting-error-timezone"' in resp.text
    # Nothing was created, not even the guest.
    count = await db_session.scalar(select(Meeting.id).where(Meeting.project_id == world.project.id).limit(1))
    assert count is None


async def test_edit_from_the_form_and_a_stale_version(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    url = page_url(world, meeting["number"]) + "edit/"
    form = await get(client, world, "author", url)
    assert form.status_code == 200
    assert 'value="10:00"' in form.text and 'value="Asia/Bangkok"' in form.text
    resp = await post_form(
        client,
        world,
        "author",
        url,
        [*form_data(title="Weekly planning, moved", status="held"), ("lock_version", str(meeting["lock_version"]))],
    )
    assert resp.status_code == 303, resp.text
    stored = await db_session.scalar(select(Meeting).where(Meeting.id == meeting["id"]))
    await db_session.refresh(stored)
    assert stored is not None and stored.title == "Weekly planning, moved" and stored.status == "held"

    stale = await post_form(
        client, world, "author", url, [*form_data(title="Lost edit"), ("lock_version", str(meeting["lock_version"]))]
    )
    assert stale.status_code == 422
    assert "changed by someone else" in stale.text
    assert 'value="Lost edit"' in stale.text


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


async def test_attach_and_detach_an_issue(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    issue = await add_issue(db_session, world, "Budget")
    url = page_url(world, meeting["number"])
    resp = await post_form(
        client, world, "author", url + "links/", {"target": f"{world.project.key}-{issue.sequence_number}"}
    )
    assert resp.status_code == 303, resp.text
    html = (await get(client, world, "member", url + "?tab=links")).text
    assert "Budget subject" in html
    assert "Detach" not in html

    bad = await post_form(client, world, "author", url + "links/", {"target": f"{world.project.key}-999"})
    assert bad.status_code == 422
    assert 'data-testid="meeting-link-error"' in bad.text
    assert f'value="{world.project.key}-999"' in bad.text

    link = await db_session.scalar(select(MeetingLink).where(MeetingLink.meeting_id == meeting["id"]))
    assert link is not None
    resp = await post_form(client, world, "author", url + f"links/{link.id}/delete/", {})
    assert resp.status_code == 303
    html = (await get(client, world, "member", url + "?tab=links")).text
    assert "Budget subject" not in html


async def test_an_end_before_the_start_is_on_the_next_day(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    resp = await post_form(
        client, world, "author", list_url(world) + "new/", form_data(start_time="23:30", end_time="00:30")
    )
    assert resp.status_code == 303, resp.text
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == world.project.id))
    assert meeting is not None and meeting.ends_at is not None
    assert (meeting.ends_at - meeting.starts_at).total_seconds() == 3600
    form = await get(client, world, "author", page_url(world, meeting.number) + "edit/")
    assert 'value="23:30"' in form.text and 'value="00:30"' in form.text


async def test_a_refused_edit_after_a_flush_comes_back_as_the_form(client: AsyncClient, world: World) -> None:
    # Restricting the meeting flushes its roster before the service refuses the end (before the start).
    meeting = await create_meeting(client, world, title=OPEN)
    url = page_url(world, meeting["number"]) + "edit/"
    body = [
        *form_data(
            title="Restricted now",
            visibility="participants",
            start_time="10:00",
            end_time="09:00",
            end_date="2026-12-10",
        ),
        ("participant", f"u:attendee:{world.user('member').id}"),
        ("participant_label", "Member"),
        ("lock_version", str(meeting["lock_version"])),
    ]
    resp = await post_form(client, world, "author", url, body)
    assert resp.status_code == 422, resp.text
    assert 'value="Restricted now"' in resp.text and 'data-testid="meeting-error-end_time"' in resp.text
    page = await get(client, world, "member", page_url(world, meeting["number"]))
    assert page.status_code == 200 and OPEN in page.text


async def test_attaching_what_the_reader_may_not_see_is_a_form_error(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world, title=OPEN)
    url = page_url(world, meeting["number"])
    resp = await post_form(client, world, "author", url + "links/", {"target": "NOPE-1"})
    assert resp.status_code == 422
    assert 'data-testid="meeting-link-error"' in resp.text
    # A link id out of range is a 404, not a server error.
    huge = await post_form(client, world, "author", url + "links/99999999999/delete/", {})
    assert huge.status_code in (404, 422)
    partial = await get(client, world, "member", url + "transcript/?through=99999999999")
    assert partial.status_code == 422
