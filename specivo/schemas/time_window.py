"""The time window a read was answered for, as REST answers echo it (``specivo.core.time_window``)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class TimeWindowOut(BaseModel):
    """The bounds of the window in UTC, as parsed from ``since``, ``until`` or ``as_of``; unset bounds are null."""

    since: datetime | None = Field(default=None, description="From this time on (inclusive)")
    until: datetime | None = Field(default=None, description="Up to this time (exclusive)")
    as_of: datetime | None = Field(default=None, description="What existed at this time")
