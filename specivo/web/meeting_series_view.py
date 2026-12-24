"""How the meeting series pages say a series' rule and show its occurrences: formatting only, no reads.

- :func:`rule_text` says the rule in words, in the reader's language: "Every
  2 weeks on Monday and Thursday at 10:00 (Asia/Bangkok), 10 times". The
  time is the series' own wall-clock time, with its zone named, since the
  rule repeats at that time in that zone; the occurrences below it are in
  the reader's zone (:func:`occurrence_rows`).
- :func:`occurrence_rows` gives each occurrence its time for the reader
  (``meeting_view.when_at``: the reader's zone, the series' own in brackets
  when it is another) and what can be done with it.
- :func:`off_rule_rows` gives each prepared meeting the rule no longer has
  (``meeting_series_off_rule``) its time for the reader and whether the page
  offers Delete for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from babel.dates import get_day_names

from specivo.core.i18n import LOCALE_ERRORS, format_date, get_locale, ngettext, recipient_timezone
from specivo.core.i18n import gettext as _
from specivo.services.meeting_series_off_rule import can_delete
from specivo.web.meeting_view import When, date_tile_at, when, when_at
from specivo.web.recurrence_phrases import (
    days_frame,
    nth_weekday_fallback,
    nth_weekday_phrase,
    set_position_phrase,
    weekday_phrase,
)

if TYPE_CHECKING:
    from specivo.models.meeting import Meeting
    from specivo.schemas.meeting_series import AgendaOut, MeetingSeriesOut, OccurrenceOut

#: The weekday codes of a rule, Monday first.
WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _day_name(code: str) -> str:
    """The weekday of a ``byday`` token (``MO``, ``2TU``, ``-1FR``) in the reader's language."""
    day = code[-2:]
    if day not in WEEKDAYS:
        return code
    try:
        names = get_day_names("wide", locale=get_locale())
    except LOCALE_ERRORS:
        names = get_day_names("wide", locale="en")
    return str(names[WEEKDAYS.index(day)])


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return _("%(items)s and %(last)s") % {"items": ", ".join(items[:-1]), "last": items[-1]}


def _every(freq: str, interval: int) -> str:
    if freq == "daily":
        return ngettext("Every day", "Every %(count)s days", interval) % {"count": interval}
    if freq == "weekly":
        return ngettext("Every week", "Every %(count)s weeks", interval) % {"count": interval}
    if freq == "monthly":
        return ngettext("Every month", "Every %(count)s months", interval) % {"count": interval}
    return ngettext("Every year", "Every %(count)s years", interval) % {"count": interval}


def _nth_weekday(position: int, code: str) -> str:
    """``(2, "TU")`` as "the second Tuesday"; a position without its own phrase is said by number."""
    phrase = nth_weekday_phrase(position, code)
    return phrase if phrase is not None else nth_weekday_fallback(position, _day_name(code))


def _weekday_token(token: str) -> str:
    """``MO`` as "Monday", ``2TU`` as "the second Tuesday", worded for the frame "on ..."."""
    day = token[-2:]
    if day not in WEEKDAYS:
        return token
    prefix = token[:-2]
    if not prefix:
        return weekday_phrase(day)
    if not prefix.lstrip("+-").isdigit():
        return token
    return _nth_weekday(int(prefix), day)


def _monthdays(monthdays: list[int]) -> str:
    days = _join([_("the last day") if d == -1 else str(d) for d in monthdays])
    return ngettext("on day %(days)s", "on days %(days)s", len(monthdays)) % {"days": days}


def _parts(rule: dict[str, Any], name: str) -> list[Any]:
    return list(rule.get(name) or [])


def _nth_weekdays(byday: list[str], positions: list[int]) -> str:
    """``bysetpos`` over the weekdays: "the second Tuesday", or "the last of Monday and Friday"."""
    # bysetpos picks from the set of weekdays, so an ordinal prefix on a token adds nothing here.
    days = [d[-2:] for d in byday]
    if len(days) == 1 and days[0] in WEEKDAYS:
        items = [_nth_weekday(p, days[0]) for p in positions]
    else:
        names = _join([_day_name(d) for d in days])
        items = [set_position_phrase(p, names) for p in positions]
    return days_frame(_join(items))


