"""A fake Specivo Speech service speaking the ``/v1`` contract, for tests that must never reach the real one.

:class:`FakeSpeechService` is an ``httpx.MockTransport`` handler with state:
files, jobs, transcripts and webhook endpoints, kept per instance. It checks
the bearer key and the scopes the way the service does (401 ``unauthorized``,
403 ``insufficient_scope``), answers with the service's error body
(``{"error": {...}, "request_id": ...}``), replays creates by their
``Idempotency-Key``, and records every call (method, path, query, idempotency
key) in :attr:`FakeSpeechService.calls`, never the key itself.

Faults are queued with :meth:`FakeSpeechService.fail_next` (a status, a code,
an optional ``Retry-After``, for the next N calls whose path starts with a
prefix) or :meth:`FakeSpeechService.drop_next` (a connection error).

A test moves a job on with :meth:`FakeSpeechService.finish_job` and gets a
signed webhook delivery for it with :meth:`FakeSpeechService.delivery`. A
succeeded conversion gets an output file holding :attr:`FakeSpeechService.conversion_output`.
Every upload is recorded in :attr:`FakeSpeechService.uploads` (the file
part's name and every other form field), every job request body in
:attr:`FakeSpeechService.job_requests`: what the service would learn. Deleting
a job also deletes its transcript and output files, as the service does
since 0.4.0.

The ``fake_speech`` fixture points every client the connection service makes
at a fresh fake (``specivo.services.speech.connection.transport_override``)
and gives host names addresses from :attr:`FakeSpeechService.dns`
(``connection.resolver``), so the pinned transport's checks still run.
Import it into a test module (``from tests.fixtures.speech_service import
fake_speech  # noqa: F401``). Sample data is neutral.
"""

from __future__ import annotations

import base64
import itertools
import json
import secrets
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from specivo.services.speech import connection as speech_connection
from specivo.services.speech.webhook import signature

#: The key the fake accepts unless a test gives another one.
VALID_KEY = "ssk_testkey0-0000000000000000000000"
BASE_URL = "https://speech.example.test"
ALL_SCOPES = frozenset({"read", "batch", "webhooks"})

#: A capabilities answer in exactly the shape Specivo keeps (``specivo.services.speech.capabilities``).
CAPABILITIES: dict[str, Any] = {
    "transcript_format_versions": [1],
    "pools": [{"name": "default", "available": "now", "workers": 1}],
    "models": [
        {
            "id": "whisper-small",
            "label": "Whisper small",
            "kind": "recognizer",
            "location": "local",
            "tier": "balanced",
            "languages": ["en", "th"],
            "pools": ["default"],
            "gated": False,
            "status": "stable",
            "size_bytes": 480_000_000,
        }
    ],
    "languages": [
        {
            "code": code,
            "recognizers": ["whisper-small"],
            "aligners": [],
            "language_id": True,
            "punctuators": [],
            "word_unit": unit,
        }
        for code, unit in (("en", "word"), ("th", "character"))
    ],
    "tiers": ["balanced"],
    "features": {
        "diarization": True,
        "language_detection": True,
        "word_timings": True,
        "url_fetch": False,
        "remote_engines": False,
        "streaming": False,
    },
    "limits": {"max_upload_bytes": 1024 * 1024 * 1024},
    "conversion_presets": [{"name": "playback", "status": "available"}],
    "conversion_formats": [
        {
            "codec": "opus",
            "container": "webm",
            "default_sample_rate": 48000,
            "default_kbps_per_channel": 32,
            "status": "available",
        }
    ],
}

#: The address the fake resolver gives every host name a test does not list in ``FakeSpeechService.dns``.
FAKE_ADDRESS = "198.51.100.20"

_SCOPE_OF = {
    "/v1/webhook-endpoints": "webhooks",
    "/v1/files": "batch",
    "/v1/transcriptions": "batch",
    "/v1/conversions": "batch",
    "/v1/edits": "batch",
}
_JOB_TYPES = {"/v1/transcriptions": "transcription", "/v1/conversions": "conversion", "/v1/edits": "edit"}


def _scope_needed(method: str, path: str) -> str:
    if path.startswith("/v1/webhook-endpoints"):
        return "webhooks"
    if method == "GET":
        return "read"
    return next((scope for prefix, scope in _SCOPE_OF.items() if path.startswith(prefix)), "batch")


