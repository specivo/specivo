"""A recurrence rule as an iCalendar ``RRULE``: the mapping, and when RRULE cannot say it.

Pure and DB-free, like :mod:`specivo.services.recurrence`. The feed writes a
recurring pattern as **one** event whose ``RRULE`` a calendar application
expands itself; this module decides whether that gives the same dates as the
engine (:func:`~specivo.services.recurrence.expand_occurrences`) and, when it
does, builds the parts.

**Fallback.** RRULE has no word for three things the engine does, so such a
pattern is exported as single events instead (:func:`fallback_reason`):

- ``working_day_adjustment`` other than ``none`` (occurrences move off
  weekends and holidays after the rule is expanded);
- ``anchor_mode = flexible`` (the next date follows the last completion);
- ``rrule_raw`` outside the subset below (any part but ``FREQ``,
  ``INTERVAL``, ``BYDAY``, ``BYMONTHDAY``, ``BYMONTH``, ``BYSETPOS``,
  ``COUNT``, ``UNTIL``, ``WKST``, or a value this module does not read).

A stored ``holiday_calendar`` alone does not force it: the engine reads
holidays only while it adjusts to working days.

**Restart.** The event starts at the first occurrence not yet generated (and
not skipped), not at the pattern's anchor: earlier occurrences are issues
already. Starting at a real occurrence keeps the ``INTERVAL`` phase, the
``BYSETPOS`` sets and the weekday of a rule without ``BYDAY``.

**End.** The engine's ``COUNT`` does not count skipped occurrences, and
RFC 5545's does; and a restart changes what any count means. So a finite rule
always ends with ``UNTIL``: the last occurrence the engine gives for a
``COUNT`` (found by expanding it), or the pattern's own ``until`` (the last
day whose occurrence the engine keeps, for an all-day event; the instant in
UTC, for a timed one).

**Exceptions.** Skipped occurrences and those generated out of order (after
the first one exported) become ``EXDATE``\\ s, up to the export's end. A skip only while the rule
still produces its instant: a skip left over from before an edit (the anchor
time moved, say) would otherwise hide the real occurrence of its day.

For an all-day event the dates are the occurrences' days in the pattern's
zone; for a timed event (meeting series, later) the instants with a
``TZID``. :func:`export_rule` answers both.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from specivo.services.recurrence import RecurrenceSpec, expand_occurrences

#: Why a rule falls back to single events.
FALLBACK_WORKING_DAYS = "working_day_adjustment"
FALLBACK_FLEXIBLE = "flexible_anchor"
FALLBACK_RAW = "rrule_raw"

_FREQS = frozenset({"DAILY", "WEEKLY", "MONTHLY", "YEARLY"})
_WEEKDAYS = frozenset({"MO", "TU", "WE", "TH", "FR", "SA", "SU"})
_BYDAY_RE = re.compile(r"([+-]?)([1-9]\d?)?(MO|TU|WE|TH|FR|SA|SU)")
_INT_LIST_RE = re.compile(r"[+-]?\d{1,3}(?:,[+-]?\d{1,3})*")
_UNTIL_RE = re.compile(r"(\d{8})(?:T(\d{6}))?")
_RAW_PARTS = frozenset({"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "BYMONTH", "BYSETPOS", "COUNT", "UNTIL", "WKST"})

#: The latest instant a count is expanded to (a counted rule ends long before).
_FAR_FUTURE = datetime(9000, 1, 1, tzinfo=UTC)


class UnsupportedRuleError(ValueError):
    """A rule part this module does not map (the pattern falls back to single events)."""


@dataclass(frozen=True, slots=True)
class RuleParts:
    """A rule in RRULE terms, before its end is settled: what ``RRULE`` says apart from ``UNTIL``.

    ``parts`` are ordered (``FREQ`` first) and hold lists, the shape the
    ``icalendar`` library's ``vRecur`` takes. ``count`` and ``until`` are the
    end as stored: ``until`` as wall-clock time in the pattern's zone.
    """

    parts: dict[str, list[Any]]
    count: int | None = None
    until: datetime | None = None


@dataclass(frozen=True, slots=True)
class RecurrenceExport:
    """What a feed writes for one recurring event.

    ``first`` is the first occurrence exported (UTC), ``rrule`` the parts for
    ``vRecur`` (with ``UNTIL`` when the rule ends), ``exdates`` the occurrences
    after ``first`` that must not show (UTC). :meth:`dates` and
    :meth:`local_times` give them as an all-day or a timed event needs them.
    """

    first: datetime
    rrule: dict[str, list[Any]]
    exdates: tuple[datetime, ...]
    zone: str

    def local(self, instant: datetime) -> datetime:
        """*instant* as wall-clock time in the rule's zone, aware."""
        return instant.astimezone(ZoneInfo(self.zone))

    def dates(self) -> tuple[date, tuple[date, ...]]:
        """The first day and the excluded days, in the rule's zone (an all-day event)."""
        return self.local(self.first).date(), tuple(sorted({self.local(x).date() for x in self.exdates}))

    def local_times(self) -> tuple[datetime, tuple[datetime, ...]]:
        """The first occurrence and the excluded ones as aware times in the rule's zone (``TZID``)."""
        return self.local(self.first), tuple(self.local(x) for x in self.exdates)


