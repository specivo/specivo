"""Responses that serve stored files: the hardened headers, every answer included, and one 404 for a missing file.

Every route that sends an uploaded file (the generic attachment download and
thumbnail, a meeting's recording) answers with :class:`HardenedFileResponse`:

- the :data:`FILE_HEADERS` (and the route's own, such as ``Cache-Control``)
  are on every answer it gives, also the 416 for a range outside the file and
  the 400 for a malformed ``Range``, which Starlette builds as plain
  responses of its own without the headers given to the file response;
- a file that is gone by the time the answer starts (removed between the
  route's check and the send) is answered with the route's own 404 error,
  rendered like any other error of the app, instead of a 500.
"""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING

import anyio
from fastapi.responses import FileResponse
from starlette.datastructures import MutableHeaders
from starlette.requests import Request

from specivo.core.exceptions import app_error_handler

if TYPE_CHECKING:
    from collections.abc import Mapping

    from starlette.types import Message, Receive, Scope, Send

    from specivo.core.exceptions import AppError

#: Headers of every served file, so an uploaded file can never act as a page of this origin:
#: a polyglot (valid audio and valid HTML at once) opened directly runs in a sandbox with nothing
#: allowed, and other sites cannot embed it. ``X-Content-Type-Options: nosniff`` comes with every
#: response from ``RequestIDMiddleware``; the middleware keeps this CSP instead of the page one.
FILE_HEADERS: dict[str, str] = {
    "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
}

#: Per-reader content (a meeting's recording): no cache keeps it.
NO_STORE_FILE_HEADERS: dict[str, str] = {**FILE_HEADERS, "Cache-Control": "private, no-store"}


def starts_at_zero(range_header: str | None) -> bool:
    """Whether a request reads its file from the first byte: no ``Range``, or one whose first range starts at 0.

    A player reads a recording in many range requests, but every playback or
    download starts with one of these (a seek, a suffix range such as
    ``bytes=-500`` or a resumed download does not), so routes count a
    download once by them. A malformed header is not a start: Starlette
    answers it 400 and sends nothing.
    """
    if range_header is None:
        return True
    unit, _, ranges = range_header.partition("=")
    if unit.strip().lower() != "bytes":
        return False
    start = ranges.split(",", 1)[0].partition("-")[0].strip()
    return start.isdigit() and int(start) == 0


class HardenedFileResponse(FileResponse):
    """A :class:`FileResponse` with its headers on every answer, and *missing* instead of a 500 for a vanished file.

    *headers* default to :data:`FILE_HEADERS`. *missing* is the error the route
    answers for a file it cannot serve (its ``NotFoundError``), so a file
    removed while the request ran is the same 404, body included, as one
    that was already gone.
    """

    def __init__(
        self, path: str | os.PathLike[str], *, missing: AppError, headers: Mapping[str, str] | None = None, **kw: object
    ) -> None:
        self._file_headers = dict(FILE_HEADERS if headers is None else headers)
        self._missing = missing
        super().__init__(path, headers=self._file_headers, **kw)  # type: ignore[arg-type]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def hardened(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for name, value in self._file_headers.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        if self.stat_result is None:
            try:
                found = await anyio.to_thread.run_sync(os.stat, self.path)
            except FileNotFoundError:
                found = None
            if found is None or not stat.S_ISREG(found.st_mode):
                await self._send_missing(scope, receive, send)
                return
            self.stat_result = found
            self.set_stat_headers(found)
        try:
            await super().__call__(scope, receive, hardened)
        except FileNotFoundError:  # removed between the check above and the open
            if started:
                raise
            await self._send_missing(scope, receive, send)

    async def _send_missing(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = await app_error_handler(Request(scope, receive), self._missing)
        await response(scope, receive, send)
