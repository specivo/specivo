"""Name an error for a log line without quoting what it carried.

A broad ``except`` that logs and carries on must not write secrets into the
log. The text of an exception is the risky part: a database error quotes the
statement's parameters (a typed login, an email address, a token hash), and a
third-party library may put its input into the message. :func:`describe_error`
gives the class, plus the SQLSTATE of a database error and the ``code`` of an
:class:`~specivo.core.exceptions.AppError`, which are fixed identifiers.
"""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError

from specivo.core.exceptions import AppError


def describe_error(exc: BaseException) -> str:
    """Name an error without its message, which can quote the content being written.

    A database error's message includes the statement's parameters, so only its
    class and SQLSTATE are given. Our own :class:`AppError` adds its ``code``
    (a fixed identifier, never content). Log the full exception at DEBUG if
    needed.
    """
    name = type(exc).__name__
    if isinstance(exc, AppError):
        return f"{name} ({exc.code})"
    if isinstance(exc, DBAPIError):
        orig = exc.orig
        code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        inner = type(orig).__name__ if orig is not None else None
        detail = ", ".join(part for part in (inner, f"SQLSTATE {code}" if code else None) if part)
        return f"{name} ({detail})" if detail else name
    return name
