"""The speech service client against the fake ``/v1`` server: calls, typed errors, retries, idempotency keys."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest

from specivo.services.speech.client import (
    RetryPolicy,
    SpeechApiError,
    SpeechClient,
    SpeechProtocolError,
    SpeechUnreachableError,
)
from tests.fixtures.speech_service import BASE_URL, CAPABILITIES, VALID_KEY, FakeSpeechService

pytestmark = pytest.mark.unit


class Sleeps(list[float]):
    async def __call__(self, seconds: float) -> None:
        self.append(seconds)


def _client(fake: FakeSpeechService, sleeps: Sleeps, key: str = VALID_KEY, **kwargs) -> SpeechClient:
    return SpeechClient(BASE_URL, key, transport=fake.transport, sleep=sleeps, **kwargs)


@pytest.fixture
def fake() -> FakeSpeechService:
    return FakeSpeechService()


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


async def test_capabilities_are_read_with_the_bearer_key(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    async with _client(fake, sleeps) as client:
        assert await client.capabilities() == CAPABILITIES
    assert [(c.method, c.path) for c in fake.calls] == [("GET", "/v1/capabilities")]


async def test_a_wrong_key_is_the_services_typed_error_and_is_not_retried(
    fake: FakeSpeechService, sleeps: Sleeps
) -> None:
    async with _client(fake, sleeps, key="ssk_wrong") as client:
        with pytest.raises(SpeechApiError) as caught:
            await client.capabilities()
    error = caught.value
    assert (error.status, error.code, error.retryable) == (401, "unauthorized", False)
    assert error.request_id
    assert "ssk_wrong" not in repr(error.as_dict()) and "ssk_wrong" not in str(error)
    assert len(fake.calls) == 1 and sleeps == []


@pytest.mark.parametrize("status", [429, 503, 504])
async def test_busy_answers_are_retried_with_back_off(fake: FakeSpeechService, sleeps: Sleeps, status: int) -> None:
    fake.fail_next("/v1/jobs", status, "busy", times=2)
    job = fake.add_job()
    async with _client(fake, sleeps) as client:
        assert (await client.get_job(job["id"]))["id"] == job["id"]
    assert len(fake.calls) == 3
    assert sleeps == [1.0, 2.0]


async def test_retry_after_is_honoured_and_a_longer_wait_is_raised(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    job = fake.add_job()
    fake.fail_next("/v1/jobs", 503, "busy", retry_after=7)
    async with _client(fake, sleeps) as client:
        await client.get_job(job["id"])
    assert sleeps == [7.0]

    fake.fail_next("/v1/jobs", 429, "rate_limited", retry_after=600)
    async with _client(fake, sleeps) as client:
        with pytest.raises(SpeechApiError) as caught:
            await client.get_job(job["id"])
    assert (caught.value.code, caught.value.retry_after) == ("rate_limited", 600.0)
    assert sleeps == [7.0]


async def test_attempts_are_bounded(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    fake.fail_next("/v1/capabilities", 503, "not_ready", times=10)
    async with _client(fake, sleeps, retry=RetryPolicy(attempts=2)) as client:
        with pytest.raises(SpeechApiError) as caught:
            await client.capabilities()
    assert caught.value.code == "not_ready" and len(fake.calls) == 2


async def test_a_create_keeps_its_idempotency_key_across_retries(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    fake.fail_next("/v1/transcriptions", 504, "deadline_exceeded")
    async with _client(fake, sleeps) as client:
        job = await client.create_transcription({"file_id": "f1", "language": "auto", "client_ref": "tok-1"})
    keys = [c.idempotency_key for c in fake.calls]
    assert len(keys) == 2 and keys[0] and keys[0] == keys[1]
    assert job["status"] == "queued"


async def test_a_replayed_create_with_the_callers_key_returns_the_same_job(
    fake: FakeSpeechService, sleeps: Sleeps
) -> None:
    async with _client(fake, sleeps) as client:
        first = await client.create_conversion({"file_id": "f1", "preset": "playback"}, idempotency_key="conv-7")
        again = await client.create_conversion({"file_id": "f1", "preset": "playback"}, idempotency_key="conv-7")
    assert first["id"] == again["id"] and len(fake.jobs) == 1


async def test_a_webhook_registration_is_not_repeated_after_a_timeout_or_504(
    fake: FakeSpeechService, sleeps: Sleeps
) -> None:
    """It takes no idempotency key: a repeat could register a second endpoint whose secret is lost."""
    fake.fail_next("/v1/webhook-endpoints", 504, "deadline_exceeded")
    async with _client(fake, sleeps) as client:
        with pytest.raises(SpeechApiError):
            await client.register_webhook_endpoint("https://specivo.example.org/hook/", ["job.succeeded"])
    assert len(fake.calls) == 1

    fake.fail_next("/v1/webhook-endpoints", 503, "busy")
    async with _client(fake, sleeps) as client:
        endpoint = await client.register_webhook_endpoint("https://specivo.example.org/hook/", ["job.succeeded"])
    assert endpoint["secret"].startswith("whsec_") and len(fake.endpoints) == 1


async def test_a_refused_connection_is_retried_then_unreachable(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    fake.drop_next("/v1/capabilities")
    async with _client(fake, sleeps) as client:
        assert await client.capabilities()
    fake.drop_next("/v1/capabilities", times=5)
    async with _client(fake, sleeps) as client:
        with pytest.raises(SpeechUnreachableError) as caught:
            await client.capabilities()
    assert caught.value.code == "unreachable"
    assert VALID_KEY not in str(caught.value)


async def test_a_redirect_is_not_followed() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://elsewhere.example.test/v1/capabilities"})

    async with SpeechClient(BASE_URL, VALID_KEY, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SpeechProtocolError, match="redirect"):
            await client.capabilities()
    assert seen == [f"{BASE_URL}/v1/capabilities"]


async def test_an_answer_that_is_not_a_json_object_is_a_protocol_error() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[1, 2, 3]))
    async with SpeechClient(BASE_URL, VALID_KEY, transport=transport) as client:
        with pytest.raises(SpeechProtocolError, match="not a JSON object"):
            await client.capabilities()


async def test_an_error_without_the_services_body_still_has_a_code() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(502, text="<html>Bad gateway</html>"))
    async with SpeechClient(BASE_URL, VALID_KEY, transport=transport) as client:
        with pytest.raises(SpeechApiError) as caught:
            await client.capabilities()
    assert (caught.value.status, caught.value.code) == (502, "http_502")


async def test_ids_that_are_not_service_ids_never_reach_a_path(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    async with _client(fake, sleeps) as client:
        for bad in ("../admin/status", "a b", "", "x" * 101):
            with pytest.raises(ValueError, match="job id"):
                await client.get_job(bad)
    assert fake.calls == []


async def test_an_upload_is_streamed_with_a_generic_name_and_retried_from_a_fresh_stream(
    fake: FakeSpeechService, sleeps: Sleeps
) -> None:
    opened: list[int] = []
    audio = b"RIFF" + bytes(range(256)) * 64

    def open_stream() -> AsyncIterator[bytes]:
        opened.append(1)

        async def chunks() -> AsyncIterator[bytes]:
            for start in range(0, len(audio), 1000):
                yield audio[start : start + 1000]

        return chunks()

    fake.fail_next("/v1/files", 503, "busy")
    async with _client(fake, sleeps) as client:
        stored = await client.upload_file(
            open_stream, filename="recording.wav", content_type="audio/wav", client_ref="tok-42"
        )
    assert len(opened) == 2
    assert fake.contents[stored["id"]] == audio
    assert stored["client_ref"] == "tok-42"
    assert fake.calls[0].idempotency_key == fake.calls[1].idempotency_key


@pytest.mark.parametrize(
    "kwargs",
    [{"filename": "weekly sync.wav"}, {"filename": 'x".wav'}, {"content_type": "audio"}, {"client_ref": "a\r\nb"}],
)
async def test_upload_fields_that_could_carry_names_or_break_the_body_are_refused(
    fake: FakeSpeechService, sleeps: Sleeps, kwargs: dict
) -> None:
    async def nothing() -> AsyncIterator[bytes]:
        yield b""

    async with _client(fake, sleeps) as client:
        with pytest.raises(ValueError):
            await client.upload_file(nothing, **kwargs)
    assert fake.calls == []


async def test_file_content_is_streamed_without_a_redirect(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    fake.files["f1"] = {"id": "f1", "status": "ready"}
    fake.contents["f1"] = b"opus-bytes" * 100
    async with _client(fake, sleeps) as client, client.file_content("f1") as chunks:
        data = b"".join([chunk async for chunk in chunks])
    assert data == b"opus-bytes" * 100
    assert fake.calls[-1].query == {"redirect": "false"}


async def test_transcripts_jobs_and_deletes(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    job = fake.add_job()
    fake.finish_job(job["id"])
    transcript_id = fake.jobs[job["id"]]["result"]["transcript_id"]
    async with _client(fake, sleeps) as client:
        document = await client.get_transcript(transcript_id)
        assert isinstance(document, dict) and document["format"] == "speech-transcript"
        assert fake.calls[-1].query == {"format": "json"}
        deleted = await client.delete_job(job["id"])
        assert deleted.receipt_id and deleted.receipt_id.startswith("receipt-")
        with pytest.raises(SpeechApiError) as caught:
            await client.get_job(job["id"])
        assert caught.value.code == "not_found"
        assert await client.delete_webhook_endpoint("00000000-0000-0000-0000-000000000000") is False


async def test_an_open_job_cannot_be_deleted(fake: FakeSpeechService, sleeps: Sleeps) -> None:
    job = fake.add_job("running")
    async with _client(fake, sleeps) as client:
        with pytest.raises(SpeechApiError) as caught:
            await client.delete_job(job["id"])
    assert caught.value.code == "job_active"


def test_the_client_repr_never_shows_the_key() -> None:
    assert VALID_KEY not in repr(SpeechClient(BASE_URL, VALID_KEY))


async def test_a_retry_after_that_is_not_ascii_digits_is_ignored_not_raised(sleeps: Sleeps) -> None:
    answers = iter([httpx.Response(503, headers=[(b"retry-after", b"\xb2")]), httpx.Response(200, json=CAPABILITIES)])
    async with SpeechClient(
        BASE_URL, VALID_KEY, transport=httpx.MockTransport(lambda r: next(answers)), sleep=sleeps
    ) as c:
        assert await c.capabilities() == CAPABILITIES


async def test_capabilities_outside_the_contract_are_a_protocol_error() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"transcript_format_versions": [1]}))
    async with SpeechClient(BASE_URL, VALID_KEY, transport=transport) as client:
        with pytest.raises(SpeechProtocolError, match="contract"):
            await client.capabilities()
