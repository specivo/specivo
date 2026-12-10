"""Transcript review on the meeting page: review controls by permission, redrawn passages, the History tab.

The world is :mod:`tests.integration.meeting_world` (prefix ``MRP``):
``author`` manages meetings, ``member`` only views them, ``agent_for_author``
is an agent acting for the author. Changes are made through the REST
routes, as the page's script makes them; the pages are read as a browser
reads them (session cookie). Absent controls are checked in the whole HTML.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Good morning."),
    ("Priya Nair", "We ship on Friday."),
    ("Alex Kim", "Tests first."),
)
REVIEW_CONTROLS = (
    "data-sp-review-toggle",
    "data-sp-review-config",
    "data-sp-review-tools",
    "data-sp-review-editor",
    'data-testid="meeting-verify"',
    "data-lock=",
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MRP")


def cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def page(client: AsyncClient, world: World, who: str, url: str) -> Response:
    return await client.get(url, cookies=cookies(world.user(who)), follow_redirects=False)


async def session_call(
    client: AsyncClient, world: World, who: str, method: str, path: str, **kwargs: object
) -> Response:
    """A REST call as the page's script makes it: the session cookie and the CSRF token."""
    user = world.user(who)
    first = await client.get(f"/projects/{world.project.key}/meetings/", cookies=cookies(user))
    csrf = first.cookies.get("csrf_token") or ""
    return await client.request(  # type: ignore[arg-type]
        method,
        path,
        cookies={**cookies(user), "csrf_token": csrf},
        headers={"x-csrf-token": csrf},
        **kwargs,
    )


def _vtt() -> bytes:
    body = "WEBVTT\n\n" + "".join(
        f"00:00:{i * 4:02d}.000 --> 00:00:{i * 4 + 4:02d}.000\n<v {speaker}>{text}</v>\n\n"
        for i, (speaker, text) in enumerate(CUES)
    )
    return body.encode()


