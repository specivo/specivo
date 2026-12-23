"""Scratch only (never committed): screenshots of the speech pages with ACME data for the owner's review."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from tests.e2e.e2e_helpers import db_value
from tests.e2e.test_meetings import silence_wav
from tests.e2e.test_speech_pages import _connect, _opt_in, _run, _worker, fake_service  # noqa: F401

pytestmark = [pytest.mark.e2e]

SHOTS = Path("/private/tmp/claude-501/s/362845044694/scratchpad/lane-e-1028/shots")
DESKTOP = {"width": 1440, "height": 1000}
PHONE = {"width": 390, "height": 844}
KEY = "ACME"


def _meeting(api: httpx.Client, title: str, text: str, **extra: object) -> int:
    resp = api.post(
        f"/api/v1/projects/{KEY}/meetings/",
        json={"title": title, "starts_at": "2026-12-18T09:00:00", "timezone": "Asia/Bangkok", "status": "held", **extra},
    )
    assert resp.status_code == 201, resp.text
    number = resp.json()["number"]
    base = f"/api/v1/projects/{KEY}/meetings/{number}/"
    if text:
        assert api.post(base + "transcript/", json={"content": text, "filename": "notes.txt"}).status_code == 201
    assert api.post(base + "media/", files={"file": ("call.wav", silence_wav(3), "audio/wav")}).status_code == 201
    db_value(
        "UPDATE meetings SET media_probe_status = 'ok' WHERE number = $1 AND project_id = "
        "(SELECT id FROM projects WHERE key = $2) RETURNING id",
        number,
        KEY,
    )
    return number


def _pages(browser: Browser, base: str, cookies: list[dict]) -> tuple[Page, Page]:
    out = []
    for size in (DESKTOP, PHONE):
        ctx = browser.new_context(base_url=base, viewport=size, device_scale_factor=1)
        ctx.add_cookies(cookies)
        out.append(ctx.new_page())
    return out[0], out[1]


def _both(desk: Page, phone: Page, path: str, name: str, *, full: bool = True) -> None:
    for page, tag in ((desk, "desktop"), (phone, "phone")):
        page.goto(path)
        page.wait_for_load_state("networkidle")
        page.screenshot(path=str(SHOTS / f"{name}-{tag}.png"), full_page=full)


def test_shots(browser: Browser, e2e_server: str, _admin_auth, e2e_seed_data, api_client: httpx.Client, fake_service) -> None:
    fake, base_url = fake_service
    SHOTS.mkdir(parents=True, exist_ok=True)
    api_client.post("/api/v1/projects/", json={"name": "ACME Website", "identifier": "acme", "key": KEY})
    me = {"id": int(str(db_value("SELECT id FROM users WHERE login = $1", e2e_seed_data["admin_login"])))}
    text = (
        "[00:00:01] Alex Kim: The launch checklist is ready for review.\n"
        "[00:00:07] Priya Nair: I will check the analytics tags today.\n"
        "[00:00:13] Alex Kim: Then we ship the landing page on Friday."
    )
    open_number = _meeting(api_client, "Website launch sync", text)
    restricted = _meeting(
        api_client, "Vendor contract review", "", visibility="participants", participants=[{"user_id": me["id"]}]
    )
    desk, phone = _pages(browser, e2e_server, _admin_auth[1])
    meeting = f"/projects/{KEY}/meetings/{open_number}/"

    # Before: no speech connection (the pages as release renders them).
    _both(desk, phone, meeting, "before-meeting-page")
    _both(desk, phone, f"/projects/{KEY}/settings/", "before-project-settings", full=False)
    _both(desk, phone, "/admin/integrations/speech/", "admin-page-not-set-up")

    _connect(desk, base_url)
    _both(desk, phone, "/admin/integrations/speech/", "admin-page-connected")
    _opt_in(desk, KEY)
    for page, tag in ((desk, "desktop"), (phone, "phone")):
        page.goto(f"/projects/{KEY}/settings/")
        page.get_by_test_id("settings-tab-meetings").click()
        page.wait_for_timeout(300)
        page.screenshot(path=str(SHOTS / f"project-settings-speech-{tag}.png"), full_page=True)

    _both(desk, phone, meeting, "meeting-page-actions")
    desk.goto(meeting)
    desk.get_by_test_id("speech-start-transcribe").click()
    expect(desk.get_by_test_id("speech-chip")).to_have_text("Waiting to start")
    desk.get_by_test_id("meeting-details").screenshot(path=str(SHOTS / "meeting-status-chip-waiting-desktop.png"))
    phone.goto(meeting)
    phone.get_by_test_id("meeting-speech").screenshot(path=str(SHOTS / "meeting-status-chip-waiting-phone.png"))

    job_id = int(str(db_value("SELECT max(id) FROM speech_jobs")))
    assert _run(_worker(job_id, fake)) == "pending"
    expect(desk.get_by_test_id("speech-ready-open")).to_be_visible(timeout=15_000)
    desk.get_by_test_id("meeting-details").screenshot(path=str(SHOTS / "meeting-ready-desktop.png"))
    desk.screenshot(path=str(SHOTS / "meeting-ready-full-desktop.png"), full_page=True)
    phone.goto(meeting)
    phone.get_by_test_id("meeting-speech").screenshot(path=str(SHOTS / "meeting-ready-phone.png"))
    desk.get_by_test_id("speech-ready-open").click()
    desk.get_by_test_id("speech-import-preview").click()
    expect(desk.get_by_test_id("import-report")).to_be_visible()
    desk.screenshot(path=str(SHOTS / "meeting-ready-import-preview-desktop.png"))
    desk.get_by_test_id("import-submit").click()
    expect(desk.get_by_role("status").filter(has_text="Transcript imported.")).to_be_visible()
    db_value("UPDATE speech_jobs SET models = '[\"whisper-small (local)\", \"pyannote 3.1 (local)\"]' WHERE id = $1 RETURNING id", job_id)
    for page, tag in ((desk, "desktop"), (phone, "phone")):
        page.goto(meeting)
        page.get_by_test_id("speech-made").locator("summary").click()
        page.get_by_test_id("meeting-speech").screenshot(path=str(SHOTS / f"meeting-how-was-this-made-{tag}.png"))

    restricted_url = f"/projects/{KEY}/meetings/{restricted}/"
    for page, tag in ((desk, "desktop"), (phone, "phone")):
        page.goto(restricted_url)
        page.get_by_test_id("speech-start-transcribe").click()
        expect(page.get_by_test_id("speech-confirm-transcribe")).to_be_visible()
        page.screenshot(path=str(SHOTS / f"meeting-restricted-confirm-{tag}.png"))
        page.get_by_test_id("speech-confirm-send-transcribe").click()
        expect(page.get_by_test_id("speech-notice")).to_be_visible()
        if tag == "desktop":
            break

    _both(desk, phone, "/admin/integrations/speech/", "admin-page-with-jobs")
    phone.goto(meeting)
    phone.screenshot(path=str(SHOTS / "meeting-page-phone-full.png"), full_page=True)