def _error(status: int, code: str, message: str = "", retry_after: float | None = None) -> httpx.Response:
    headers = {"Retry-After": str(int(retry_after))} if retry_after is not None else {}
    body = {
        "error": {"code": code, "message": message or code.replace("_", " "), "retryable": status >= 500},
        "request_id": str(uuid.uuid4()),
    }
    return httpx.Response(status, json=body, headers=headers)


@dataclass
class _Fault:
    prefix: str
    status: int | None
    code: str
    retry_after: float | None
    times: int


@dataclass
class Call:
    method: str
    path: str
    query: dict[str, str]
    idempotency_key: str | None
    body_size: int


@dataclass
class Upload:
    """What one ``POST /v1/files`` carried besides the bytes: the file part's name and the other fields."""

    filename: str | None
    content_type: str | None
    fields: dict[str, str]
    size: int


@dataclass
class FakeSpeechService:
    """See the module docstring."""

    api_key: str = VALID_KEY
    scopes: frozenset[str] = ALL_SCOPES
    #: Host name to addresses for the connection's resolver (others get :data:`FAKE_ADDRESS`).
    dns: dict[str, list[str]] = field(default_factory=dict)
    #: The ``(url host, Host header)`` of every request the pinned transport sent on.
    targets: list[tuple[str, str]] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=lambda: json.loads(json.dumps(CAPABILITIES)))
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    contents: dict[str, bytes] = field(default_factory=dict)
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    transcripts: dict[str, dict[str, Any]] = field(default_factory=dict)
    endpoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    secrets_by_endpoint: dict[str, str] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    uploads: list[Upload] = field(default_factory=list)
    job_requests: list[dict[str, Any]] = field(default_factory=list)
    #: The bytes of a succeeded conversion's output file (a tiny WAV header: sniffed as audio/wav).
    conversion_output: bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64
    _faults: list[_Fault] = field(default_factory=list)
    _replays: dict[tuple[str, str], tuple[int, dict[str, Any]]] = field(default_factory=dict)
    _receipts: Iterator[int] = field(default_factory=lambda: itertools.count(1))

    async def resolve(self, host: str, port: int) -> list[str]:
        """The connection's resolver while the fixture is on: :attr:`dns`, else :data:`FAKE_ADDRESS`."""
        return list(self.dns.get(host, [FAKE_ADDRESS]))

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -- test controls --------------------------------------------------------------------------

    def fail_next(
        self, prefix: str, status: int, code: str, *, retry_after: float | None = None, times: int = 1
    ) -> None:
        """Answer the next *times* calls whose path starts with *prefix* with this error."""
        self._faults.append(_Fault(prefix, status, code, retry_after, times))

    def drop_next(self, prefix: str, *, times: int = 1) -> None:
        """Fail the next *times* calls whose path starts with *prefix* with a connection error."""
        self._faults.append(_Fault(prefix, None, "connect", None, times))

    def add_job(self, status: str = "running", job_type: str = "transcription") -> dict[str, Any]:
        """A job the service holds, as if Specivo had submitted it."""
        job = self._new_job(job_type, {"client_ref": f"ref-{secrets.token_hex(4)}"})
        job["status"] = status
        return job

    def finish_job(self, job_id: str, status: str = "succeeded") -> dict[str, Any]:
        """End a job; a succeeded transcription gets a transcript."""
        job = self.jobs[job_id]
        job["status"] = status
        if status == "succeeded" and job["type"] == "transcription":
            transcript_id = str(uuid.uuid4())
            self.transcripts[transcript_id] = {
                "format": "speech-transcript",
                "version": 1,
                "speakers": [{"id": "S1", "label": "Speaker 1"}],
                "segments": [{"speaker": "S1", "start_ms": 0, "end_ms": 1200, "text": "Good morning, everyone."}],
            }
            job["result"] = {"transcript_id": transcript_id, "transcript_expires_at": None}
        elif status == "succeeded" and job["type"] == "conversion":
            output_id = str(uuid.uuid4())
            self.files[output_id] = {"id": output_id, "status": "ready", "size_bytes": len(self.conversion_output)}
            self.contents[output_id] = self.conversion_output
            job["result"] = {"output_file_ids": [output_id]}
        elif status == "failed":
            job["error"] = {"code": "no_speech", "message": "No speech was found", "stage": "vad", "retryable": False}
        return job

    def delivery(
        self,
        event_type: str,
        data: dict[str, Any],
        *,
        endpoint_id: str | None = None,
        webhook_id: str | None = None,
        timestamp: int | None = None,
        secret: str | None = None,
    ) -> tuple[dict[str, str], bytes]:
        """Headers and raw body of a signed delivery, as the service sends it to *endpoint_id*'s URL."""
        if secret is None:
            endpoint = endpoint_id or next(iter(self.endpoints))
            secret = self.secrets_by_endpoint[endpoint]
        event_id = webhook_id or str(uuid.uuid4())
        stamp = int(time.time()) if timestamp is None else timestamp
        body = json.dumps(
            {
                "type": event_type,
                "id": event_id,
                "timestamp": "2026-12-23T09:20:11.482Z",
                "created_at": "2026-12-23T09:20:11.482Z",
                "data": data,
            }
        ).encode()
        headers = {
            "webhook-id": event_id,
            "webhook-timestamp": str(stamp),
            "webhook-signature": signature(secret, event_id, stamp, body),
            "content-type": "application/json",
        }
        return headers, body

    def job_delivery(self, job_id: str, **kwargs: Any) -> tuple[dict[str, str], bytes]:
        job = self.jobs[job_id]
        return self.delivery(f"job.{job['status']}", {"job": dict(job)}, **kwargs)

    # -- the transport --------------------------------------------------------------------------

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        path = request.url.path
        self.targets.append((request.url.host, request.headers.get("host", "")))
        self.calls.append(
            Call(request.method, path, dict(request.url.params), request.headers.get("idempotency-key"), len(body))
        )
        fault = self._take_fault(path)
        if fault is not None:
            if fault.status is None:
                raise httpx.ConnectError("connection refused", request=request)
            return _error(fault.status, fault.code, retry_after=fault.retry_after)
        if request.headers.get("authorization") != f"Bearer {self.api_key}":
            return _error(401, "unauthorized", "The API key is unknown, revoked or expired.")
        scope = _scope_needed(request.method, path)
        if scope not in self.scopes and not (scope == "read" and "batch" in self.scopes):
            return _error(403, "insufficient_scope", f"The key lacks the {scope} scope.")
        return self._route(request, path, body)

    def _take_fault(self, path: str) -> _Fault | None:
        for fault in self._faults:
            if path.startswith(fault.prefix) and fault.times > 0:
                fault.times -= 1
                return fault
        return None

    def _route(self, request: httpx.Request, path: str, body: bytes) -> httpx.Response:
        method = request.method
        if (method, path) == ("GET", "/v1/capabilities"):
            return httpx.Response(200, json=self.capabilities)
        if (method, path) == ("POST", "/v1/files"):
            return self._replayed(request, path, lambda: self._create_file(request, body))
        if method == "POST" and path in _JOB_TYPES:
            return self._replayed(request, path, lambda: (202, self._job_request(_JOB_TYPES[path], body)))
        if path == "/v1/webhook-endpoints" and method == "POST":
            return self._create_endpoint(json.loads(body))
        return self._resource(method, path)

    def _resource(self, method: str, path: str) -> httpx.Response:
        parts = path.strip("/").split("/")
        if len(parts) < 3:
            return _error(404, "not_found")
        kind, item = parts[1], parts[2]
        if kind == "jobs":
            return self._job(method, item)
        if kind == "files":
            return self._file(method, item, content=len(parts) == 4 and parts[3] == "content")
        if kind == "transcripts" and method == "GET" and item in self.transcripts:
            return httpx.Response(200, json=self.transcripts[item])
        if kind == "webhook-endpoints" and method == "DELETE":
            if self.endpoints.pop(item, None) is None:
                return _error(404, "not_found")
            self.secrets_by_endpoint.pop(item, None)
            return httpx.Response(204)
        return _error(404, "not_found")

    def _job(self, method: str, job_id: str) -> httpx.Response:
        job = self.jobs.get(job_id)
        if job is None:
            return _error(404, "not_found")
        if method == "GET":
            return httpx.Response(200, json=job)
        if method == "DELETE":
            if job["status"] in ("queued", "running"):
                return _error(409, "job_active")
            del self.jobs[job_id]
            result = job.get("result") or {}
            self.transcripts.pop(result.get("transcript_id") or "", None)
            for output in result.get("output_file_ids") or []:
                self.files.pop(output, None)
                self.contents.pop(output, None)
            return httpx.Response(204, headers={"Deletion-Receipt": f"receipt-{next(self._receipts)}"})
        return _error(405, "method_not_allowed")

    def _file(self, method: str, file_id: str, *, content: bool) -> httpx.Response:
        if file_id not in self.files:
            return _error(404, "not_found")
        if method == "GET" and content:
            return httpx.Response(200, content=self.contents.get(file_id, b""))
        if method == "GET":
            return httpx.Response(200, json=self.files[file_id])
        if method == "DELETE":
            self.files[file_id]["status"] = "deleted"
            self.contents.pop(file_id, None)
            return httpx.Response(204, headers={"Deletion-Receipt": f"receipt-{next(self._receipts)}"})
        return _error(405, "method_not_allowed")

    def _replayed(self, request: httpx.Request, path: str, create: Any) -> httpx.Response:
        key = request.headers.get("idempotency-key")
        if key and (path, key) in self._replays:
            status, resource = self._replays[(path, key)]
            return httpx.Response(status, json=resource, headers={"Idempotency-Replayed": "true"})
        status, resource = create()
        if key and status < 400:
            self._replays[(path, key)] = (status, resource)
        return httpx.Response(status, json=resource)

    def _create_file(self, request: httpx.Request, body: bytes) -> tuple[int, dict[str, Any]]:
        content_type = request.headers.get("content-type", "")
        boundary = content_type.partition("boundary=")[2].encode()
        content, client_ref, upload = _parse_multipart(body, boundary)
        self.uploads.append(upload)
        file_id = str(uuid.uuid4())
        self.files[file_id] = {"id": file_id, "status": "ready", "size_bytes": len(content), "client_ref": client_ref}
        self.contents[file_id] = content
        return 201, self.files[file_id]

    def _job_request(self, job_type: str, body: bytes) -> dict[str, Any]:
        request = json.loads(body)
        self.job_requests.append({"type": job_type, **request})
        return self._new_job(job_type, request)

    def _new_job(self, job_type: str, request: dict[str, Any]) -> dict[str, Any]:
        job_id = str(uuid.uuid4())
        job = {
            "id": job_id,
            "type": job_type,
            "status": "queued",
            "input_file_id": request.get("file_id"),
            "client_ref": request.get("client_ref"),
            "result": None,
            "error": None,
            "warnings": [],
            "metadata": {},
        }
        self.jobs[job_id] = job
        return job

    def _create_endpoint(self, body: dict[str, Any]) -> httpx.Response:
        url = body.get("url", "")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            return _error(422, "invalid_params", "The URL is not allowed.")
        endpoint_id = str(uuid.uuid4())
        secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
        endpoint = {
            "id": endpoint_id,
            "url": url,
            "events": body.get("events", []),
            "description": body.get("description"),
            "enabled": True,
        }
        self.endpoints[endpoint_id] = endpoint
        self.secrets_by_endpoint[endpoint_id] = secret
        return httpx.Response(201, json={**endpoint, "secret": secret})