async def meeting_with_transcript(client: AsyncClient, world: World) -> int:
    number = int((await create_meeting(client, world, title="Release review"))["number"])
    files = {"file": ("call.vtt", _vtt(), "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    return number


def page_url(world: World, number: int) -> str:
    return f"/projects/{world.project.key}/meetings/{number}/"


async def lock_of(client: AsyncClient, world: World, number: int, passage: int) -> int:
    resp = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    return next(p["lock_version"] for p in resp.json()["items"] if p["number"] == passage)


# ---------------------------------------------------------------------------
# Who gets the review controls
# ---------------------------------------------------------------------------


async def test_a_viewer_has_no_review_controls_and_the_routes_refuse_them(client: AsyncClient, world: World) -> None:
    number = await meeting_with_transcript(client, world)
    viewer = (await page(client, world, "member", page_url(world, number))).text
    assert 'data-testid="transcript-passage"' in viewer
    for control in REVIEW_CONTROLS:
        assert control not in viewer, control
    partial = (await page(client, world, "member", page_url(world, number) + "transcript/?numbers=1,2")).text
    assert "data-sp-review-tools" not in partial and "data-lock=" not in partial

    author = (await page(client, world, "author", page_url(world, number))).text
    for control in REVIEW_CONTROLS:
        assert control in author, control

    lock = await lock_of(client, world, number, 1)
    base = f"{world.base}{number}/"
    refusals = [
        await session_call(
            client, world, "member", "PATCH", base + "passages/1/", json={"text": "X.", "lock_version": lock}
        ),
        await session_call(client, world, "member", "POST", base + "passages/1/split/", json={"at": 4}),
        await session_call(client, world, "member", "POST", base + "passages/1/merge/", json={}),
        await session_call(client, world, "member", "DELETE", base + "passages/1/"),
        await session_call(client, world, "member", "POST", base + "verify/"),
    ]
    assert [r.status_code for r in refusals] == [403] * 5
    texts = [p["text"] for p in (await call(client, world, "author", "GET", base + "passages/")).json()["items"]]
    assert texts == [text for _speaker, text in CUES]


async def test_the_author_saves_through_the_session_with_csrf(client: AsyncClient, world: World) -> None:
    number = await meeting_with_transcript(client, world)
    lock = await lock_of(client, world, number, 2)
    resp = await session_call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{number}/passages/2/",
        json={"text": "We ship on Monday.", "lock_version": lock},
    )
    assert resp.status_code == 200, resp.text
    html = (await page(client, world, "author", page_url(world, number))).text
    assert "We ship on Monday." in html and "We ship on Friday." not in html


# ---------------------------------------------------------------------------
# Redrawing passages
# ---------------------------------------------------------------------------


async def test_the_partial_redraws_given_passages_only(client: AsyncClient, world: World) -> None:
    number = await meeting_with_transcript(client, world)
    html = (await page(client, world, "author", page_url(world, number) + "transcript/?numbers=3,1,99")).text
    assert re.findall(r'<li id="p(\d+)"', html) == ["1", "3"]
    assert "data-sp-transcript-summary" not in html and "data-sp-transcript-more" not in html
    assert 'data-start-ms="8000"' in html and 'data-end-ms="12000"' in html and 'data-seek-end="12.000"' in html
    for bad in ("abc", "1,-2", "\u00b2", ",".join(str(n) for n in range(1, 30))):
        resp = await page(client, world, "author", page_url(world, number) + f"transcript/?numbers={bad}")
        assert resp.status_code == 422, bad


async def test_the_partial_refuses_a_meeting_the_reader_may_not_open(client: AsyncClient, world: World) -> None:
    hidden = await create_meeting(
        client,
        world,
        title="Board review",
        visibility="participants",
        participants=[{"user_id": world.user("author").id}],
    )
    files = {"file": ("call.vtt", _vtt(), "text/vtt")}
    await call(client, world, "author", "POST", f"{world.base}{hidden['number']}/transcript/", files=files)
    resp = await page(client, world, "member", page_url(world, hidden["number"]) + "transcript/?numbers=1")
    assert resp.status_code == 404
    assert "Good morning" not in resp.text


# ---------------------------------------------------------------------------
# The History tab
# ---------------------------------------------------------------------------


async def test_history_names_the_agent_and_the_person_it_acted_for_with_a_diff(
    client: AsyncClient, world: World
) -> None:
    number = await meeting_with_transcript(client, world)
    lock = await lock_of(client, world, number, 2)
    resp = await call(
        client,
        world,
        "agent_for_author",
        "PATCH",
        f"{world.base}{number}/passages/2/",
        json={"text": "We ship on <b>Monday</b>.", "lock_version": lock},
    )
    assert resp.status_code == 200, resp.text
    html = (await page(client, world, "member", page_url(world, number) + "?tab=history")).text
    rows = re.findall(r'<li class="sp-meeting-history-item" data-testid="history-row" data-action="(\w+)"', html)
    assert rows == ["edit_text", "import"]
    edit = html[html.index('data-action="edit_text"') : html.index('data-action="import"')]
    assert "MRP agent for author" in edit
    assert re.search(r'data-testid="history-for">\s*for MRP author', edit)
    assert re.search(r'<del class="sp-history-del">.*?Friday</del>', edit, re.S)
    assert re.search(r'<ins class="sp-history-ins">.*?&lt;b&gt;Monday&lt;/b&gt;</ins>', edit, re.S)
    assert "<b>Monday" not in html


async def test_history_filters_by_passage_and_shows_splits_and_speakers(client: AsyncClient, world: World) -> None:
    number = await meeting_with_transcript(client, world)
    base = f"{world.base}{number}/"
    split = await call(client, world, "author", "POST", base + "passages/2/split/", json={"at": 8})
    assert split.status_code == 200, split.text
    new_number = split.json()["passages"][1]["number"]
    speaker = await call(
        client,
        world,
        "author",
        "PATCH",
        base + "passages/3/",
        json={"speaker": "Somchai Wong", "lock_version": await lock_of(client, world, number, 3)},
    )
    assert speaker.status_code == 200, speaker.text

    html = (await page(client, world, "member", page_url(world, number) + "?tab=history&passage=2")).text
    assert "Changes to passage 2" in html
    actions = re.findall(r'data-testid="history-row" data-action="(\w+)"', html)
    assert "split" in actions and "change_speaker" not in actions
    assert f"into #2 and #{new_number}" in html
    assert 'data-testid="history-all"' in html

    everything = (await page(client, world, "member", page_url(world, number) + "?tab=history")).text
    assert re.search(
        r'Alex Kim <span aria-hidden="true">→</span><span class="sp-visually-hidden">changed to</span> Somchai Wong',
        everything,
    )
    assert (await page(client, world, "member", page_url(world, number) + "?tab=history&passage=0")).status_code == 422
    empty = (await page(client, world, "member", page_url(world, number) + "?tab=history&passage=500")).text
    assert "No changes to this passage." in empty


async def test_the_header_shows_who_verified_and_the_buttons_follow_the_status(
    client: AsyncClient, world: World
) -> None:
    number = await meeting_with_transcript(client, world)
    html = (await page(client, world, "author", page_url(world, number))).text
    assert re.search(r'data-testid="meeting-verify">', html)
    assert re.search(r'data-testid="meeting-unverify" hidden>', html)
    verified = await session_call(client, world, "author", "POST", f"{world.base}{number}/verify/")
    assert verified.status_code == 200, verified.text
    html = (await page(client, world, "author", page_url(world, number))).text
    assert "Verified by MRP author on" in html
    assert re.search(r'data-testid="meeting-verify" hidden>', html)