def fallback_reason(spec: RecurrenceSpec, anchor_mode: str = "fixed") -> str | None:
    """Why *spec* cannot be one ``RRULE`` event (see the module docstring), or None when it can."""
    if spec.working_day_adjustment != "none":
        return FALLBACK_WORKING_DAYS
    if anchor_mode == "flexible":
        return FALLBACK_FLEXIBLE
    if spec.rrule_raw:
        try:
            parse_raw(spec.rrule_raw)
        except UnsupportedRuleError:
            return FALLBACK_RAW
    return None


def rule_parts(spec: RecurrenceSpec) -> RuleParts:
    """*spec*'s rule in RRULE terms (``UnsupportedRuleError`` for a raw rule outside the subset)."""
    if spec.rrule_raw:
        return parse_raw(spec.rrule_raw)
    parts: dict[str, list[Any]] = {"FREQ": [spec.freq.upper()]}
    if spec.interval and spec.interval != 1:
        parts["INTERVAL"] = [spec.interval]
    if spec.byday:
        parts["BYDAY"] = [_byday(token) for token in spec.byday]
    for name, values in (("BYMONTHDAY", spec.bymonthday), ("BYMONTH", spec.bymonth), ("BYSETPOS", spec.bysetpos)):
        if values:
            parts[name] = [int(value) for value in values]
    until = spec.until.astimezone(ZoneInfo(spec.timezone)).replace(tzinfo=None) if spec.until else None
    return RuleParts(parts, count=spec.count, until=until)


def _byday(token: str) -> str:
    value = token.strip().upper()
    match = _BYDAY_RE.fullmatch(value)
    if match is None or (match.group(1) and not match.group(2)) or int(match.group(2) or 0) > 53:
        raise UnsupportedRuleError(f"BYDAY {token!r}")
    return value


def parse_raw(raw: str) -> RuleParts:
    """A stored ``rrule_raw`` read into :class:`RuleParts`; ``UnsupportedRuleError`` outside the subset."""
    fields = _raw_fields(raw)
    if fields.get("FREQ") not in _FREQS or ("COUNT" in fields and "UNTIL" in fields):
        raise UnsupportedRuleError("FREQ, or COUNT with UNTIL")
    parts: dict[str, list[Any]] = {"FREQ": [fields["FREQ"]]}
    for name, value in fields.items():
        reader = _RAW_READERS.get(name)
        if reader is not None:
            parts.update(reader(name, value))
    if fields["FREQ"] not in {"MONTHLY", "YEARLY"} and any(day[:-2] for day in parts.get("BYDAY", [])):
        raise UnsupportedRuleError("an ordinal BYDAY outside MONTHLY and YEARLY")
    return RuleParts(parts, count=_raw_count(fields), until=_raw_until(fields))


def _raw_fields(raw: str) -> dict[str, str]:
    """``NAME=VALUE`` parts of a single RRULE, upper-cased; each name of the subset, at most once."""
    text = raw.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    if not text or any(ch in text for ch in "\r\n"):
        raise UnsupportedRuleError("not a single RRULE")
    fields: dict[str, str] = {}
    for item in text.split(";"):
        name, sep, value = item.partition("=")
        name = name.strip().upper()
        if not sep or name not in _RAW_PARTS or name in fields or not value.strip():
            raise UnsupportedRuleError(f"part {item!r}")
        fields[name] = value.strip().upper()
    return fields


def _interval_part(_name: str, value: str) -> dict[str, list[Any]]:
    interval = _positive(value)
    return {"INTERVAL": [interval]} if interval != 1 else {}


def _byday_part(_name: str, value: str) -> dict[str, list[Any]]:
    return {"BYDAY": [_byday(token) for token in value.split(",")]}


def _int_list_part(name: str, value: str) -> dict[str, list[Any]]:
    if not _INT_LIST_RE.fullmatch(value):
        raise UnsupportedRuleError(name)
    return {name: [int(item) for item in value.split(",")]}


def _wkst_part(_name: str, value: str) -> dict[str, list[Any]]:
    if value not in _WEEKDAYS:
        raise UnsupportedRuleError("WKST")
    return {"WKST": [value]} if value != "MO" else {}


#: How each raw part other than FREQ, COUNT and UNTIL becomes a vRecur part (an empty dict: the default).
_RAW_READERS: dict[str, Callable[[str, str], dict[str, list[Any]]]] = {
    "INTERVAL": _interval_part,
    "BYDAY": _byday_part,
    "BYMONTHDAY": _int_list_part,
    "BYMONTH": _int_list_part,
    "BYSETPOS": _int_list_part,
    "WKST": _wkst_part,
}