def _parse_multipart(body: bytes, boundary: bytes) -> tuple[bytes, str | None, Upload]:
    """The file part's bytes, the ``client_ref`` field and what the upload carried (just enough for the fake)."""
    content = b""
    filename = content_type = None
    fields: dict[str, str] = {}
    for part in body.split(b"--" + boundary):
        head, _, value = part.partition(b"\r\n\r\n")
        value = value.removesuffix(b"\r\n")
        name = _header_param(head, b"name")
        if name is None:
            continue
        if name == "file":
            content = value
            filename = _header_param(head, b"filename")
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-type:"):
                    content_type = line.split(b":", 1)[1].strip().decode()
        else:
            fields[name] = value.decode(errors="replace")
    return content, fields.get("client_ref"), Upload(filename, content_type, fields, len(content))


def _header_param(head: bytes, param: bytes) -> str | None:
    marker = b" " + param + b'="'
    start = head.find(marker)
    if start < 0:
        marker = b";" + param + b'="'
        start = head.find(marker)
    if start < 0:
        return None
    start += len(marker)
    return head[start : head.index(b'"', start)].decode(errors="replace")


@pytest.fixture
def fake_speech(monkeypatch: pytest.MonkeyPatch) -> FakeSpeechService:
    """A fresh fake service; every client the connection service makes talks to it."""
    fake = FakeSpeechService()
    monkeypatch.setattr(speech_connection, "transport_override", fake.transport)
    monkeypatch.setattr(speech_connection, "resolver", fake.resolve)
    return fake
