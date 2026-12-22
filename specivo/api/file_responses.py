"""Responses that serve stored files: the hardened headers, every answer included, and one 404 for a missing file.

Every route that sends an uploaded file (the generic attachment download and
thumbnail, a meeting's recording) answers with :class:`HardenedFileResponse`:

- the :data:`FILE_HEADERS` (and the route's own, such as ``Cache-Control``)
  are on every answer it gives, also the 416 for a range outside the file and
  the 400 for a malformed ``Range``, which Starlette builds as plain
  responses of its own without the headers given to the file response;
- the file is opened before anything is sent and served from that open
  file: one removed before the open is answered with the route's own 404
  error, rendered like any other error of the app, instead of a 500 or a
  cut-off 200; one removed after it is still sent whole;
- a route may give it a *hold*: something the answer keeps (a per-user
  stream slot, renewed while it is kept) from before its first byte until
  its last is sent, it fails, or the client goes away. Starlette's file
  response watches for ``http.disconnect`` while it sends and stops there,
  so a client that leaves mid-body ends the hold too.
"""

from __future__ import annotations

import os
import stat
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

import anyio
from fastapi.responses import FileResponse
from starlette.datastructures import MutableHeaders
from starlette.requests import Request

from specivo.core.exceptions import app_error_handler

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping
    from contextlib import AbstractAsyncContextManager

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


class HardenedFileResponse(FileResponse):
    """A :class:`FileResponse` with its headers on every answer, and *missing* instead of a 500 for a vanished file.

    *headers* default to :data:`FILE_HEADERS`. *missing* is the error the route
    answers for a file it cannot serve (its ``NotFoundError``). *hold*, when
    given, is entered around the whole answer, whichever it is (see the
    module docstring).

    The file is opened before anything is sent, and every part of the answer
    is read from that open file (its size and dates from ``fstat``). So a
    file removed before the open is the route's 404, body included, as one
    that was already gone; one removed after it is still sent whole (an
    open file stays readable); and nothing is ever started and then cut off
    because the file went.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        missing: AppError,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        filename: str | None = None,
        content_disposition_type: str = "attachment",
        hold: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ) -> None:
        self._file_headers = dict(FILE_HEADERS if headers is None else headers)
        self._missing = missing
        self._hold = hold
        self._handle: anyio.AsyncFile[bytes] | None = None
        super().__init__(
            path,
            headers=self._file_headers,
            media_type=media_type,
            filename=filename,
            content_disposition_type=content_disposition_type,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with AsyncExitStack() as stack:
            if self._hold is not None:
                await stack.enter_async_context(self._hold())
            await self._serve(scope, receive, send)

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def hardened(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self._file_headers.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        try:
            handle = await anyio.open_file(self.path, mode="rb")
        except OSError:
            await self._send_missing(scope, receive, send)
            return
        try:
            found = await anyio.to_thread.run_sync(os.fstat, handle.wrapped.fileno())
            if not stat.S_ISREG(found.st_mode):
                await self._send_missing(scope, receive, send)
                return
            self.stat_result = found
            self.set_stat_headers(found)
            self._handle = handle
            # Sent from the open file only: a server's ``pathsend`` would open the path again.
            scope = {
                **scope,
                "extensions": {k: v for k, v in scope.get("extensions", {}).items() if k != "http.response.pathsend"},
            }
            await super().__call__(scope, receive, hardened)
        finally:
            self._handle = None
            with anyio.CancelScope(shield=True):
                await handle.aclose()

    @asynccontextmanager
    async def _open_file(self) -> AsyncIterator[anyio.AsyncFile[bytes]]:
        """The file opened in :meth:`__call__`, positioned by the caller; closed there, not here."""
        if self._handle is None:
            raise FileNotFoundError(self.path)
        yield self._handle

    async def _send_missing(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = await app_error_handler(Request(scope, receive), self._missing)
        await response(scope, receive, send)
