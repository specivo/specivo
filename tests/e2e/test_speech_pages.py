"""E2E: the speech service pages against a fake service: connect, opt in, transcribe, import; and at phone width.

The fake (``tests.fixtures.speech_service.FakeSpeechService``) is served over
HTTP on 127.0.0.1 for the E2E server (which allows loopback for speech,
``SPEECH_ALLOW_LOOPBACK``). There is no Celery worker in the E2E run, so the
test does the worker's part itself, in this process and against the same
fake: it uploads the queued job (``job_runner.send``), ends it at the fake and
hands the end to ``job_runner.take_event``, as the poll would. The browser
sees all of it through the page: the status chip polls and stops, "Review and
import" opens the import preview, and the import replaces the transcript.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from collections.abc import Coroutine, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from specivo.services.speech import connection as speech_connection
from specivo.services.speech import job_runner
from specivo.services.speech import transport as speech_transport
from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker, db_value
from tests.e2e.test_meetings import silence_wav
from tests.fixtures.speech_service import VALID_KEY, FakeSpeechService

pytestmark = [pytest.mark.e2e]

PHONE = {"width": 375, "height": 812}


# ---------------------------------------------------------------------------
# The fake service over HTTP
# ---------------------------------------------------------------------------


def _handler_for(fake: FakeSpeechService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else b""
            request = httpx.Request(
                self.command, f"http://{self.headers.get('host')}{self.path}", headers=dict(self.headers), content=body
            )
            response = asyncio.run(fake.handle(request))
            content = response.read()
            self.send_response(response.status_code)
            for name, value in response.headers.items():
                if name.lower() not in ("content-length", "transfer-encoding", "connection"):
                    self.send_header(name, value)
            self.send_header("content-length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = do_DELETE = do_PATCH = do_PUT = _serve  # noqa: N815 (the names http.server calls)

        def log_message(self, *args: Any) -> None:  # quiet
            return

    return Handler


@pytest.fixture
def fake_service() -> Iterator[tuple[FakeSpeechService, str]]:
    """A fresh fake on a free loopback port; this process's speech clients reach the same fake directly."""
    fake = FakeSpeechService()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(fake))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    previous = speech_connection.transport_override, speech_transport.loopback_allowed
    speech_connection.transport_override = fake.transport
    speech_transport.loopback_allowed = lambda: True  # type: ignore[assignment]
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        speech_connection.transport_override, speech_transport.loopback_allowed = previous  # type: ignore[assignment]
        server.shutdown()
        server.server_close()
        db_value("DELETE FROM speech_jobs")
        db_value("DELETE FROM speech_connection")