def _days_part(rule: dict[str, Any]) -> str:
    """ "on Monday and Thursday", "on the second Tuesday", "on day 1 and 15", or "" for the start's day."""
    byday = [str(d) for d in _parts(rule, "byday")]
    positions = [int(p) for p in _parts(rule, "bysetpos")]
    monthdays = [int(d) for d in _parts(rule, "bymonthday")]
    if byday:
        if positions:
            return _nth_weekdays(byday, positions)
        return days_frame(_join([_weekday_token(t) for t in byday]))
    return _monthdays(monthdays) if monthdays else ""


def _end_part(rule: dict[str, Any], zone: str) -> str:
    count = rule.get("count")
    if count:
        return ngettext("once", "%(count)s times", int(count)) % {"count": count}
    until = rule.get("until")
    if until:
        moment = datetime.fromisoformat(str(until)) if not isinstance(until, datetime) else until
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return _("until %(date)s") % {"date": format_date(moment.astimezone(recipient_timezone(zone)), "yMMMd")}
    return ""


def rule_text(out: MeetingSeriesOut) -> str:
    """The series' rule in words, at its own wall-clock time and zone (see the module docstring)."""
    rule = out.recurrence.model_dump(mode="json", exclude_none=True)
    local = out.dtstart.astimezone(recipient_timezone(out.timezone))
    parts = [_every(rule["freq"], int(rule.get("interval") or 1))]
    days = _days_part(rule)
    if days:
        parts.append(days)
    parts.append(_("at %(time)s (%(zone)s)") % {"time": local.strftime("%H:%M"), "zone": out.timezone})
    text = " ".join(parts)
    end = _end_part(rule, out.timezone)
    return f"{text}, {end}" if end else text


@dataclass(frozen=True, slots=True)
class OccurrenceRow:
    """One occurrence of the series page: its time for the reader and what it offers."""

    at: str
    when: When
    tile: tuple[str, str]
    status: str
    meeting_number: int | None
    #: Taken by a meeting the reader may not open: listed, without a number or controls.
    hidden: bool

    @property
    def cancelled(self) -> bool:
        return self.status == "cancelled"

    @property
    def can_prepare(self) -> bool:
        """Prepare opens the meeting: offered unless the occurrence is cancelled or hidden."""
        return not self.hidden and not self.cancelled

    @property
    def can_cancel(self) -> bool:
        return not self.hidden and not self.cancelled and self.status != "held"


def occurrence_at_value(at: datetime) -> str:
    """An occurrence as the forms and links of the page post it: UTC, ISO 8601 with ``Z``."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def occurrence_rows(items: list[OccurrenceOut], series_zone: str, reader_zone: str | None) -> list[OccurrenceRow]:
    """The page's rows of *items*, in the reader's zone with the series' own beside it."""
    rows = []
    for item in items:
        hidden = item.materialised and item.meeting_number is None
        rows.append(
            OccurrenceRow(
                at=occurrence_at_value(item.occurrence_at),
                when=when_at(item.starts_at, item.ends_at, series_zone, reader_zone),
                tile=date_tile_at(item.starts_at, reader_zone),
                status=item.status or ("" if not item.materialised else "scheduled"),
                meeting_number=item.meeting_number,
                hidden=hidden,
            )
        )
    return rows


@dataclass(frozen=True, slots=True)
class OffRuleRow:
    """A prepared meeting the series' rule no longer has, as the series page's notice lists it."""

    number: int
    title: str
    when: When
    tile: tuple[str, str]
    #: Nothing recorded or imported would go with it (the reader still needs ``delete_meetings``).
    deletable: bool


def off_rule_rows(meetings: list[Meeting], reader_zone: str | None) -> list[OffRuleRow]:
    """The notice's rows of *meetings*, in the reader's zone with the meeting's own beside it."""
    return [
        OffRuleRow(
            number=m.number,
            title=m.title,
            when=when(m, reader_zone),
            tile=date_tile_at(m.starts_at, reader_zone),
            deletable=can_delete(m),
        )
        for m in meetings
    ]


def agenda_when(agenda: AgendaOut | None, series_zone: str, reader_zone: str | None) -> When | None:
    """The time of the occurrence an agenda is for, in the reader's zone with the series' own beside it."""
    if agenda is None or agenda.occurrence_at is None:
        return None
    return when_at(agenda.occurrence_at, None, series_zone, reader_zone)


def occurrence_param(raw: str) -> datetime | None:
    """An occurrence as a link or form gives it (ISO 8601, ``Z`` allowed); None for "", ValueError for junk.

    Only years 1970 to 2200 are read, so the zone arithmetic after it cannot overflow.
    """
    if not raw:
        return None
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if not 1970 <= value.year <= 2200:
        raise ValueError(raw)
    return value
