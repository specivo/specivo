"""Request and response bodies of the calendar feeds API (``/api/v1/calendar-feeds/``)."""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from specivo.models.calendar_feed import NAME_MAX

_KINDS_HELP = "What the feed includes: issues, versions, sprints, recurring, meetings, requests"
_SPAN_HELP = "Issues on their due date (due) or from start to due date (span)"


class CalendarFeedCreate(BaseModel):
    """A new feed: a name, the scope (``me`` or ``project`` with its key), what to include."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=NAME_MAX)
    scope: Literal["me", "project"] = "me"
    project: str | None = Field(None, max_length=100, description="The project key, for scope project")
    kinds: list[str] | None = Field(
        None,
        max_length=20,
        description=f"{_KINDS_HELP}. Defaults to all for personal feeds, and all except requests for project feeds.",
    )
    issue_span: Literal["due", "span"] = Field("due", description=_SPAN_HELP)

    @model_validator(mode="after")
    def _project_with_scope(self) -> CalendarFeedCreate:
        if (self.scope == "project") != bool(self.project and self.project.strip()):
            raise ValueError("project is required for scope project, and only for it")
        return self


class CalendarFeedPatch(BaseModel):
    """What may change on a feed: its name and what it includes (not its scope)."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=NAME_MAX)
    kinds: list[str] | None = Field(None, max_length=20, description=_KINDS_HELP)
    issue_span: Literal["due", "span"] | None = Field(None, description=_SPAN_HELP)


class CalendarFeedOut(BaseModel):
    """A feed as its owner lists it: never the token, only its first characters."""

    id: int
    name: str
    scope: Literal["me", "project"]
    project: str | None = Field(description="The project key, for scope project")
    kinds: list[str]
    issue_span: Literal["due", "span"]
    token_prefix: str = Field(description="The first 8 characters of the token, to tell feeds apart")
    created_at: dt.datetime
    last_accessed_at: dt.datetime | None


class CalendarFeedCreated(CalendarFeedOut):
    """A feed just created or rotated: ``url`` is shown this once and cannot be read again."""

    url: str = Field(description="The secret feed URL to subscribe to; anyone with it can read the feed")


class CalendarFeedsSwitch(BaseModel):
    """The instance switch (``/api/v1/admin/settings/calendar-feeds/``): feeds on or off for everyone."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class CalendarFeedsRevoked(BaseModel):
    """What ``POST /api/v1/admin/users/{id}/calendar-feeds/revoke/`` did."""

    revoked: int = Field(description="How many active feeds of the person were revoked")
