"""Schemas of the ref check (``POST /refs/resolve/``): are these refs still visible, did they change?"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from specivo.core.constants import RESOLVE_REFS_MAX
from specivo.core.time_window import MAX_BOUND_CHARS
from specivo.services.entity_link_refs import MAX_REF_CHARS

RefText = Annotated[str, StringConstraints(max_length=MAX_REF_CHARS)]


class ResolveRefsIn(BaseModel):
    """The refs to check, and the time to compare their last change with."""

    refs: list[RefText] = Field(
        min_length=1,
        max_length=RESOLVE_REFS_MAX,
        description=(
            f"Up to {RESOLVE_REFS_MAX} refs: ACME-12, ACME-12#3 (a comment), wiki:ACME/slug, meeting:ACME/12, "
            "meeting:ACME/12#p41 (a passage), decision:ACME/12, attachment:7, commit:<sha>, pr:5, "
            "version:ACME/1.4.0, sprint:ACME/<name> (by name or id), pattern:ACME/3. "
            "Project keys may be a renamed project's old key."
        ),
    )
    since: str | None = Field(
        default=None,
        max_length=MAX_BOUND_CHARS,
        description=(
            "Set changed for each visible ref: true when it changed after this time. An ISO date (the start of "
            "that day) or date-time; a date or a date-time without an offset is in your time zone"
        ),
    )


class ResolvedRefOut(BaseModel):
    """One ref's answer. A ref you may not open answers exactly like one that does not exist: visible false."""

    model_config = {"from_attributes": True}

    ref: str = Field(description="The ref as sent")
    visible: bool = Field(description="You may open it now")
    current: str | None = Field(
        default=None,
        description="Its ref now, when it differs from the one sent: a renamed project or page, a moved issue",
    )
    url: str | None = Field(
        default=None, description="Its page; a file's download; a commit's or pull request's page on its forge"
    )
    updated_at: datetime | None = Field(
        default=None,
        description=(
            "When it last changed (a meeting: or its transcript); none for a commit SHA known only from an "
            "issue's commits field"
        ),
    )
    changed: bool | None = Field(default=None, description="Changed after since; null without since")
    error: str | None = Field(
        default=None,
        description=(
            "Why the text is no ref this check reads: malformed, unknown_type, anchor_not_allowed or "
            "unsupported_time (an @<time> ending, reserved)"
        ),
    )


class ResolveRefsOut(BaseModel):
    """One answer per ref sent, in the same order."""

    since: datetime | None = None
    items: list[ResolvedRefOut]
