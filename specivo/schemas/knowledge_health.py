"""Bodies of the knowledge health report, and its project settings object (``knowledge_health``).

The settings object holds the parameters of the rules, one sub-object per
rule that has any. ``PATCH /projects/{key}/`` with ``knowledge_health``
replaces the stored object; what it leaves out takes the defaults below. A
stored object that no longer validates (an older shape) reads as the
defaults, part by part (:meth:`KnowledgeHealthConfig.from_project_settings`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from specivo.models.knowledge_health import REASON_MAX, RULE_MAX

#: The key of the object in ``projects.settings``.
KNOWLEDGE_HEALTH_SETTING = "knowledge_health"
TYPED_LINK_HINTS_SETTING = "typed_link_hints"


def typed_link_hints_enabled(settings: Mapping[str, Any] | None) -> bool:
    return (settings or {}).get(TYPED_LINK_HINTS_SETTING) is not False


#: The most tracker names ``resolved_without_docs`` takes.
MAX_TRACKERS = 50
#: The longest subject ref a dismissal takes.
SUBJECT_REF_MAX = 512
#: The longest number of days any rule parameter takes (ten years).
MAX_DAYS = 3650


class StalePageConfig(BaseModel):
    """``stale_page``: a page that documents or implements an issue changed after the page's last edit."""

    model_config = ConfigDict(extra="forbid")

    grace_days: int = Field(
        default=1,
        ge=0,
        le=365,
        description=(
            "Days after the page's last edit in which a change of the issue does not make it stale (documenting "
            "a change and then closing the issue is the usual order)."
        ),
    )


class ResolvedWithoutDocsConfig(BaseModel):
    """``resolved_without_docs``: a finished issue that no wiki page documents or mentions."""

    model_config = ConfigDict(extra="forbid")

    trackers: list[str] = Field(
        default_factory=lambda: ["Feature"],
        max_length=MAX_TRACKERS,
        description="Tracker names (any case) whose issues need docs; an empty list turns the rule off.",
    )
    closed_within_days: int = Field(
        default=90, ge=1, le=MAX_DAYS, description="Only issues finished within this many days are reported."
    )

    @field_validator("trackers")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for name in value:
            clean = name.strip()
            if not clean or len(clean) > 255:
                raise ValueError("Tracker names must be 1 to 255 characters")
            if clean.lower() not in (seen.lower() for seen in out):
                out.append(clean)
        return out


class DecisionWithoutIssueConfig(BaseModel):
    """``decision_without_issue``: an accepted decision that needs work and has no implementing issue."""

    model_config = ConfigDict(extra="forbid")

    older_than_days: int = Field(
        default=14,
        ge=0,
        le=MAX_DAYS,
        description="Days since the decision was taken (or recorded, without a day) before it is reported.",
    )


class ActionItemWithoutIssueConfig(BaseModel):
    """``action_item_without_issue``: an open meeting action item that no issue tracks."""

    model_config = ConfigDict(extra="forbid")

    older_than_days: int = Field(
        default=3, ge=0, le=MAX_DAYS, description="Days since the action item was recorded before it is reported."
    )


class KnowledgeHealthConfig(BaseModel):
    """The rule parameters of a project's knowledge health report; defaults for what is not given."""

    model_config = ConfigDict(extra="forbid")

    stale_page: StalePageConfig = Field(default_factory=StalePageConfig)
    resolved_without_docs: ResolvedWithoutDocsConfig = Field(default_factory=ResolvedWithoutDocsConfig)
    decision_without_issue: DecisionWithoutIssueConfig = Field(default_factory=DecisionWithoutIssueConfig)
    action_item_without_issue: ActionItemWithoutIssueConfig = Field(default_factory=ActionItemWithoutIssueConfig)

    @classmethod
    def from_project_settings(cls, project_settings: Mapping[str, Any] | None) -> KnowledgeHealthConfig:
        """The object stored on a project; each part that is missing or does not validate reads as its defaults."""
        raw = (project_settings or {}).get(KNOWLEDGE_HEALTH_SETTING)
        if not isinstance(raw, Mapping):
            return cls()
        parts: dict[str, Any] = {}
        for name, field in cls.model_fields.items():
            value = raw.get(name)
            if value is None or field.annotation is None:
                continue
            try:
                parts[name] = field.annotation.model_validate(value)
            except ValidationError, AttributeError:
                continue
        return cls(**parts)


class DismissalOut(BaseModel):
    """A dismissal: who dismissed the finding, when and why."""

    id: int
    dismissed_by: str | None = Field(description="The login of who dismissed it; null once that user is gone.")
    created_at: datetime
    reason: str | None
    # False when the facts changed since: the finding is shown again.
    current: bool


class FindingOut(BaseModel):
    """One finding: what the rule found about its subject, and why."""

    rule: str
    subject_ref: str = Field(description="ACME-12, wiki:ACME/slug or decision:ACME/3.")
    subject_type: str
    title: str
    reason: str
    facts: dict[str, Any]
    detected_at: datetime
    fingerprint: str
    dismissal: DismissalOut | None = None


class KnowledgeReportOut(BaseModel):
    """A page of findings, with the counts per rule of everything the reader may see."""

    total_count: int
    offset: int
    limit: int
    rules: list[str] = Field(description="The rules that ran, in report order.")
    totals: dict[str, int] = Field(description="Findings per rule, without the dismissed ones.")
    dismissed: dict[str, int] = Field(description="Dismissed findings per rule (still dismissed: facts unchanged).")
    truncated: list[str] = Field(
        description="Rules that found more than the report reads; the counts are lower bounds."
    )
    timed_out: list[str] = Field(description="Rules whose query ran past the time limit; they list nothing this time.")
    items: list[FindingOut]


class DismissIn(BaseModel):
    """Dismiss the finding of ``rule`` about ``subject_ref`` until its facts change."""

    model_config = ConfigDict(extra="forbid")

    rule: str = Field(min_length=1, max_length=RULE_MAX)
    subject_ref: str = Field(min_length=1, max_length=SUBJECT_REF_MAX)
    reason: str | None = Field(default=None, max_length=REASON_MAX)

    @field_validator("reason")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return None if value is None else value.strip() or None


class DismissedOut(BaseModel):
    """The dismissal a ``POST .../dismissals/`` stored, with the finding it hides."""

    id: int
    rule: str
    subject_ref: str
    fingerprint: str
    reason: str | None
    created_at: datetime
