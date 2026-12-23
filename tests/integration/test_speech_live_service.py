"""Opt-in check of the client against a real Specivo Speech service, with synthetic audio only.

Skipped unless ``SPEECH_URL`` and ``SPEECH_API_KEY`` are set (wiki "Local Dev
Environment"). It reads the capabilities, uploads one second of a generated
tone (no speech, no recording of anybody), asks for a transcription, waits up
to five minutes for the job to end, reads the transcript when there is one,
then deletes the job and the file, also when a step failed (an open job
is left to the service's retention). The key is never printed.
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import struct
import uuid
import wave
from collections.abc import AsyncIterator

import pytest

from specivo.services.speech.client import SpeechApiError, SpeechClient

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.skipif(
        not (os.environ.get("SPEECH_URL") and os.environ.get("SPEECH_API_KEY")),
        reason="set SPEECH_URL and SPEECH_API_KEY to run against a real speech service",
    ),
]

FINAL = {"succeeded", "failed", "cancelled"}
WAIT_SECONDS = 300


def _tone(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """A 440 Hz tone as 16-bit mono WAV: synthetic, no speech."""
    frames = b"".join(
        struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * n / rate))) for n in range(int(seconds * rate))
    )
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(frames)
    return buffer.getvalue()


async def test_the_client_speaks_to_the_real_service() -> None:
    audio = _tone()

    def stream() -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            yield audio

        return chunks()

    async with SpeechClient(os.environ["SPEECH_URL"], os.environ["SPEECH_API_KEY"]) as client:
        capabilities = await client.capabilities()
        assert 1 in capabilities["transcript_format_versions"]
        stored = await client.upload_file(
            stream, filename="recording.wav", content_type="audio/wav", client_ref=f"specivo-test-{uuid.uuid4().hex}"
        )
        job: dict = {}
        try:
            job = await client.create_transcription(
                {"file_id": stored["id"], "language": "en", "diarization": "off", "client_ref": stored["client_ref"]}
            )
            job = await _wait(client, job["id"])
            assert job["status"] in FINAL, f"job still {job['status']} after {WAIT_SECONDS} s"
            if job["status"] == "succeeded":
                transcript = await client.get_transcript(job["result"]["transcript_id"])
                assert isinstance(transcript, dict) and transcript.get("version") == 1
        finally:
            await _clean_up(client, job, stored["id"])


async def _wait(client: SpeechClient, job_id: str) -> dict:
    """The job once it ended, or as it is after :data:`WAIT_SECONDS` (an on-demand pool may start slowly)."""
    job = await client.get_job(job_id)
    for _ in range(WAIT_SECONDS // 5):
        if job["status"] in FINAL:
            break
        await asyncio.sleep(5)
        job = await client.get_job(job_id)
    return job


async def _clean_up(client: SpeechClient, job: dict, file_id: str) -> None:
    """Delete the job (an open one cannot be: 409, left to the service's retention) and the file."""
    if job.get("id"):
        try:
            await client.delete_job(job["id"])
        except SpeechApiError as exc:
            assert exc.code in {"job_active", "not_found"}, exc.code
    try:
        await client.delete_file(file_id)
    except SpeechApiError as exc:
        assert exc.code in {"not_found", "file_in_use"}, exc.code
