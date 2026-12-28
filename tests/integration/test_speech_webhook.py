"""The speech webhook receiver over HTTP: signed deliveries are handed off once; everything else is refused or dropped.

A delivery with a bad signature, missing headers or an old timestamp is
refused (401) and audited as ``speech_webhook_rejected``; a repeated
``webhook-id`` is answered 204 and not handed off again; the end of one job is
handed off once even when it comes twice under different ids. Unknown event
types are logged and dropped with 204. When Valkey or the broker cannot be
asked the answer is 503 and nothing is remembered, so the service's retry goes
through.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.config import get_settings
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.speech_connection import (
    SPEECH_API_KEY_PURPOSE,
    SPEECH_CONNECTION_ID,
    SPEECH_WEBHOOK_SECRET_PURPOSE,
    SpeechConnection,
)
from specivo.services.speech import handoff, webhook
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures.speech_service import BASE_URL, VALID_KEY, FakeSpeechService

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/integrations/speech/webhook/"
SECRET = "whsec_" + base64.b64encode(b"speech-webhook-test-secret-32byt").decode()
TASK = "specivo.tasks.example.take_speech_result"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """The tasks the hand-off queued (nothing reaches a broker), with a handler for every job event."""
    queued: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(handoff, "_send", lambda name, message: queued.append((name, message)))
    with handoff.override({**handoff.handlers(), **dict.fromkeys(handoff.JOB_EVENTS, TASK)}):
        yield queued


@pytest.fixture
async def connected(db_session: AsyncSession) -> SpeechConnection:
    row = SpeechConnection(
        id=SPEECH_CONNECTION_ID,
        base_url=BASE_URL,
        api_key_encrypted=secret_box.encrypt(VALID_KEY, SPEECH_API_KEY_PURPOSE),
        receiver_mode="webhook",
        enabled=True,
        webhook_endpoint_id="0193b2f0-1c2d-7e3f-8a4b-5c6d7e8f9a0b",
        webhook_secret_encrypted=secret_box.encrypt(SECRET, SPEECH_WEBHOOK_SECRET_PURPOSE),
    )
    db_session.add(row)
    await db_session.commit()
    return row


@pytest.fixture
def fake() -> FakeSpeechService:
    return FakeSpeechService()


def _job_event(fake: FakeSpeechService, status: str = "succeeded", **kwargs: Any) -> tuple[dict[str, str], bytes]:
    job = fake.add_job(status)
    return fake.job_delivery(job["id"], secret=SECRET, **kwargs)


async def _post(client: AsyncClient, headers: dict[str, str], body: bytes) -> Any:
    return await client.post(URL, content=body, headers=headers)


async def _reasons(db: AsyncSession) -> list[str]:
    rows = await db.execute(
        only_own_audit_rows(
            select(SecurityAuditLog.details)
            .where(SecurityAuditLog.event_type == "speech_webhook_rejected")
            .order_by(SecurityAuditLog.id)
        )
    )
    return [details["reason"] for (details,) in rows]


async def test_a_signed_job_event_is_handed_off_once(
    client: AsyncClient, db_session: AsyncSession, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    await db_session.refresh(connected)
    changed_at = connected.updated_at
    headers, body = _job_event(fake)
    resp = await _post(client, headers, body)
    assert resp.status_code == 204, resp.text
    assert resp.content == b""
    [(task, message)] = sent
    assert task == TASK
    assert message["event_type"] == "job.succeeded" and message["source"] == "webhook"
    assert message["event_id"] == headers["webhook-id"]
    assert message["data"]["job"]["status"] == "succeeded"

    again = await _post(client, headers, body)
    assert again.status_code == 204
    assert len(sent) == 1
    await db_session.refresh(connected)
    assert connected.webhook_last_received_at is not None
    assert connected.updated_at == changed_at  # deliveries are not changes by an administrator


async def test_the_end_of_a_job_is_handed_off_once_under_two_ids(
    client: AsyncClient, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    job = fake.add_job("failed")
    for _ in range(2):
        headers, body = fake.job_delivery(job["id"], secret=SECRET)
        assert (await _post(client, headers, body)).status_code == 204
    assert len(sent) == 1


async def test_without_the_trailing_slash_the_same_receiver_answers(
    client: AsyncClient, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    headers, body = _job_event(fake)
    resp = await client.post(URL.rstrip("/"), content=body, headers=headers)
    assert resp.status_code == 204, resp.text
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("change", "reason", "status"),
    [
        ({"webhook-signature": "v1,AAAA"}, "invalid_signature", 401),
        ({"webhook-signature": ""}, "missing_headers", 401),
        ({"webhook-id": ""}, "missing_headers", 401),
        ({"webhook-timestamp": "yesterday"}, "invalid_signature", 401),
    ],
)
async def test_a_delivery_with_bad_headers_is_refused_and_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    connected: SpeechConnection,
    fake: FakeSpeechService,
    sent: list,
    change: dict[str, str],
    reason: str,
    status: int,
) -> None:
    headers, body = _job_event(fake)
    resp = await _post(client, {**headers, **change}, body)
    assert resp.status_code == status, resp.text
    assert sent == []
    assert await _reasons(db_session) == [reason]
    await db_session.refresh(connected)
    assert connected.webhook_last_rejected_at is not None


async def test_a_tampered_body_is_refused(
    client: AsyncClient, db_session: AsyncSession, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    headers, body = _job_event(fake)
    resp = await _post(client, headers, body.replace(b"succeeded", b"cancelled"))
    assert resp.status_code == 401
    assert resp.json()["errors"][0]["code"] == "invalid_signature"
    assert sent == [] and await _reasons(db_session) == ["invalid_signature"]


async def test_a_delivery_signed_with_another_secret_is_refused(
    client: AsyncClient, db_session: AsyncSession, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    other = "whsec_" + base64.b64encode(b"another-secret-of-thirty-two-byt").decode()
    job = fake.add_job("succeeded")
    headers, body = fake.job_delivery(job["id"], secret=other)
    assert (await _post(client, headers, body)).status_code == 401
    assert sent == []


# Well past the limit for the future one: each second before the server looks brings it closer to being valid.
# The exact limit is tested with a fixed clock in tests/unit/test_speech_webhook_signature.py.
@pytest.mark.parametrize("age", [301, 3600, -600])
async def test_an_old_or_future_timestamp_is_refused_even_when_signed(
    client: AsyncClient,
    db_session: AsyncSession,
    connected: SpeechConnection,
    fake: FakeSpeechService,
    sent: list,
    age: int,
) -> None:
    headers, body = _job_event(fake, timestamp=int(time.time()) - age)
    resp = await _post(client, headers, body)
    assert resp.status_code == 401
    assert resp.json()["errors"][0]["code"] == "stale"
    assert sent == [] and await _reasons(db_session) == ["stale"]


async def test_a_signed_body_that_is_not_an_event_is_400(
    client: AsyncClient, db_session: AsyncSession, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    body = b'["not", "an", "event"]'
    stamp = int(time.time())
    headers = {
        "webhook-id": "evt-1",
        "webhook-timestamp": str(stamp),
        "webhook-signature": webhook.signature(SECRET, "evt-1", stamp, body),
    }
    resp = await _post(client, headers, body)
    assert resp.status_code == 400
    assert sent == [] and await _reasons(db_session) == ["invalid_payload"]


async def test_without_a_connection_the_receiver_is_404_and_says_nothing_more(
    client: AsyncClient, db_session: AsyncSession, fake: FakeSpeechService, sent: list
) -> None:
    headers, body = fake.delivery("job.succeeded", {"job": {"id": "j1", "status": "succeeded"}}, secret=SECRET)
    resp = await _post(client, headers, body)
    assert resp.status_code == 404
    assert resp.json()["errors"][0]["code"] == "not_found"
    assert sent == [] and await _reasons(db_session) == ["not_configured"]


async def test_events_of_unknown_or_unhandled_types_are_dropped_with_204(
    client: AsyncClient, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    for event_type, data in (("job.renamed", {"job": {"id": "j1"}}), ("ping", {"endpoint_id": "e1"})):
        headers, body = fake.delivery(event_type, data, secret=SECRET)
        assert (await _post(client, headers, body)).status_code == 204, event_type
    assert sent == []


async def test_a_disabled_connection_still_takes_the_results_of_open_jobs(
    client: AsyncClient, db_session: AsyncSession, connected: SpeechConnection, fake: FakeSpeechService, sent: list
) -> None:
    connected.enabled = False
    await db_session.commit()
    headers, body = _job_event(fake)
    assert (await _post(client, headers, body)).status_code == 204
    assert len(sent) == 1


async def test_without_valkey_the_answer_is_503_and_the_retry_goes_through(
    client: AsyncClient,
    connected: SpeechConnection,
    fake: FakeSpeechService,
    sent: list,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down() -> Any:
        raise ConnectionError("valkey is down")

    headers, body = _job_event(fake)
    with monkeypatch.context() as patch:
        patch.setattr(webhook, "get_redis", down)
        resp = await _post(client, headers, body)
    assert resp.status_code == 503 and resp.headers["retry-after"]
    assert sent == []
    assert (await _post(client, headers, body)).status_code == 204
    assert len(sent) == 1


async def test_a_broker_failure_is_503_and_forgets_the_delivery(
    client: AsyncClient,
    connected: SpeechConnection,
    fake: FakeSpeechService,
    sent: list,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broker_down(name: str, message: dict[str, Any]) -> None:
        raise OSError("broker unreachable")

    headers, body = _job_event(fake)
    with monkeypatch.context() as patch:
        patch.setattr(handoff, "_send", broker_down)
        assert (await _post(client, headers, body)).status_code == 503
    assert (await _post(client, headers, body)).status_code == 204
    assert len(sent) == 1


async def test_a_body_over_the_limit_is_413(
    client: AsyncClient, connected: SpeechConnection, fake: FakeSpeechService, sent: list, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "speech_webhook_max_body_bytes", 1024)
    big = {"job": {"id": "j1", "status": "succeeded", "metadata": {"pad": "x" * 2048}}}
    headers, body = fake.delivery("job.succeeded", big, secret=SECRET)
    assert (await _post(client, headers, body)).status_code == 413
    assert sent == []


async def test_nothing_of_the_secret_reaches_the_logs(
    client: AsyncClient, connected: SpeechConnection, fake: FakeSpeechService, sent: list, caplog
) -> None:
    caplog.set_level("DEBUG")
    headers, body = _job_event(fake)
    await _post(client, {**headers, "webhook-signature": "v1,AAAA"}, body)
    await _post(client, headers, body)
    assert SECRET.removeprefix("whsec_") not in caplog.text
