"""HTTP client of a Specivo Speech service's ``/v1`` API.

One :class:`SpeechClient` per unit of work (``async with SpeechClient(...) as
client``). It knows the calls Specivo makes (SPECIVOVOICE wiki
``specivo-speech-design-use-from-specivo``, sections 2 and 3): capabilities,
upload a file (streamed), create a transcription, conversion or edit job, read
a job, a transcript or a file's content, delete a job or a file, and register
or delete a webhook endpoint.

**Errors are typed.** :class:`SpeechApiError` is an answer of the service
(status, its ``error.code`` and ``message``, ``retryable``, ``Retry-After``,
``request_id``); :class:`SpeechUnreachableError` a connection that failed or
timed out; :class:`SpeechProtocolError` an answer that is not what ``/v1``
promises (a redirect, a body too large, JSON that is not an object). None of
them, and no log line here, ever holds the API key.

**Retries.** ``429``, ``503`` and ``504`` are retried with back-off (the
service's ``Retry-After`` when it sends one, capped by the policy; a longer
wait is left to the caller and raised), and so are connection errors, but only
for calls that are safe to repeat: reads, deletes and creates that carry an
``Idempotency-Key``. Every create of a file or a job carries one (a fresh UUID
unless the caller passes its own, which it should store to retry later). A
webhook endpoint create takes no key (its secret is shown once), so it is
retried only after a ``429`` or ``503`` (the service did not run it), never
after a timeout or a ``504``.

**Redirects are never followed**, so the key is never sent to another host.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Self

import httpx

from specivo.core.error_text import describe_error
from specivo.services.speech.capabilities import CapabilitiesError, parse_capabilities
from specivo.services.speech.transport import BlockedTargetError

logger = logging.getLogger(__name__)

__all__ = [
    "DeletionResult",
    "RetryPolicy",
    "SpeechApiError",
    "SpeechClient",
    "SpeechError",
    "SpeechProtocolError",
    "SpeechUnreachableError",
    "StreamFactory",
]

USER_AGENT = "specivo-speech-client/1"
#: The most bytes read from an ordinary JSON answer (capabilities, a job, an endpoint).
JSON_LIMIT_BYTES = 1024 * 1024
#: The most bytes read from a transcript (the service renders at most 32 MB of JSON).
TRANSCRIPT_LIMIT_BYTES = 64 * 1024 * 1024
#: The most bytes read from an error answer.
ERROR_LIMIT_BYTES = 64 * 1024
#: The longest service message kept on an error.
MESSAGE_MAX = 300
#: The longest wait for a connection to open, whatever the read timeout.
CONNECT_TIMEOUT_SECONDS = 10.0

RETRY_STATUSES = frozenset({429, 503, 504})
#: Statuses after which the service did not run the request: safe to retry even without an idempotency key.
_NOT_RUN_STATUSES = frozenset({429, 503})
#: Ids of the service are UUIDs; anything else never reaches a URL path.
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
#: An idempotency key: printable ASCII, 1 to 200 characters (the service's rule).
_IDEMPOTENCY_RE = re.compile(r"^[\x21-\x7e]{1,200}$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_CLIENT_REF_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")

#: Returns a fresh stream of the bytes to upload; called again for each retry.
StreamFactory = Callable[[], AsyncIterator[bytes]]


class SpeechError(Exception):
    """Any failure of a call to the speech service. ``code`` is a short, stable reason."""

    code = "speech_error"

    def as_dict(self) -> dict[str, Any]:
        """The failure as stored and shown to an administrator (no key, no request body)."""
        return {"status": None, "code": self.code, "message": str(self)}


class SpeechUnreachableError(SpeechError):
    """The service could not be reached, or did not answer in time."""

    code = "unreachable"


class SpeechBlockedTargetError(SpeechError):
    """The service's host is, or resolves to, an address Specivo does not send to (nothing was sent)."""

    code = "blocked_address"


class SpeechProtocolError(SpeechError):
    """The service answered something the ``/v1`` contract does not allow."""

    code = "bad_response"


class SpeechApiError(SpeechError):
    """An error answer of the service: its status and ``error`` object."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after
        self.request_id = request_id
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "code": self.code, "message": str(self), "request_id": self.request_id}


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How often and how long to wait before repeating a call the service could not take now."""

    attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0

    def delay(self, attempt: int, retry_after: float | None) -> float | None:
        """Seconds to wait before attempt ``attempt + 1``; ``None`` when the service asked for longer than allowed."""
        if retry_after is not None:
            return retry_after if retry_after <= self.max_delay else None
        return float(min(self.max_delay, self.base_delay * 2.0**attempt))


