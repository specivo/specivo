"""A meeting series' rule on the shared recurrence engine: the adapter, validation and expansion.

The series stores the rule parts in ``recurrence`` (the shape
``recurrence.spec_from_mapping`` accepts) and the anchor in ``dtstart`` and
``timezone``. :func:`build_spec` merges them into the engine's
:class:`~specivo.services.recurrence.RecurrenceSpec`; :func:`expand` calls
:func:`~specivo.services.recurrence.expand_occurrences`. No recurrence maths
lives here: wall-clock time across daylight saving, ``count``, ``until`` and
the ``BY*`` parts are the engine's.

A rule is coherent when the engine expands it without an error
(:func:`check`); its message becomes the 422.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.schemas.meeting_series import SeriesRecurrence
from specivo.services.recurrence import RecurrenceSpec, expand_occurrences, spec_from_mapping

#: The window a new or changed rule is expanded over to check it (from its anchor).
_CHECK_WINDOW_DAYS = 400


class RuleHolder(Protocol):
    """What a rule is built from: a series row, or the fields of one being written."""

    dtstart: datetime
    timezone: str
    recurrence: dict[str, Any]


def anchor(value: datetime, zone: str) -> datetime:
    """*value* as an aware instant; a value without an offset is wall-clock time in *zone*."""
    return value if value.tzinfo is not None else value.replace(tzinfo=ZoneInfo(zone))


def wall_clock(value: datetime, zone: str) -> datetime:
    """*value* as the wall-clock time it shows in *zone*, without an offset."""
    return value.astimezone(ZoneInfo(zone)).replace(tzinfo=None)


def in_wall_clock(recurrence: dict[str, Any], zone: str) -> SeriesRecurrence:
    """A stored rule with ``until`` as wall-clock time in *zone* (to re-anchor it in another zone)."""
    rule = SeriesRecurrence.model_validate(recurrence)
    if rule.until is not None and rule.until.tzinfo is not None:
        rule = rule.model_copy(update={"until": wall_clock(rule.until, zone)})
    return rule


def stored(rule: SeriesRecurrence, zone: str) -> dict[str, Any]:
    """The JSON the series keeps for *rule*: no empty parts, ``until`` as an instant (local without an offset)."""
    data = rule.model_dump(exclude_none=True)
    if "until" in data:
        data["until"] = anchor(data["until"], zone)
    return SeriesRecurrence.model_validate(data).model_dump(mode="json", exclude_none=True)


def build_spec(holder: RuleHolder) -> RecurrenceSpec:
    """The engine's spec of *holder*'s rule: its parts, anchored at ``dtstart`` in ``timezone``."""
    parts = SeriesRecurrence.model_validate(holder.recurrence).model_dump(exclude_none=True)
    return spec_from_mapping({**parts, "dtstart": holder.dtstart, "timezone": holder.timezone})


def expand(holder: RuleHolder, start: datetime, end: datetime) -> list[datetime]:
    """The occurrences of *holder* in ``[start, end]`` (both inclusive), sorted, in UTC: the engine's answer."""
    return expand_occurrences(build_spec(holder), start, end)


def is_occurrence(holder: RuleHolder, instant: datetime) -> bool:
    """Whether the rule has an occurrence at exactly *instant*."""
    return expand(holder, instant, instant) == [instant]


def check(holder: RuleHolder) -> None:
    """422 (field ``recurrence``) with the engine's message when it cannot expand the rule."""
    try:
        start = holder.dtstart
        expand(holder, start, start + timedelta(days=_CHECK_WINDOW_DAYS))
    except ValueError as exc:
        raise ValidationError(_("Invalid recurrence rule: %(reason)s") % {"reason": exc}, field="recurrence") from exc
