"""Recurring patterns in an ICS feed: one ``RRULE`` event each, or single events when RRULE cannot say it.

The patterns are those the calendar lists for the feed's scope and owner
(:func:`~specivo.services.calendar_recurring.visible_patterns`: enabled, in a
project where the owner reads issues, private ones only for an owner who
would see their issues). For each:

- when :func:`~specivo.services.ics_rrule.fallback_reason` finds nothing,
  one all-day event ``pattern-<id>@<host>`` from the first occurrence that is
  neither past, skipped nor generated, with ``RRULE`` and ``EXDATE``
  (:func:`~specivo.services.ics_rrule.export_rule`); the dates are the
  occurrences' days in the pattern's time zone;
- otherwise (working-day adjustment, flexible anchor, a raw rule outside the
  subset) one all-day event per occurrence of the next 180 days from
  ``expand_occurrences``, ``pattern-<id>-<YYYYMMDD>@<host>``.

``SUMMARY`` is the issue subject the pattern generates: with its macros
expanded for a single event, and the pattern's name for an ``RRULE`` event
whose subject has macros (one title cannot hold every date).
"""

from __future__ import annotations

import logging
from contextlib import suppress
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from icalendar import Event

from specivo.core.app_url import absolute_url
from specivo.core.i18n import gettext as _
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.services.calendar_model import CalendarQuery
from specivo.services.calendar_recurring import (
    generated_occurrences,
    pattern_skips,
    pattern_url,
    visible_patterns,
)
from specivo.services.ics_rrule import UnsupportedRuleError, export_rule, fallback_reason
from specivo.services.ics_service import FALLBACK_DAYS, FeedContext, all_day, clean_text, new_event
from specivo.services.recurrence import RecurrenceSpec, expand_macros, expand_occurrences
from specivo.services.recurrence.macros import has_macros
from specivo.services.recurring_pattern_service import RecurringPatternService

logger = logging.getLogger(__name__)

_patterns = RecurringPatternService()


async def pattern_events(query: CalendarQuery, ctx: FeedContext) -> list[tuple[date, Event]]:
    """The events of the visible patterns of *query*'s scope (see the module docstring)."""
    patterns = await visible_patterns(query)
    if not patterns:
        return []
    ids = [pattern.id for pattern, _project in patterns]
    horizon = max(ctx.until, ctx.now + timedelta(days=FALLBACK_DAYS))
    skips = await pattern_skips(query, ids)
    taken = await generated_occurrences(query, patterns, ctx.now, horizon)
    out: list[tuple[date, Event]] = []
    for pattern, project in patterns:
        spec = _patterns.build_spec(pattern)
        try:
            out += _events(pattern, project, spec, ctx, skips.get(pattern.id, set()), taken.get(pattern.id, set()))
        except ValueError:
            # An incoherent stored rule shows nothing rather than breaking the whole feed.
            logger.warning("Calendar feed: pattern %s has a rule that cannot be expanded", pattern.id)
    return out


def _events(
    pattern: RecurringPattern,
    project: Project,
    spec: RecurrenceSpec,
    ctx: FeedContext,
    skips: set[datetime],
    taken: set[datetime],
) -> list[tuple[date, Event]]:
    if fallback_reason(spec, pattern.anchor_mode) is None:
        with suppress(UnsupportedRuleError):
            event = _rrule_event(pattern, project, spec, ctx, skips, taken)
            return [event] if event is not None else []
    return _single_events(pattern, project, spec, ctx, skips, taken)


def _rrule_event(
    pattern: RecurringPattern,
    project: Project,
    spec: RecurrenceSpec,
    ctx: FeedContext,
    skips: set[datetime],
    taken: set[datetime],
) -> tuple[date, Event] | None:
    export = export_rule(spec, ctx.now, ctx.until, skipped=skips, taken=taken, all_day=True)
    if export is None:
        return None
    first, excluded = export.dates()
    subject = pattern.template_subject
    title = pattern.name if has_macros(subject) else subject
    event = _event(ctx.uid("pattern", pattern.id), pattern, project, title)
    all_day(event, first)
    event.add("rrule", export.rrule)
    if excluded:
        event.add("exdate", list(excluded))
    return first, event


def _single_events(
    pattern: RecurringPattern,
    project: Project,
    spec: RecurrenceSpec,
    ctx: FeedContext,
    skips: set[datetime],
    taken: set[datetime],
) -> list[tuple[date, Event]]:
    zone = ZoneInfo(spec.timezone)
    end = ctx.now + timedelta(days=FALLBACK_DAYS)
    out: list[tuple[date, Event]] = []
    seen: set[date] = set()
    for occurrence in expand_occurrences(spec, ctx.now, end, skips):
        day = occurrence.astimezone(zone).date()
        if occurrence in taken or day in seen:
            continue
        seen.add(day)
        title = expand_macros(pattern.template_subject, day, ctx.owner.language or "en") or pattern.name
        event = _event(ctx.uid("pattern", f"{pattern.id}-{day:%Y%m%d}"), pattern, project, title)
        out.append((day, all_day(event, day)))
    return out


def _event(uid: str, pattern: RecurringPattern, project: Project, title: str) -> Event:
    url = absolute_url(pattern_url(project.key, pattern.id))
    event = new_event(uid, f"{project.key} {title}", pattern.updated_at, pattern.lock_version)
    event.add("description", clean_text(_("Recurring task") + "\n" + url))
    event.add("url", url)
    return event
