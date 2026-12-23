"""Response body of a project timeline (``GET /api/v1/projects/{key}/timeline/``)."""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, ConfigDict, Field

from specivo.schemas.calendar import MarkerOut


class TimelineWindowOut(BaseModel):
    """The days the timeline covers, in your time zone, and your today."""

    first_day: dt.date
    last_day: dt.date = Field(description="The last day, inclusive")
    today: dt.date
    timezone: str
    default: bool = Field(
        description=(
            "At least one end was not given (since/until) and follows the open issues' dates: "
            "issues outside it, such as old closed ones, are not listed; give since/until to widen it"
        )
    )


class TimelineGroupOut(BaseModel):
    """A group of rows, in order: ``version:12``, ``user:<login>``, an issue ref, ``other``, ``none`` or ``all``."""

    key: str
    label: str | None = Field(description="A version name, person's name or parent title; null for other/none/all")


class TimelinePersonOut(BaseModel):
    """A row's assignee, when you may list them."""

    login: str
    name: str


class TimelineVersionOut(BaseModel):
    """A row's version, when you may read its project."""

    id: int
    name: str


class TimelineRowOut(BaseModel):
    """One issue on the timeline."""

    ref: str = Field(description="The issue's ref, e.g. ACME-12")
    url: str
    title: str
    start: dt.date | None
    due: dt.date | None
    shape: str | None = Field(
        description="bar (start and due), milestone (due only), open (start only); null when unscheduled"
    )
    group: str | None = Field(description="The key of the group the row is listed in; null when unscheduled")
    parent: str | None = Field(description="The parent's ref, when you may see the parent")
    status: str
    closed: bool
    done_ratio: int
    markers: list[MarkerOut]
    editable: bool = Field(description="You may change its dates: edit_issues, open, not a parent")
    derived: bool = Field(description="A parent: its dates follow its children")
    lock_version: int
    assignee: TimelinePersonOut | None = Field(
        description="The issue's own assignee; null when unassigned or someone you may not list"
    )
    version: TimelineVersionOut | None = Field(
        description="The issue's own version; null without one or when you may not read its project"
    )


class TimelineDependencyOut(BaseModel):
    """A ``precedes`` relation between two rows."""

    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from", serialization_alias="from", description="The predecessor's ref")
    to: str = Field(description="The successor's ref")
    delay: int | None = Field(description="Days between the predecessor's due date and the successor's start")
    violated: bool = Field(description="The successor starts before the predecessor's due date plus the delay")


class TimelineMarkerOut(BaseModel):
    """A version with a date (``date``) or a sprint (``start`` .. ``end``)."""

    kind: str = Field(description="version or sprint")
    name: str
    url: str
    closed: bool
    date: dt.date | None = None
    start: dt.date | None = None
    end: dt.date | None = None
    markers: list[MarkerOut] = Field(default_factory=list, description="version_overdue on a late version")


class TimelineOut(BaseModel):
    """What a project timeline draws, filtered for you."""

    project: str
    group: str = Field(description="version, parent, assignee or none")
    window: TimelineWindowOut
    groups: list[TimelineGroupOut]
    rows: list[TimelineRowOut] = Field(description="At most 500, by group, parents before children")
    dependencies: list[TimelineDependencyOut]
    markers: list[TimelineMarkerOut]
    unscheduled: list[TimelineRowOut] = Field(description="Matching issues without dates, at most 500")
    truncated: bool = Field(description="More than 500 rows matched: narrow the window or the filters")
    unscheduled_truncated: bool
