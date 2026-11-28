"""The request handling Specivo's ingest endpoints share (AI usage, agent work activity).

Both contracts read a batch the same way: the body is streamed up to a byte
limit (413 ``batch_too_large``), parsed as JSON (400 ``invalid_json``), checked
for nesting depth and shape (400 ``invalid_batch``), its ``schema`` compared
with the versions the server accepts (400 ``unsupported_schema``), the number
of records compared with the limit (413) and the envelope checked against the
contract's batch schema, leaving the records to the per-record check.
Unknown envelope properties become the batch warning ``unknown_fields``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from jsonschema import Draft202012Validator

from specivo.core.exceptions import AppError
from specivo.core.ingest_contract import Problem, check_schema, too_deep, unknown_fields_warning


def too_large(message: str) -> AppError:
    return AppError(code="batch_too_large", message=message, status_code=413)


def bad_batch(message: str, field: str | None = None, code: str = "invalid_batch") -> AppError:
    return AppError(code=code, message=message, status_code=400, field=field)


async def read_body(request: Request, max_bytes: int) -> bytes:
    """The request body, refused with 413 as soon as it is known to exceed *max_bytes*."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise too_large(f"The body is larger than {max_bytes} bytes")
        except ValueError:
            raise bad_batch("Invalid Content-Length") from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise too_large(f"The body is larger than {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass
class Envelope:
    """A batch whose envelope is valid: its schema version, client and (unchecked) records."""

    schema: str
    client_name: str | None
    client_version: str | None
    records: list[Any]
    warnings: list[Problem] = field(default_factory=list)


def read_envelope(
    raw: bytes, *, supported: tuple[str, ...], max_records: int, validator: Draft202012Validator
) -> Envelope:
    """Parse and check a batch body; raises :class:`AppError` (400, 413) for a body that is not one."""
    try:
        body = json.loads(raw)
    except ValueError, UnicodeDecodeError, RecursionError:
        raise bad_batch("The body is not valid JSON", code="invalid_json") from None
    if too_deep(body):
        raise bad_batch("The body is nested too deeply")
    if not isinstance(body, dict):
        raise bad_batch("The body must be a JSON object")

    schema = body.get("schema")
    if not isinstance(schema, str):
        raise bad_batch("schema is required", "schema")
    if schema not in supported:
        raise AppError(
            code="unsupported_schema",
            message=f"Unsupported schema {schema[:100]!r}; this server accepts {', '.join(supported)}",
            status_code=400,
            field="schema",
            details={"supported": list(supported)},
        )
    sent = body.get("records")
    if isinstance(sent, list) and len(sent) > max_records:
        raise too_large(f"A batch holds at most {max_records} records")

    # The envelope against the batch schema; the records are checked one by one.
    unknown, problem = check_schema(validator, body, skip=lambda path: len(path) >= 2 and path[0] == "records")
    if problem is not None:
        raise bad_batch(problem.message.replace("the record", "the batch"), problem.field)
    client = body["client"]
    return Envelope(
        schema=schema,
        client_name=client["name"].strip() or None,
        client_version=(client.get("version") or "").strip() or None,
        records=body["records"],  # an array: the batch schema checked it
        warnings=[unknown_fields_warning(unknown)] if unknown else [],
    )
