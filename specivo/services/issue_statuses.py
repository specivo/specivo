"""The status an issue, a recurring template or a list filter names.

- :func:`require_status`: the status an issue or a recurring template names
  must exist (422 naming the field, never a database error). Checked before
  the workflow judges the status and before anything is written, on every
  path that takes a status from a caller: a new issue, a recurring template
  and an issue update.
- :func:`resolve_status_filter`: a list filter's status (an id or a name) as
  a status id, shared by every list that takes one (the issue list over REST,
  the web pages and MCP, the boards and the timeline). An id is an ``int4``:
  a number beyond it is a 422, never an overflow in the driver.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.lookups import IssueStatus

#: The digits of the largest status id (an ``int4``).
_MAX_ID_DIGITS = len(str(MAX_DB_INT))


async def require_status(session: AsyncSession, status_id: int, *, field: str = "status_id") -> None:
    """Refuse (422 on *field*) a status that does not exist."""
    if await session.scalar(select(IssueStatus.id).where(IssueStatus.id == status_id)) is None:
        raise ValidationError(_("Unknown status"), field=field)


def _status_id(value: str | int) -> int | None:
    """*value* as a status id when it is one (an int, or ASCII digits); None for a name.

    422 (``status``) for a number no ``int4`` id can hold, so it never reaches the database.
    """
    if isinstance(value, int):
        number = value
    else:
        text = value.strip()
        if not (text.isascii() and text.isdigit()):
            return None
        if len(text) > _MAX_ID_DIGITS:
            raise _out_of_range()
        number = int(text)
    if not 0 <= number <= MAX_DB_INT:
        raise _out_of_range()
    return number


def _out_of_range() -> ValidationError:
    return ValidationError(
        message=_("Status id must be between 0 and {largest}").format(largest=MAX_DB_INT), field="status"
    )


async def resolve_status_filter(session: AsyncSession, value: str | int) -> int:
    """Resolve a status filter value to a concrete status id.

    Accepts a numeric status id (ASCII digits, at most the largest ``int4``) or
    a status name (case-insensitive, surrounding whitespace ignored). The
    sentinels ``open``, ``closed`` and ``all`` are handled by the caller and
    never reach this function.

    Raises ``ValidationError`` (``status``) for an id out of range and for a
    value that matches no known status: an unrecognised filter must fail
    loudly rather than silently widen the result set to every issue.
    """
    number = _status_id(value)
    if number is not None:
        return number

    name = str(value).strip()
    if not name.isprintable():
        # A control character (a NUL byte) names no status, and PostgreSQL refuses it in a text value.
        raise await _unknown(session, name)
    result = await session.execute(select(IssueStatus).where(func.lower(IssueStatus.name) == name.lower()))
    status = result.scalars().first()
    if status is not None:
        return status.id
    raise await _unknown(session, value)


async def _unknown(session: AsyncSession, value: str | int) -> ValidationError:
    """The 422 for a filter that names no status, listing the statuses that exist."""
    known_result = await session.execute(select(IssueStatus.name).order_by(IssueStatus.position))
    known = ", ".join(known_result.scalars().all())
    return ValidationError(
        message=_(
            "Unknown status filter '{value}'. Use 'open', 'closed', 'all', a status id, or one of: {known}"
        ).format(value=value, known=known),
        field="status",
    )