def _run[T](make: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine with a session of its own, out of pytest-playwright's event loop."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, make).result()


async def _worker(job_id: int, fake: FakeSpeechService) -> str:
    """The worker's part: upload the job, end it at the fake, take the end as the poll does."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            assert await job_runner.send(session, job_id)
            await session.commit()
        service_job_id = str(db_value("SELECT service_job_id FROM speech_jobs WHERE id = $1", job_id))
        job = fake.finish_job(service_job_id)
        message = {
            "event_type": "job.succeeded",
            "event_id": f"poll:{service_job_id}:{uuid.uuid4().hex[:6]}",
            "source": "poll",
            "data": {"job": json.loads(json.dumps(job))},
        }
        async with sessions() as session:
            outcome = await job_runner.take_event(session, message)
            await session.commit()
        return outcome
    finally:
        await engine.dispose()


@pytest.fixture
def held_meeting(api_client: httpx.Client) -> Generator[tuple[str, int]]:
    """A project with a held meeting that has a transcript and a checked recording."""
    key = create_project(api_client, "SPE")["key"]
    resp = api_client.post(
        f"/api/v1/projects/{key}/meetings/",
        json={
            "title": "Supplier sync",
            "starts_at": "2026-12-18T09:00:00",
            "timezone": "Asia/Bangkok",
            "status": "held",
        },
    )
    assert resp.status_code == 201, resp.text
    number = resp.json()["number"]
    base = f"/api/v1/projects/{key}/meetings/{number}/"
    text = "[00:00:01] Alex Kim: The draft schedule is ready.\n[00:00:06] Priya Nair: I will review it today."
    assert api_client.post(base + "transcript/", json={"content": text, "filename": "sync.txt"}).status_code == 201
    media = api_client.post(base + "media/", files={"file": ("sync.wav", silence_wav(3), "audio/wav")})
    assert media.status_code == 201, media.text
    # No media worker runs in the E2E suite: the probe's result is set as the worker would.
    db_value(
        "UPDATE meetings SET media_probe_status = 'ok' WHERE number = $1 AND project_id = "
        "(SELECT id FROM projects WHERE key = $2) RETURNING id",
        number,
        key,
    )
    yield key, number


# ---------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------


def _connect(page: Page, base_url: str) -> None:
    page.goto("/admin/integrations/speech/")
    page.get_by_test_id("speech-base-url").fill(base_url)
    page.get_by_test_id("speech-api-key").fill(VALID_KEY)
    page.get_by_test_id("speech-receiver-mode").select_option("poll")
    page.get_by_test_id("speech-enabled").check()
    page.get_by_test_id("speech-save").click()
    expect(page.get_by_test_id("speech-admin-notice")).to_contain_text("Connection saved.")
    expect(page.get_by_test_id("speech-admin-state")).to_have_text("On")
    expect(page.get_by_test_id("speech-api-key")).to_have_value("")
    assert VALID_KEY not in page.content()


def _opt_in(page: Page, key: str) -> None:
    page.goto(f"/projects/{key}/settings/")
    page.get_by_test_id("settings-tab-meetings").click()
    section = page.get_by_test_id("speech-settings")
    expect(section.get_by_test_id("speech-setting-policy")).to_contain_text("on its own hardware only")
    section.get_by_test_id("speech-setting-enabled").check()
    section.get_by_test_id("speech-setting-save").click()
    expect(section.get_by_test_id("speech-setting-message")).to_have_text("Saved.")


def test_connect_opt_in_transcribe_and_import(
    admin_page: Page, held_meeting: tuple[str, int], fake_service: tuple[FakeSpeechService, str]
) -> None:
    fake, base_url = fake_service
    key, number = held_meeting
    tracker = ConsoleErrorTracker().attach(admin_page)
    _connect(admin_page, base_url)
    _opt_in(admin_page, key)

    admin_page.goto(f"/projects/{key}/meetings/{number}/")
    panel = admin_page.get_by_test_id("meeting-speech")
    expect(panel).to_be_visible()
    panel.get_by_test_id("speech-start-transcribe").click()
    expect(admin_page.get_by_test_id("speech-notice")).to_be_focused()
    expect(panel.get_by_test_id("speech-chip")).to_have_text("Waiting to start")
    assert admin_page.locator("[data-sp-speech-polling]").count() == 1

    job_id = int(str(db_value("SELECT max(id) FROM speech_jobs")))
    assert _run(_worker(job_id, fake)) == "pending"

    ready = admin_page.get_by_test_id("speech-ready-open")
    expect(ready).to_be_visible(timeout=15_000)
    expect(admin_page.locator("[data-sp-speech-polling]")).to_have_count(0)
    ready.click()
    dialog = admin_page.get_by_test_id("speech-import-dialog")
    expect(dialog).to_be_visible()
    dialog.get_by_test_id("speech-import-preview").click()
    report = dialog.get_by_test_id("import-report")
    expect(report).to_be_visible()
    expect(report.get_by_test_id("import-passage-count")).to_have_text("1")
    report.get_by_test_id("import-submit").click()
    # The import's own next step: the service's speaker label is not mapped yet, so the speaker screen opens.
    expect(admin_page.get_by_role("status").filter(has_text="Transcript imported.")).to_be_visible()
    expect(admin_page.get_by_text("Good morning, everyone.")).to_be_visible()
    tracker.assert_no_errors()


def test_the_pages_fit_a_phone(
    browser: Browser,
    e2e_server: str,
    _admin_auth: tuple[str, list[dict]],
    held_meeting: tuple[str, int],
    fake_service: tuple[FakeSpeechService, str],
) -> None:
    _fake, base_url = fake_service
    key, number = held_meeting
    context = browser.new_context(base_url=e2e_server, viewport=PHONE)
    context.add_cookies(_admin_auth[1])
    page = context.new_page()
    try:
        _connect(page, base_url)
        _opt_in(page, key)
        fits = "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
        for path in (
            "/admin/integrations/speech/",
            f"/projects/{key}/settings/",
            f"/projects/{key}/meetings/{number}/",
        ):
            page.goto(path)
            assert page.evaluate(fits), path
        # The Meetings tab is the last of a long strip: opening it scrolls the strip, not the page.
        page.goto(f"/projects/{key}/settings/")
        page.get_by_test_id("settings-tab-meetings").click()
        expect(page.get_by_test_id("speech-settings")).to_be_visible()
        section = page.get_by_test_id("speech-settings").bounding_box()
        assert section is not None and section["x"] >= 0 and section["x"] + section["width"] <= PHONE["width"]
        assert page.evaluate("document.querySelector('.main-content').scrollLeft") == 0
        page.goto(f"/projects/{key}/meetings/{number}/")
        start = page.get_by_test_id("speech-start-transcribe")
        start.scroll_into_view_if_needed()
        box = start.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"]
        assert box["height"] >= 36  # a touch target of the control height
    finally:
        context.close()