def _positive(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise UnsupportedRuleError(f"not a positive number: {value!r}")
    return int(value)


def _raw_count(fields: dict[str, str]) -> int | None:
    return _positive(fields["COUNT"]) if "COUNT" in fields else None


def _raw_until(fields: dict[str, str]) -> datetime | None:
    """``UNTIL`` as wall-clock time (the engine reads a date as its midnight); a UTC ``Z`` value is refused."""
    if "UNTIL" not in fields:
        return None
    match = _UNTIL_RE.fullmatch(fields["UNTIL"])
    if match is None:
        raise UnsupportedRuleError("UNTIL")
    try:
        return datetime.strptime(match.group(1) + (match.group(2) or "000000"), "%Y%m%d%H%M%S")
    except ValueError as exc:
        raise UnsupportedRuleError("UNTIL") from exc


def export_rule(
    spec: RecurrenceSpec,
    start: datetime,
    end: datetime,
    *,
    skipped: Iterable[datetime] = (),
    taken: Iterable[datetime] = (),
    all_day: bool = True,
) -> RecurrenceExport | None:
    """*spec* as one recurring event from its first occurrence in ``[start, end]`` that is neither skipped nor taken.

    *skipped* are the skip exceptions, *taken* the occurrences that already
    have an issue (both UTC). None when no such occurrence is in the range.
    ``UnsupportedRuleError`` when the rule cannot be written (check
    :func:`fallback_reason` first).
    """
    rule = rule_parts(spec)
    skips = {instant.astimezone(UTC) for instant in skipped}
    done = {instant.astimezone(UTC) for instant in taken}
    upcoming = expand_occurrences(spec, start, end, skips)
    first = next((occurrence for occurrence in upcoming if occurrence not in done), None)
    if first is None:
        return None
    parts = dict(rule.parts)
    last = _last(spec, rule, first, skips)
    if last is not None:
        parts["UNTIL"] = [last.date() if all_day else last.astimezone(UTC)]
    generated_later = {occurrence for occurrence in upcoming if occurrence in done}
    excluded = _excluded(_real_skips(spec, skips, first, _horizon(end, last)) | generated_later, first, last)
    return RecurrenceExport(first=first, rrule=parts, exdates=excluded, zone=spec.timezone)


def _horizon(end: datetime, last: datetime | None) -> datetime:
    """The latest instant an ``EXDATE`` is written for: the export's *end*, or the rule's *last* when earlier."""
    limit = end.astimezone(UTC)
    return limit if last is None else min(limit, last.astimezone(UTC))


def _real_skips(spec: RecurrenceSpec, skips: set[datetime], first: datetime, horizon: datetime) -> set[datetime]:
    """The *skips* in ``(first, horizon]`` that are still instants of the rule.

    The expansion runs over that window only: a stored skip (user data, say one in year 9999) never sets
    how far the rule is expanded. A skip past the horizon gets no ``EXDATE`` (the feed covers a year ahead
    and is read again long before that).
    """
    later = {instant for instant in skips if first < instant <= horizon}
    if not later:
        return set()
    # Without COUNT and UNTIL: for the discrete fields a skip does not consume the count, so a real skip
    # may lie past where the rule without skips would end (the horizon already stops at the rule's own
    # end). A raw rule keeps its own COUNT/UNTIL (dateutil counts skips there); the horizon is its end too.
    unbounded = replace(spec, count=None, until=None)
    return later & set(expand_occurrences(unbounded, min(later), max(later)))


def _excluded(instants: set[datetime], first: datetime, last: datetime | None) -> tuple[datetime, ...]:
    """The *instants* after *first* and not after *last* (when the rule ends), in order."""
    limit = last.astimezone(UTC) if last is not None else None
    return tuple(sorted(i for i in instants if i > first and (limit is None or i <= limit)))


def _last(spec: RecurrenceSpec, rule: RuleParts, first: datetime, skips: set[datetime]) -> datetime | None:
    """The end of the rule: the last counted occurrence, or the stored ``until`` (wall-clock, in the zone)."""
    zone = ZoneInfo(spec.timezone)
    if rule.count is not None:
        occurrences = expand_occurrences(spec, first, _FAR_FUTURE, skips)
        return occurrences[-1].astimezone(zone) if occurrences else first.astimezone(zone)
    if rule.until is None:
        return None
    # The engine keeps an occurrence while its wall-clock time is not after ``until``; every occurrence
    # has the anchor's time of day, so the last kept day is until's, or the day before when until is earlier.
    anchor = spec.dtstart.astimezone(zone).time().replace(tzinfo=None)
    last_day = rule.until.date() if anchor <= rule.until.time() else rule.until.date() - timedelta(days=1)
    return datetime.combine(last_day, anchor, tzinfo=zone)