@dataclass(frozen=True, slots=True)
class DeletionResult:
    """What a delete answered: the service's deletion receipt id, when it sent one."""

    receipt_id: str | None


def _clean(text: object, limit: int = MESSAGE_MAX) -> str:
    return _CONTROL_RE.sub(" ", str(text)).strip()[:limit]


def _check_id(value: str, what: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"not a valid {what} id")
    return value


#: ASCII digits only: ``str.isdigit`` also takes superscripts, which ``int`` and ``float`` refuse.
_DIGITS = re.compile(r"[0-9]{1,15}")


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    raw = raw.strip()
    if _DIGITS.fullmatch(raw):
        return float(raw)
    try:
        moment = parsedate_to_datetime(raw)
    except TypeError, ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def _api_error(response: httpx.Response, body: bytes) -> SpeechApiError:
    """The typed error of an error answer; the service's ``error`` object when the body has one."""
    status = response.status_code
    payload: Any = None
    try:
        payload = json.loads(body) if body else None
    except ValueError, UnicodeDecodeError, RecursionError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        message = f"The service answered {status}"
        return SpeechApiError(status, f"http_{status}", message, retry_after=_retry_after(response))
    details = error.get("details")
    request_id = payload.get("request_id")
    return SpeechApiError(
        status,
        _clean(error.get("code") or f"http_{status}", 64),
        _clean(error.get("message") or f"The service answered {status}"),
        retryable=bool(error.get("retryable")),
        retry_after=_retry_after(response),
        request_id=_clean(request_id, 100) if isinstance(request_id, str) else None,
        details=details if isinstance(details, dict) else None,
    )


async def _read_capped(response: httpx.Response, limit: int) -> bytes:
    declared = response.headers.get("content-length")
    if declared and _DIGITS.fullmatch(declared) and int(declared) > limit:
        raise SpeechProtocolError("The service's answer is larger than Specivo reads")
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        buffer += chunk
        if len(buffer) > limit:
            raise SpeechProtocolError("The service's answer is larger than Specivo reads")
    return bytes(buffer)


def _object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except ValueError, UnicodeDecodeError, RecursionError:
        raise SpeechProtocolError("The service's answer is not JSON") from None
    if not isinstance(value, dict):
        raise SpeechProtocolError("The service's answer is not a JSON object")
    return value


def _idempotency_key(value: str | None) -> str:
    key = value or str(uuid.uuid4())
    if not _IDEMPOTENCY_RE.fullmatch(key):
        raise ValueError("an idempotency key is 1 to 200 printable ASCII characters")
    return key


