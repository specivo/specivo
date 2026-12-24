"""The review meeting of the transcript E2E tests: five passages (0-4 s, 4-10 s, 10-14 s, 14-18 s,
18-20 s) and, when asked, a generated 20-second silent recording.

Used by tests/e2e/test_transcript_review.py and tests/e2e/test_transcript_play_rows.py.
"""

from __future__ import annotations

import io
import wave

import httpx

CUES = (
    (0, 4, "Alex Kim", "Good morning everyone."),
    (4, 10, "Priya Nair", "The build is green."),
    (10, 14, "Alex Kim", "We ship on Friday. Tests first."),
    (14, 18, "Priya Nair", "Agreed."),
    (18, 20, "Alex Kim", "Thanks, see you Monday."),
)


def silence_wav(seconds: int) -> bytes:
    """A mono 8 kHz, 8-bit WAV of *seconds* of silence."""
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(1)
        handle.setframerate(8000)
        handle.writeframes(b"\x80" * 8000 * seconds)
    return out.getvalue()


def vtt() -> str:
    return "WEBVTT\n\n" + "".join(
        f"00:00:{start:02d}.000 --> 00:00:{end:02d}.000\n<v {who}>{text}</v>\n\n" for start, end, who, text in CUES
    )


def create_review_meeting(api_client: httpx.Client, project: str, *, media: bool) -> int:
    """Create the meeting of CUES in *project*, with the silent recording if *media*; return its number."""
    resp = api_client.post(
        f"/api/v1/projects/{project}/meetings/",
        json={
            "title": "Release review",
            "starts_at": "2026-12-03T10:00:00",
            "timezone": "Asia/Bangkok",
            "status": "held",
        },
    )
    assert resp.status_code == 201, resp.text
    number = int(resp.json()["number"])
    base = f"/api/v1/projects/{project}/meetings/{number}/"
    imported = api_client.post(base + "transcript/", json={"content": vtt(), "filename": "review.vtt"})
    assert imported.status_code == 201, imported.text
    if media:
        uploaded = api_client.post(base + "media/", files={"file": ("review.wav", silence_wav(20), "audio/wav")})
        assert uploaded.status_code == 201, uploaded.text
    return number
