"""A Specivo Speech transcript in the import dialog of a meeting (web routes).

The world is :mod:`tests.integration.meeting_world` (prefix ``MSJ``); the
helpers that post the dialog as a browser does come from
:mod:`tests.integration.test_meeting_import_pages`. The fixture is the one
the parser's unit tests check against the published JSON Schema.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.meeting_world import World, build_world, call, create_meeting
from tests.integration.test_meeting_import_pages import import_file, page_url, preview_file, stored
from tests.integration.test_meeting_pages import get

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SAMPLE = (Path(__file__).resolve().parents[1] / "fixtures" / "transcripts" / "speech_transcript.json").read_bytes()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSJ")


def _group(html: str, code: str) -> list[str]:
    """The lines listed under the warning group *code* of the preview."""
    group = re.search(rf'data-testid="import-warning" data-code="{code}">(.*?</li>)\s*</ul>', html, re.S)
    assert group is not None, html
    return re.findall(r'data-testid="import-warning-line">([^<]*)</span> ([^<]*)</li>', group.group(1))


async def test_preview_shows_speakers_service_warnings_and_models(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world)

    resp = await preview_file(client, world, meeting["number"], "transcript.json", SAMPLE)

    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'data-testid="import-format-found">Specivo Speech JSON<' in html
    assert re.search(r'data-testid="import-passage-count">4<', html)
    assert re.findall(r'data-testid="import-speaker-label">([^<]*)<', html) == ["Speaker 1", "Speaker 2"]
    # The models inform; only the service's warning counts as one.
    assert re.search(r'data-testid="import-warning-count">1<', html)
    warning = _group(html, "speech_warning")
    assert warning == [
        (
            "$.warnings[0]",
            "word_timings_unavailable (alignment, th, segments: 1): "
            "No alignment model is installed for th; these segments have no word timings.",
        )
    ]
    models = dict(_group(html, "speech_model"))
    assert models["$.stages[2]"] == "recognition: th whisper-th-large-v3-combined, en whisper-large-v3 (local, cuda)"
    assert "Warnings of the speech service" in html
    assert "Models the speech service used" in html
    assert "สวัสดีครับ เริ่มประชุมกันเลยนะครับ" in html
    assert 'data-testid="import-submit"' in html
    assert await stored(db_session, meeting["number"], world) == (0, 0, "none")


async def test_import_stores_the_labels_and_exact_times(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world)

    done = await import_file(client, world, meeting["number"], "transcript.json", SAMPLE)

    assert done.status_code == 204, done.text
    assert await stored(db_session, meeting["number"], world) == (4, 2, "imported")
    passages = await call(client, world, "author", "GET", f"{world.base}{meeting['number']}/passages/")
    rows = [(p["speaker"], p["start_ms"], p["end_ms"]) for p in passages.json()["items"]]
    assert rows == [
        ("Speaker 1", 1200, 5840),
        ("Speaker 2", 6310, 9900),
        ("Speaker 1", 10400, 14400),
        ("Speaker 2", 15000, 16920),
    ]


async def test_version_two_cannot_be_imported(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    meeting = await create_meeting(client, world)
    document = {**json.loads(SAMPLE), "version": 2}

    resp = await preview_file(client, world, meeting["number"], "transcript.json", json.dumps(document).encode())

    html = resp.text
    assert 'data-testid="import-fatal"' in html
    error = re.search(
        r'data-testid="import-error" data-code="unsupported_version"><span class="sp-import-where">([^<]*)<', html
    )
    assert error is not None, html
    assert error.group(1) == "$.version"
    assert "Unsupported format version" in html
    assert 'data-testid="import-submit"' not in html
    assert await stored(db_session, meeting["number"], world) == (0, 0, "none")


async def test_the_format_can_be_chosen_in_the_dialog(client: AsyncClient, world: World) -> None:
    meeting = await create_meeting(client, world)

    resp = await preview_file(client, world, meeting["number"], "transcript.txt", SAMPLE, format="speech-transcript")

    assert resp.status_code == 200, resp.text
    assert 'data-testid="import-format-found">Specivo Speech JSON<' in resp.text
    page = await get(client, world, "author", page_url(world, meeting["number"]))
    assert '<option value="speech-transcript">Specivo Speech JSON</option>' in page.text


def _with_unlisted_speaker() -> bytes:
    """The sample with its first and third segments naming a speaker id its list lacks."""
    document = json.loads(SAMPLE)
    document["segments"][0]["speaker"] = "S9"
    document["segments"][2]["speaker"] = "S9"
    return json.dumps(document, ensure_ascii=False).encode()


async def test_an_unlisted_speaker_is_a_warning_then_a_label_to_map(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    meeting = await create_meeting(client, world)

    resp = await preview_file(client, world, meeting["number"], "transcript.json", _with_unlisted_speaker())

    html = resp.text
    assert _group(html, "unlisted_speaker") == [
        (
            "$.segments[0].speaker",
            "The speaker id &#34;S9&#34; is not in &#34;speakers&#34;: "
            "2 segments show as &#34;Speaker S9&#34;; map that label after the import.",
        )
    ]
    assert "Speakers missing from the speaker list" in html
    assert re.findall(r'data-testid="import-speaker-label">([^<]*)<', html) == ["Speaker S9", "Speaker 2"]
    assert 'data-testid="import-submit"' in html

    done = await import_file(client, world, meeting["number"], "transcript.json", _with_unlisted_speaker())

    assert done.status_code == 204, done.text
    assert await stored(db_session, meeting["number"], world) == (4, 2, "imported")
    target = page_url(world, meeting["number"]) + "speakers/?notice=imported"
    assert done.headers["hx-redirect"].endswith(target)
    page = await get(client, world, "author", target)
    assert page.text.count('data-testid="speaker-unmapped"') == 2
    assert re.findall(r'<span class="sp-speaker-label-text">([^<]*)</span>', page.text) == ["Speaker S9", "Speaker 2"]
