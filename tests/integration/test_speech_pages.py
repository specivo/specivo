"""The speech service pages by role: the admin page, the project setting, the meeting panel.

- **Admin page** (``/admin/integrations/speech/``): global administrators
  only. The key field never renders the stored key; a save goes through the
  connection service (its URL rules and check); the job list shows no
  transcript text, and of a restricted meeting the ref only, unless the
  administrator takes part in it.
- **Project settings**: the Meetings tab with the speech section shows only
  while the instance connection is on, with the service's processing policy
  next to "Allow remote vendors".
- **Meeting panel**: readers see the status, people who manage meetings get
  Transcribe and Convert, or the refusal's message next to the action; a
  restricted meeting asks for a confirmation naming the host; the status part
  polls while a job is open and stops (``HX-Trigger``) when it ends; a waiting
  transcript offers "Review and import"; "How was this transcript made"
  shows the job's provenance, and its models to people who manage meetings
  (the rules by role: ``test_meeting_speech_visibility``).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient, Headers, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.speech_connection import SpeechConnection
from specivo.models.speech_job import SpeechJob
from specivo.services.speech import meeting_jobs
from specivo.web.speech_view import refusal_message
from tests.fixtures.speech_service import BASE_URL, VALID_KEY, FakeSpeechService
from tests.fixtures.speech_service import fake_speech as fake_speech  # the fixture, re-exported for pytest
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, build_world, create_meeting
from tests.integration.speech_jobs_world import (
    connect,
    ended,
    jobs_of,
    meeting_with_recording,
    opt_in,
    sends,
    sent_job,
    settle,
    take,
    upload_dir,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]
__all__ = ["fake_speech", "sends", "upload_dir"]

ADMIN_PAGE = "/admin/integrations/speech/"
HTMX = {"HX-Request": "true"}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "SPG")


def _meeting_page(world: World, number: int) -> str:
    return f"/projects/{world.project.key}/meetings/{number}/"


async def _get(client: AsyncClient, world: World, who: str, path: str, **headers: str) -> tuple[int, str, Headers]:
    auth = await browser_headers(client, world.user(who).login)
    resp = await client.get(path, headers={**auth, **headers})
    return resp.status_code, resp.text, resp.headers


async def _post(
    client: AsyncClient, world: World, who: str, path: str, data: dict[str, str], *, htmx: bool = True
) -> Response:
    auth = await browser_headers(client, world.user(who).login)
    return await client.post(path, data=data, headers={**auth, **(HTMX if htmx else {})})


# ---------------------------------------------------------------------------
# Admin page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["manager", "author", "member"])
async def test_only_global_administrators_open_the_admin_page(client: AsyncClient, world: World, who: str) -> None:
    status, _body, _ = await _get(client, world, who, ADMIN_PAGE)
    assert status == 403
    resp = await _post(client, world, who, ADMIN_PAGE, {"base_url": BASE_URL, "api_key": VALID_KEY}, htmx=False)
    assert resp.status_code == 403


async def test_the_admin_saves_the_connection_and_the_key_is_never_rendered(
    client: AsyncClient, db_session: AsyncSession, world: World, fake_speech: FakeSpeechService
) -> None:
    status, body, _ = await _get(client, world, "admin", ADMIN_PAGE)
    assert status == 200 and 'data-testid="speech-admin-form"' in body and "Not set up" in body

    resp = await _post(
        client,
        world,
        "admin",
        ADMIN_PAGE,
        {"base_url": BASE_URL, "api_key": VALID_KEY, "receiver_mode": "poll", "enabled": "1"},
        htmx=False,
    )
    assert resp.status_code == 303, resp.text
    row = await db_session.scalar(select(SpeechConnection).execution_options(populate_existing=True))
    assert row is not None and row.enabled and row.api_key_encrypted is not None

    status, body, _ = await _get(client, world, "admin", ADMIN_PAGE + "?notice=saved")
    assert status == 200
    assert VALID_KEY not in body
    assert "A key is stored" in body and 'name="api_key" value=""' in body
    assert 'data-testid="speech-admin-processing"' in body and "on its own hardware only" in body
    assert "Connection saved." in body


async def test_a_refused_save_shows_the_message_next_to_the_field_and_keeps_nothing(
    client: AsyncClient, db_session: AsyncSession, world: World, fake_speech: FakeSpeechService
) -> None:
    resp = await _post(
        client,
        world,
        "admin",
        ADMIN_PAGE,
        {"base_url": "https://user@speech.example.test", "api_key": VALID_KEY, "enabled": "1"},
        htmx=False,
    )
    assert resp.status_code == 422
    assert 'data-testid="speech-base-url-error"' in resp.text and VALID_KEY not in resp.text
    assert await db_session.scalar(select(SpeechConnection)) is None

    fake_speech.api_key = "ssk_other-key-000000000000000000000"
    resp = await _post(
        client, world, "admin", ADMIN_PAGE, {"base_url": BASE_URL, "api_key": VALID_KEY, "enabled": "1"}, htmx=False
    )
    assert resp.status_code == 422
    assert 'data-testid="speech-admin-problem"' in resp.text and "unauthorized" in resp.text
    assert VALID_KEY not in resp.text


async def test_test_connection_records_the_check(
    client: AsyncClient, db_session: AsyncSession, world: World, fake_speech: FakeSpeechService
) -> None:
    await connect(db_session)
    resp = await _post(client, world, "admin", ADMIN_PAGE + "check/", {}, htmx=False)
    assert resp.status_code == 303
    status, body, _ = await _get(client, world, "admin", ADMIN_PAGE + "?notice=checked")
    assert status == 200 and "Passed" in body
    assert any(call.path == "/v1/capabilities" for call in fake_speech.calls)


async def test_refused_checks_show_the_problem_and_keep_the_page_usable(
    client: AsyncClient, db_session: AsyncSession, world: World, fake_speech: FakeSpeechService
) -> None:
    # Nothing to check yet, then a webhook to register again while results are polled: both refused.
    resp = await _post(client, world, "admin", ADMIN_PAGE + "check/", {}, htmx=False)
    assert resp.status_code >= 400 and 'data-testid="speech-admin-problem"' in resp.text
    assert 'data-testid="speech-admin-form"' in resp.text

    await connect(db_session)
    resp = await _post(client, world, "admin", ADMIN_PAGE + "webhook/", {}, htmx=False)
    assert resp.status_code == 409 and 'data-testid="speech-admin-problem"' in resp.text
    assert 'data-testid="speech-jobs"' in resp.text or 'id="speech-jobs"' in resp.text
    assert VALID_KEY not in resp.text


async def test_the_job_list_hides_restricted_titles_and_never_shows_content(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    open_number = await meeting_with_recording(client, db_session, world, transcript=True)
    hidden_number = await meeting_with_recording(client, db_session, world, participants=("author",))
    shared_number = await meeting_with_recording(client, db_session, world, participants=("author", "admin"))
    await _post(client, world, "author", _meeting_page(world, open_number) + "speech/transcribe/", {})
    for number in (hidden_number, shared_number):
        await _post(
            client, world, "author", _meeting_page(world, number) + "speech/transcribe/", {"confirm_restricted": "1"}
        )
    [job] = await jobs_of(db_session, world, open_number)
    job = await sent_job(db_session, job.id)
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "pending"

    status, body, _ = await _get(client, world, "admin", ADMIN_PAGE)
    assert status == 200
    rows = body.count('data-testid="speech-jobs-row"')
    assert rows == 3
    assert f"{world.project.key}-M{hidden_number}" in body and f"{world.project.key}-M{shared_number}" in body
    assert body.count('data-testid="speech-jobs-restricted"') == 1
    assert "Quarterly planning" in body  # the open meeting's and the shared one's title
    assert body.count("Quarterly planning") == 2
    assert "Good morning, everyone." not in body  # the waiting transcript's text

    assert "Transcript ready" in body  # the chip says what came back, as on the meeting page
    status, body, _ = await _get(client, world, "admin", ADMIN_PAGE + "?status=succeeded")
    assert body.count('data-testid="speech-jobs-row"') == 1
    status, body, _ = await _get(client, world, "admin", ADMIN_PAGE + f"?project={world.other.key}")
    assert 'data-testid="speech-jobs-empty"' in body
    status, body, _ = await _get(client, world, "admin", ADMIN_PAGE + "?project=NOPE")
    assert "No project has this key." in body


# ---------------------------------------------------------------------------
# Project settings
# ---------------------------------------------------------------------------


async def test_the_meetings_tab_shows_only_with_the_connection_on(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    path = f"/projects/{world.project.key}/settings/"
    status, body, _ = await _get(client, world, "manager", path)
    assert status == 200 and 'data-testid="speech-settings"' not in body

    await connect(db_session)
    await settle(db_session, world)
    status, body, _ = await _get(client, world, "manager", path)
    assert 'data-testid="settings-tab-meetings"' in body and 'data-testid="speech-settings"' in body
    assert 'data-policy="local"' in body and "speech.example.test" in body

    status, _body, _ = await _get(client, world, "member", path)
    assert status == 403


# ---------------------------------------------------------------------------
# Meeting panel
# ---------------------------------------------------------------------------


async def test_the_panel_is_absent_while_the_service_is_off(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    number = await meeting_with_recording(client, db_session, world)
    status, body, _ = await _get(client, world, "author", _meeting_page(world, number))
    assert status == 200 and 'data-testid="meeting-speech-off"' in body and "speech-start-" not in body


async def test_readers_see_the_status_and_only_managers_see_the_actions(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)

    status, body, _ = await _get(client, world, "author", _meeting_page(world, number))
    assert status == 200
    assert 'data-testid="speech-start-transcribe"' in body and 'data-testid="speech-start-convert"' in body

    status, body, _ = await _get(client, world, "member", _meeting_page(world, number))
    assert status == 200 and 'data-testid="meeting-speech"' in body and "speech-start-" not in body

    resp = await _post(client, world, "member", _meeting_page(world, number) + "speech/transcribe/", {})
    assert resp.status_code == 403
    assert await jobs_of(db_session, world, number) == [] and sends == []


async def test_a_start_polls_until_the_job_ends_then_offers_the_import(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, transcript=True)
    page = _meeting_page(world, number)

    resp = await _post(client, world, "author", page + "speech/transcribe/", {})
    assert resp.status_code == 200, resp.text
    assert 'data-testid="speech-notice"' in resp.text and "every 4s" in resp.text
    [job] = await jobs_of(db_session, world, number)
    assert sends == [job.id]

    status, body, headers = await _get(client, world, "member", page + "speech/?part=jobs", **HTMX)
    assert status == 200 and "every 4s" in body and "hx-trigger" not in headers
    assert "hx-swap-oob" not in body

    job = await sent_job(db_session, job.id)
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "pending"

    status, body, headers = await _get(client, world, "author", page + "speech/?part=jobs", **HTMX)
    assert headers.get("hx-trigger") == "sp-speech-ended" and "every 4s" not in body
    # The chip says so; the button comes with the panel this answer makes reload (never shown twice).
    assert "Transcript ready" in body and 'data-testid="speech-ready-open"' not in body
    status, panel, _ = await _get(client, world, "author", page + "speech/", **HTMX)
    assert 'data-testid="speech-ready-open"' in panel and 'id="sp-speech-import-dialog"' in panel
    # The page's live region (outside the swapped part) is told once, out of band.
    assert '<p id="sp-speech-live" hx-swap-oob="innerHTML">Transcription: Transcript ready.' in body
    assert "Good morning, everyone." not in body

    status, body, _ = await _get(client, world, "author", page)
    assert 'id="sp-speech-import-dialog"' in body and 'data-testid="speech-pending"' in body
    status, body, _ = await _get(client, world, "member", page)
    assert 'id="sp-speech-import-dialog"' not in body and "speech-ready-open" not in body


async def test_how_the_transcript_was_made(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    await _post(client, world, "author", _meeting_page(world, number) + "speech/transcribe/", {})
    [job] = await jobs_of(db_session, world, number)
    job = await sent_job(db_session, job.id)
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "imported"
    await db_session.execute(update(SpeechJob).where(SpeechJob.id == job.id).values(models=["whisper-small (local)"]))
    await db_session.commit()

    status, body, _ = await _get(client, world, "member", _meeting_page(world, number))
    assert 'data-testid="speech-made"' in body and "How was this transcript made" in body
    # A member reads who asked; the models are the service's details, for people who manage meetings.
    assert world.user("author").display_name in body and "whisper-small (local)" not in body
    status, body, _ = await _get(client, world, "author", _meeting_page(world, number))
    assert 'data-testid="speech-made-models"' in body and "whisper-small (local)" in body


async def test_a_restricted_meeting_asks_a_participant_to_confirm(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, participants=("author",))
    page = _meeting_page(world, number)

    status, body, _ = await _get(client, world, "author", page)
    assert 'data-open-modal="sp-speech-confirm-transcribe"' in body
    assert 'data-testid="speech-confirm-host">speech.example.test' in body
    assert "on its own hardware only" in body

    resp = await _post(client, world, "author", page + "speech/transcribe/", {})
    assert 'data-testid="speech-error"' in resp.text
    assert refusal_message(meeting_jobs.CODE_CONFIRM) in resp.text
    assert await jobs_of(db_session, world, number) == []

    resp = await _post(client, world, "author", page + "speech/transcribe/", {"confirm_restricted": "1"})
    assert 'data-testid="speech-notice"' in resp.text
    [job] = await jobs_of(db_session, world, number)
    assert job.confirmed_restricted


async def test_a_start_without_htmx_keeps_its_message(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, participants=("author",))
    page = _meeting_page(world, number)

    resp = await _post(client, world, "author", page + "speech/transcribe/", {}, htmx=False)
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.endswith(f"?speech={meeting_jobs.CODE_CONFIRM}#sp-speech-panel")
    status, body, _ = await _get(client, world, "author", location.split("#")[0])
    assert 'data-testid="speech-error"' in body and refusal_message(meeting_jobs.CODE_CONFIRM) in body

    resp = await _post(client, world, "author", page + "speech/transcribe/", {"confirm_restricted": "1"}, htmx=False)
    assert resp.headers["location"].endswith("?speech=sent#sp-speech-panel")
    status, body, _ = await _get(client, world, "author", page + "?speech=sent")
    assert 'data-testid="speech-notice"' in body

    # Whatever else is in the address shows a fixed sentence, never itself.
    status, body, _ = await _get(client, world, "author", page + "?speech=%3Cb%3Ehello")
    assert "&lt;b&gt;hello" not in body and "<b>hello" not in body
    assert refusal_message("no_such_code") in body


async def test_a_start_reads_a_small_form_only(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    path = _meeting_page(world, number) + "speech/transcribe/"
    auth = await browser_headers(client, world.user("author").login)

    resp = await client.post(path, data={"confirm_restricted": "1", "padding": "x" * 4096}, headers={**auth, **HTMX})
    assert resp.status_code == 413
    many = {f"field{n}": "1" for n in range(10)}
    resp = await client.post(path, data=many, headers={**auth, **HTMX})
    assert resp.status_code == 422
    assert await jobs_of(db_session, world, number) == [] and sends == []

    resp = await client.post(path, data={"confirm_restricted": "0"}, headers={**auth, **HTMX})
    assert resp.status_code == 200 and 'data-testid="speech-notice"' in resp.text


@pytest.mark.parametrize("who", ["deleter", "member", "outsider"])
async def test_a_restricted_meeting_is_not_found_for_non_participants(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int], who: str
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, participants=("author",))
    page = _meeting_page(world, number)
    status, body, _ = await _get(client, world, who, page + "speech/")
    assert status == 404 and "Quarterly planning" not in body
    resp = await _post(client, world, who, page + "speech/transcribe/", {"confirm_restricted": "1"})
    assert resp.status_code == 404
    assert await jobs_of(db_session, world, number) == []


async def test_refusals_are_shown_next_to_the_action(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    bare = int((await create_meeting(client, world, title="Design review"))["number"])
    status, body, _ = await _get(client, world, "author", _meeting_page(world, bare))
    assert 'data-code="no_recording"' in body and refusal_message(meeting_jobs.CODE_NO_RECORDING) in body

    unchecked = await meeting_with_recording(client, db_session, world, probed=False)
    status, body, _ = await _get(client, world, "author", _meeting_page(world, unchecked))
    # A recording still being checked is sent once the check passed: the action is offered.
    assert 'data-testid="speech-start-transcribe"' in body


def test_every_refusal_code_has_its_own_message() -> None:
    codes = [value for name, value in vars(meeting_jobs).items() if name.startswith("CODE_")]
    codes += ["api_key_not_allowed", "invalid_kind"]
    fallback = refusal_message("no_such_code")
    for code in codes:
        assert refusal_message(code) != fallback, code