async def _multipart(
    boundary: str, fields: Mapping[str, str], filename: str, content_type: str, chunks: AsyncIterator[bytes]
) -> AsyncIterator[bytes]:
    """A ``multipart/form-data`` body whose file part is streamed from *chunks* as it comes."""
    for name, value in fields.items():
        yield f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
    yield (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()
    async for chunk in chunks:
        if chunk:
            yield chunk
    yield f"\r\n--{boundary}--\r\n".encode()


@dataclass(slots=True)
class _Call:
    """One request as the retry loop needs it: rebuilt for every attempt."""

    method: str
    path: str
    idempotent: bool
    json_body: Any = None
    params: Mapping[str, str] | None = None
    headers: Mapping[str, str] | None = None
    content: Callable[[], AsyncIterator[bytes]] | None = None
    timeout: httpx.Timeout | None = None


class SpeechClient:
    """A connection to one speech service with one API key (see the module docstring)."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
        transfer_timeout: float = 600.0,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._transport = transport
        self._timeout = httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT_SECONDS, timeout))
        self._transfer_timeout = httpx.Timeout(transfer_timeout, connect=min(CONNECT_TIMEOUT_SECONDS, timeout))
        self._retry = retry or RetryPolicy()
        self._sleep = sleep
        self._http: httpx.AsyncClient | None = None

    def __repr__(self) -> str:
        return f"<SpeechClient {self._base_url}>"

    async def __aenter__(self) -> Self:
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {self._api_key}", "User-Agent": USER_AGENT},
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
        )
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # -- the calls ------------------------------------------------------------------------------

    async def capabilities(self) -> dict[str, Any]:
        """``GET /v1/capabilities``: models, languages, features and limits, reduced to the known, bounded fields."""
        raw = await self._json(_Call("GET", "/v1/capabilities", idempotent=True))
        try:
            return parse_capabilities(raw)
        except CapabilitiesError as exc:
            raise SpeechProtocolError(str(exc)) from None

    async def upload_file(
        self,
        open_stream: StreamFactory,
        *,
        filename: str = "recording.bin",
        content_type: str = "application/octet-stream",
        client_ref: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """``POST /v1/files``, the bytes streamed from ``open_stream()`` (called again on a retry).

        Only a generic part file name and the opaque ``client_ref`` go with the
        bytes: the service stores no original name (the ``filename`` field is
        never sent).
        """
        if not _FILENAME_RE.fullmatch(filename):
            raise ValueError("the upload's file name is a generic name such as recording.webm")
        if not _CONTENT_TYPE_RE.fullmatch(content_type):
            raise ValueError("not a media type")
        fields: dict[str, str] = {}
        if client_ref is not None:
            if not _CLIENT_REF_RE.fullmatch(client_ref):
                raise ValueError("client_ref is 1 to 200 letters, digits or . _ : -")
            fields["client_ref"] = client_ref
        boundary = f"specivo-{uuid.uuid4().hex}"
        call = _Call(
            "POST",
            "/v1/files",
            idempotent=True,
            headers={
                "Idempotency-Key": _idempotency_key(idempotency_key),
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            content=lambda: _multipart(boundary, fields, filename, content_type, open_stream()),
            timeout=self._transfer_timeout,
        )
        return await self._json(call)

    async def create_transcription(self, body: Mapping[str, Any], *, idempotency_key: str | None = None) -> dict:
        """``POST /v1/transcriptions`` (JSON): 202 with the job."""
        return await self._create("/v1/transcriptions", body, idempotency_key)

    async def create_conversion(self, body: Mapping[str, Any], *, idempotency_key: str | None = None) -> dict:
        """``POST /v1/conversions``: 202 with the job."""
        return await self._create("/v1/conversions", body, idempotency_key)

    async def create_edit(self, body: Mapping[str, Any], *, idempotency_key: str | None = None) -> dict:
        """``POST /v1/edits``: 202 with the job."""
        return await self._create("/v1/edits", body, idempotency_key)

    async def get_job(self, job_id: str) -> dict[str, Any]:
        """``GET /v1/jobs/{id}``."""
        return await self._json(_Call("GET", f"/v1/jobs/{_check_id(job_id, 'job')}", idempotent=True))

    async def get_transcript(
        self, transcript_id: str, *, fmt: str = "json", params: Mapping[str, str] | None = None
    ) -> dict[str, Any] | str:
        """``GET /v1/transcripts/{id}``: the canonical JSON, or an export's text (``vtt``, ``srt``, ``txt``)."""
        if fmt not in ("json", "vtt", "srt", "txt"):
            raise ValueError("unknown transcript format")
        query = {**(params or {}), "format": fmt}
        call = _Call("GET", f"/v1/transcripts/{_check_id(transcript_id, 'transcript')}", idempotent=True, params=query)
        raw = await self._read(call, TRANSCRIPT_LIMIT_BYTES)
        if fmt == "json":
            return _object(raw)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise SpeechProtocolError("The transcript is not UTF-8 text") from None

    @asynccontextmanager
    async def file_content(self, file_id: str) -> AsyncIterator[AsyncIterator[bytes]]:
        """``GET /v1/files/{id}/content``, streamed: ``async with client.file_content(i) as chunks``."""
        call = _Call(
            "GET",
            f"/v1/files/{_check_id(file_id, 'file')}/content",
            idempotent=True,
            params={"redirect": "false"},
            timeout=self._transfer_timeout,
        )
        response = await self._send(call)
        try:
            yield response.aiter_bytes()
        finally:
            await response.aclose()

    async def delete_job(self, job_id: str) -> DeletionResult:
        """``DELETE /v1/jobs/{id}`` (``409 job_active`` while it runs)."""
        return await self._delete(f"/v1/jobs/{_check_id(job_id, 'job')}")

    async def delete_file(self, file_id: str) -> DeletionResult:
        """``DELETE /v1/files/{id}``."""
        return await self._delete(f"/v1/files/{_check_id(file_id, 'file')}")

    async def register_webhook_endpoint(
        self, url: str, events: list[str], *, description: str | None = None
    ) -> dict[str, Any]:
        """``POST /v1/webhook-endpoints``: 201 with the endpoint and its signing secret (shown only here)."""
        body: dict[str, Any] = {"url": url, "events": list(events)}
        if description:
            body["description"] = description
        return await self._json(_Call("POST", "/v1/webhook-endpoints", idempotent=False, json_body=body))

    async def delete_webhook_endpoint(self, endpoint_id: str) -> bool:
        """``DELETE /v1/webhook-endpoints/{id}``; False when the service no longer had it."""
        try:
            await self._delete(f"/v1/webhook-endpoints/{_check_id(endpoint_id, 'endpoint')}")
        except SpeechApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    # -- plumbing -------------------------------------------------------------------------------

    async def _create(self, path: str, body: Mapping[str, Any], idempotency_key: str | None) -> dict[str, Any]:
        call = _Call(
            "POST",
            path,
            idempotent=True,
            json_body=dict(body),
            headers={"Idempotency-Key": _idempotency_key(idempotency_key)},
        )
        return await self._json(call)

    async def _delete(self, path: str) -> DeletionResult:
        response = await self._send(_Call("DELETE", path, idempotent=True))
        receipt = response.headers.get("deletion-receipt")
        await response.aclose()
        return DeletionResult(receipt_id=_clean(receipt, 100) if receipt else None)

    async def _json(self, call: _Call) -> dict[str, Any]:
        return _object(await self._read(call, JSON_LIMIT_BYTES))

    async def _read(self, call: _Call, limit: int) -> bytes:
        response = await self._send(call)
        try:
            return await _read_capped(response, limit)
        except httpx.HTTPError as exc:
            raise SpeechUnreachableError(f"The answer of the service broke off ({describe_error(exc)})") from None
        finally:
            await response.aclose()

    def _request(self, call: _Call) -> httpx.Request:
        http = self._client()
        kwargs: dict[str, Any] = {"params": call.params, "headers": call.headers}
        if call.content is not None:
            kwargs["content"] = call.content()
        elif call.json_body is not None:
            kwargs["json"] = call.json_body
        if call.timeout is not None:
            kwargs["timeout"] = call.timeout
        return http.build_request(call.method, call.path, **kwargs)

    async def _send(self, call: _Call) -> httpx.Response:
        """Send *call*, retrying what may be retried; a 2xx response (streamed: the caller closes it)."""
        attempt = 0
        while True:
            try:
                response = await self._http_send(call)
            except BlockedTargetError as exc:
                raise SpeechBlockedTargetError(str(exc)) from None
            except httpx.TransportError as exc:
                if not await self._may_retry_transport(call, exc, attempt):
                    raise SpeechUnreachableError(
                        f"The speech service could not be reached ({describe_error(exc)})"
                    ) from None
                attempt += 1
                continue
            if response.is_success:
                return response
            if await self._may_retry_status(call, response, attempt):
                attempt += 1
                continue
            raise await self._failure(response)

    async def _http_send(self, call: _Call) -> httpx.Response:
        request = self._request(call)
        return await self._client().send(request, stream=True)

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            raise RuntimeError("SpeechClient is used outside 'async with'")
        return self._http

    async def _may_retry_transport(self, call: _Call, exc: httpx.TransportError, attempt: int) -> bool:
        safe = call.idempotent or isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
        if not safe or attempt + 1 >= self._retry.attempts:
            return False
        delay = self._retry.delay(attempt, None)
        logger.info("Speech service %s %s failed (%s); retrying", call.method, call.path, describe_error(exc))
        await self._sleep(delay or 0)
        return True

    async def _may_retry_status(self, call: _Call, response: httpx.Response, attempt: int) -> bool:
        status = response.status_code
        if status not in RETRY_STATUSES or attempt + 1 >= self._retry.attempts:
            return False
        if not call.idempotent and status not in _NOT_RUN_STATUSES:
            return False
        delay = self._retry.delay(attempt, _retry_after(response))
        if delay is None:
            return False
        await response.aclose()
        logger.info("Speech service %s %s answered %d; retrying in %.1f s", call.method, call.path, status, delay)
        await self._sleep(delay)
        return True

    async def _failure(self, response: httpx.Response) -> SpeechError:
        try:
            if response.is_redirect:
                return SpeechProtocolError("The service answered with a redirect, which Specivo does not follow")
            try:
                body = await _read_capped(response, ERROR_LIMIT_BYTES)
            except SpeechProtocolError, httpx.HTTPError:
                body = b""
            return _api_error(response, body)
        finally:
            await response.aclose()
