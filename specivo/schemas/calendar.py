"""Response body of the agenda (``GET /api/v1/agenda/``): calendar items of a scope and window."""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, Field


class MarkerOut(BaseModel):
    """A rule the item breaks: ``code``, whether it puts the item at risk, and what it compared with."""

    code: str = Field(
        description=("overdue, due_after_version, due_after_sprint, starts_before_predecessor_ends or version_overdue")
    )
    at_risk: bool
    ref: str | None = Field(None, description="The other item, e.g. the predecessor ACME-12")
    name: str | None = Field(None, description="The version or sprint name")
    date: dt.date | None = Field(None, description="The date compared with (due, version or sprint end date)")


class CalendarItemOut(BaseModel):
    """One scheduled thing; dates for all-day items, instants with ``timezone`` for timed ones."""

    kind: str = Field(description="issue_due, issue_start, issue_span, version, sprint, recurring, meeting or request")
    ref: str | None = Field(
        description="The item's ref: ACME-12, meeting:ACME/12, chat:ACME/3#p7, "
        "version:ACME/1.4.0, sprint:ACME/Sprint 12 or "
        "pattern:ACME/3 (a recurring task's pattern); null for a meeting series' occurrence that has no meeting yet"
    )
    url: str | None
    title: str
    project: str
    date: dt.date = Field(description="The day the item is listed on, in your time zone")
    start: str = Field(description="ISO date (all-day) or date-time (timed); typed in start_date or start_at")
    end: str | None = Field(description="Last day (inclusive) of a span, or the end of a timed item")
    all_day: bool = Field(description="true: start_date/end_date are set; false: start_at/end_at are")
    start_date: dt.date | None = Field(description="The first day of an all-day item; null for a timed one")
    end_date: dt.date | None = Field(description="The last day (inclusive) of an all-day span; null otherwise")
    start_at: dt.datetime | None = Field(description="The start of a timed item (with its offset); null for all-day")
    end_at: dt.datetime | None = Field(description="The end of a timed item; null for all-day or without an end")
    timezone: str | None = Field(None, description="The time zone a timed or recurring item was planned in")
    series_id: int | None = Field(None, description="The meeting series of an occurrence that has no meeting yet")
    status: str | None
    closed: bool
    at_risk: bool = Field(description="A marker other than overdue is set")
    markers: list[MarkerOut]


class AgendaWindowOut(BaseModel):
    """The window read: bounds (UTC), your time zone, your today and the first and last day touched."""

    since: dt.datetime
    until: dt.datetime
    timezone: str
    today: dt.date
    first_day: dt.date | None
    last_day: dt.date | None


class AgendaOut(BaseModel):
    """The agenda: items in order, the open issues due before the window, and whether either was cut."""

    scope: str
    window: AgendaWindowOut
    items: list[CalendarItemOut]
    overdue: list[CalendarItemOut] = Field(description="Open issues due before the window and today, oldest first")
    truncated: bool = Field(description="More than 2,000 items: narrow the window, scope or kinds")
    overdue_truncated: bool = Field(description="More than 200 overdue issues")
