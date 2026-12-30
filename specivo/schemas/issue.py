"""Pydantic schemas for Issue create/response."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, field_validator

from specivo.core.constants import ISSUE_LIST_COUNT_CAP
from specivo.schemas.common import MAX_HOURS, IdName, PaginatedResponse
from specivo.schemas.scheduling import ScheduleConflictOut
from specivo.schemas.tag import MAX_TAG_NAMES, TagNameItem, normalize_tag_names

if TYPE_CHECKING:
    from specivo.models.issue import Issue


class IssueCreate(BaseModel):
    """Payload for creating a new issue.

    ``project_key`` is resolved to a Project in the service layer.
    ``status_id`` and ``priority_id`` are optional — the service applies
    defaults (tracker's default_status / "Normal" priority) when omitted.
    ``parent_id`` is the internal DB id of the parent issue; when set the
    NestedSetService places the new issue as the rightmost child.
    """

    project_key: str
    tracker_id: int
    subject: str = Field(min_length=1, max_length=1024)
    description: str | None = None
    status_id: int | None = None
    priority_id: int | None = None
    assigned_to_id: int | None = None
    category_id: int | None = None
    parent_id: int | None = None
    start_date: date | None = None
    due_date: date | None = None
    estimated_hours: Decimal | None = Field(None, ge=0, le=MAX_HOURS)
    # Hours first planned and hours of work left; set by hand, never derived from time entries.
    # Every estimate is 0 to MAX_HOURS, what the column holds (a larger one is 422, not a database error).
    original_estimate: Decimal | None = Field(default=None, ge=0, le=MAX_HOURS)
    remaining_estimate: Decimal | None = Field(default=None, ge=0, le=MAX_HOURS)
    done_ratio: int = Field(default=0, ge=0, le=100)
    fixed_version_id: int | None = None
    sprint_id: int | None = None
    # None takes the tracker's private_by_default; a different explicit value
    # needs the set_issues_private permission.
    is_private: bool | None = None
    metadata: dict = Field(default_factory=dict)
    # Applied after creation by the API, under the add_issues check: creating an
    # issue with tags needs no edit_issues. Missing names are created.
    tags: list[TagNameItem] = Field(default_factory=list, max_length=MAX_TAG_NAMES)

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, v: list[str]) -> list[str]:
        return normalize_tag_names(v)

    @field_validator("subject")
    @classmethod
    def _strip_subject(cls, v: str) -> str:
        """Trim surrounding whitespace and reject blank subjects."""
        v = v.strip()
        if not v:
            raise ValueError("subject must not be empty or whitespace only")
        return v


#: The issue's hour estimates. An update that sends one as null clears it (see ``IssueUpdate``).
ISSUE_ESTIMATE_FIELDS: tuple[str, ...] = ("estimated_hours", "original_estimate", "remaining_estimate")
#: The issue's plain dates. An update that sends one as null clears it (see ``IssueUpdate``).
ISSUE_DATE_FIELDS: tuple[str, ...] = ("start_date", "due_date")


class IssueUpdate(BaseModel):
    """Payload for partial update of an issue (PATCH semantics).

    All content fields are optional.  ``lock_version`` is REQUIRED for
    optimistic locking — the server rejects updates where the submitted
    version does not match the current DB value (409 Conflict).

    ``parent_id`` moves the issue in the hierarchy:
    - Set to an issue id to make it a child of that issue.
    - Set to ``0`` to move the issue to root (no parent).
    - Omit (``None``) to leave the parent unchanged.

    ``fixed_version_id``, ``sprint_id``, the estimates
    (``ISSUE_ESTIMATE_FIELDS``) and the dates (``ISSUE_DATE_FIELDS``) tell
    "omitted" (unchanged) from an explicit null (cleared) through
    ``model_fields_set``; every other null means "unchanged".

    Dates are plain calendar dates (``2026-12-08``), stored as sent whatever
    the caller's time zone. A date change moves only this issue; moving its
    followers is the scheduling cascade's job (``/api/v1/scheduling/``).
    """

    tracker_id: int | None = None
    status_id: int | None = None
    priority_id: int | None = None
    subject: str | None = Field(None, min_length=1, max_length=1024)
    description: str | None = None
    assigned_to_id: int | None = None
    category_id: int | None = None
    parent_id: int | None = None  # None = no change; 0 = move to root
    start_date: date | None = None
    due_date: date | None = None
    estimated_hours: Decimal | None = Field(None, ge=0, le=MAX_HOURS)
    # Hours first planned and hours of work left; set by hand, never derived from time entries.
    # Every estimate is 0 to MAX_HOURS, what the column holds (a larger one is 422, not a database error).
    original_estimate: Decimal | None = Field(default=None, ge=0, le=MAX_HOURS)
    remaining_estimate: Decimal | None = Field(default=None, ge=0, le=MAX_HOURS)
    done_ratio: int | None = Field(None, ge=0, le=100)
    fixed_version_id: int | None = None
    sprint_id: int | None = None
    is_private: bool | None = None
    metadata: dict | None = None
    lock_version: int  # REQUIRED — must match current DB value

    @field_validator("subject")
    @classmethod
    def _strip_subject(cls, v: str | None) -> str | None:
        """Trim surrounding whitespace and reject blank subjects.

        ``None`` is preserved (means "do not change"); an explicitly provided
        subject must contain at least one non-whitespace character.
        """
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("subject must not be empty or whitespace only")
        return v


class IssueMove(BaseModel):
    """Payload for moving an issue to another project."""

    target_project_key: str
    notes: str | None = None


class IssueFilters(BaseModel):
    """Query parameters for issue list filtering."""

    # "open", "closed", "all", a numeric status id, or a status name
    # (case-insensitive). An unknown value is rejected, not ignored.
    status: str | None = "open"
    tracker_id: int | None = None
    version_id: int | None = None
    assigned_to_id: str | None = None  # numeric id or "me"
    priority_id: int | None = None
    category_id: int | None = None
    author_id: int | None = None
    subject_contains: str | None = None
    created_after: date | None = None
    created_before: date | None = None
    updated_after: date | None = None
    updated_before: date | None = None


class IssueOut(BaseModel):
    """Issue representation returned by the API.

    ``key`` is the display key (e.g. ``"ACME-42"``).
    ``tracker``, ``status``, ``priority`` use ``IdName`` (id + name pairs)
    because they are non-navigable lookup values.
    ``author`` and ``assigned_to`` are also IdName for Phase 1; they will
    become full EntityRef in a later milestone.

    Hierarchy fields (nested set — Phase 1.5):
    - ``parent_id``: internal DB id of the direct parent (None for root issues)
    - ``root_id``: internal DB id of the tree root
    - ``lft``, ``rgt``: nested set boundary values
    """

    model_config = {"from_attributes": True}

    id: int
    key: str  # display_key (e.g. "ACME-42")
    project_key: str
    subject: str
    description: str | None
    tracker: IdName
    status: IdName
    priority: IdName
    author: IdName
    assigned_to: IdName | None
    category: IdName | None = None
    fixed_version_id: int | None = None
    fixed_version: IdName | None = None
    sprint_id: int | None = None
    parent_id: int | None = None
    root_id: int | None = None
    lft: int = 1
    rgt: int = 2
    done_ratio: int
    start_date: date | None
    due_date: date | None
    estimated_hours: Decimal | None
    original_estimate: Decimal | None = None
    remaining_estimate: Decimal | None = None
    metadata: dict
    is_private: bool
    lock_version: int
    created_at: datetime
    updated_at: datetime


class IssueUpdateHint(BaseModel):
    code: Literal["no_docs_link"]
    message: str


class IssueUpdateOut(IssueOut):
    """An updated issue, with the history entry the update created.

    ``journal_id`` is null when the update changed nothing. Pass it to
    ``POST /attachments/`` as ``journal_id`` to record files with the edit.

    ``schedule_conflicts`` lists the ``precedes`` constraints the issue's
    dates break now (as predecessor or successor), between issues the caller
    may see, when the update sent a date; empty otherwise. The update moved only this issue: preview and
    apply moving the others with ``POST /api/v1/scheduling/preview/``.
    """

    journal_id: int | None = None
    schedule_conflicts: list[ScheduleConflictOut] = Field(default_factory=list)
    hints: list[IssueUpdateHint] = Field(default_factory=list)


class IssueLiveStateOut(BaseModel):
    """What changed on an issue since a page showed it (``GET /issues/{ref}/live-state/``).

    Numbers and ids only, never content. ``new_journal_ids`` (at most 100,
    oldest first) and ``new_journals`` (all of them) are the history entries
    newer than ``since`` that the caller may read and did not write;
    ``fields_changed`` says someone else changed a field or the description
    since then; ``newest_journal_id`` is the newest entry the caller may read.
    """

    lock_version: int
    newest_journal_id: int | None
    new_journal_ids: list[int]
    new_journals: int
    fields_changed: bool


class IssueListResponse(PaginatedResponse[IssueOut]):
    """One page of a project's issues.

    Page with ``cursor=next_cursor`` (any depth, the same cost on every page);
    ``offset`` is accepted up to ``ISSUE_LIST_MAX_OFFSET``. ``total_count``
    stops one past ``ISSUE_LIST_COUNT_CAP`` matches (``total_is_lower_bound``).
    """

    total_is_lower_bound: bool = Field(
        default=False,
        description=(
            f"True when counting stopped: more issues match than total_count says. The count stops one issue "
            f"past {ISSUE_LIST_COUNT_CAP} matches (total_count {ISSUE_LIST_COUNT_CAP + 1}, shown as "
            f"{ISSUE_LIST_COUNT_CAP}+), or one past the end of the requested page when that lies further."
        ),
    )
    next_cursor: str | None = Field(
        default=None,
        description=(
            "Pass as `cursor` (with the same sort and filters) for the next page; null on the last page. "
            "Opaque: do not build or change it."
        ),
    )


class SimilarIssueOut(BaseModel):
    """An issue whose subject resembles a title being typed (``GET .../issues/similar/``).

    ``score`` is the trigram similarity of the subject to the title, from 0 to 1.
    """

    key: str
    subject: str
    status: IdName
    is_closed: bool
    score: float


class MetadataFieldOut(BaseModel):
    """One field of an issue's metadata, as people read it.

    ``name`` is the field's name: the title its metadata schema gives it, else
    the key humanised. For a field whose values are ids of people or versions,
    ``value_names`` maps each id (as text) the caller may see to its name; an
    id missing from it is shown as stored.
    """

    key: str
    name: str
    value: Any = None
    value_names: dict[str, str] = Field(default_factory=dict)


class ImportedFromOut(BaseModel):
    """The number an imported issue had in its source system, and the others that now mean it."""

    system: str
    ref: str
    label: str
    aliases: list[str] = Field(default_factory=list)


class MirrorLinkOut(BaseModel):
    """Where a mirrored issue came from. Its subject and description were written by an outside user.

    ``url`` and ``reporter_url`` are built by Specivo from the repository's
    host, never taken from the forge's payload. ``state`` is ``linked``,
    ``transferred`` (the forge issue went to a repository not connected to the
    project), ``deleted_on_forge`` or ``issue_deleted``. ``differs`` names the
    fields whose latest forge value is not the issue's: someone changed them
    here, and the team's value stays. ``subject``, ``description``, and of the
    ones a mirror rule sets ``tracker``, ``priority``, ``status``,
    ``assignee`` and ``version``.
    """

    provider: str
    host: str
    repo_full_name: str
    number: int
    url: str
    reporter_login: str | None = None
    reporter_url: str | None = None
    state: str
    differs: list[str] = Field(default_factory=list)


class IssueWithChildren(IssueOut):
    """IssueOut extended with optional included relations, and the metadata fields named."""

    metadata_fields: list[MetadataFieldOut] = Field(default_factory=list)
    # The detail endpoint only: IssueOut also serves lists.
    imported_from: ImportedFromOut | None = None
    # A mirrored issue's origin (the detail endpoint only); None for any other issue.
    mirror: MirrorLinkOut | None = None

    children: list[IssueOut] = Field(default_factory=list)
    journals: list | None = Field(default=None)
    watchers: list | None = Field(default=None)
    attachments: list | None = Field(default=None)


def issue_out(issue: Issue, computed: dict | None = None) -> IssueOut:
    """Build an IssueOut from an Issue with eagerly-loaded relationships.

    All relationship attributes (tracker, status, priority, author,
    assigned_to, category) must already be loaded via selectinload before
    calling this helper.

    ``computed`` is the issue's project-derived metadata map (see
    :mod:`specivo.services.computed_metadata_service`); when provided it is
    overlaid on the stored metadata so derived fields appear on read without
    being persisted.
    """
    return IssueOut(
        id=issue.id,
        key=issue.display_key,
        project_key=issue.project_key,
        subject=issue.subject,
        description=issue.description,
        tracker=IdName(id=issue.tracker_id, name=issue.tracker.name),
        status=IdName(id=issue.status_id, name=issue.status.name),
        priority=IdName(id=issue.priority_id, name=issue.priority.name),
        author=IdName(id=issue.author_id, name=issue.author.display_name),
        assigned_to=(
            IdName(id=issue.assigned_to_id, name=issue.assigned_to.display_name)
            if issue.assigned_to_id is not None
            else None
        ),
        category=(IdName(id=issue.category_id, name=issue.category.name) if issue.category_id is not None else None),
        fixed_version_id=issue.fixed_version_id,
        fixed_version=(
            IdName(id=issue.fixed_version_id, name=issue.fixed_version.name)
            if issue.fixed_version_id is not None
            else None
        ),
        sprint_id=issue.sprint_id,
        parent_id=issue.parent_id,
        root_id=issue.root_id,
        lft=issue.lft,
        rgt=issue.rgt,
        done_ratio=issue.done_ratio,
        start_date=issue.start_date,
        due_date=issue.due_date,
        estimated_hours=issue.estimated_hours,
        original_estimate=issue.original_estimate,
        remaining_estimate=issue.remaining_estimate,
        metadata={**(issue.issue_metadata or {}), **(computed or {})},
        is_private=issue.is_private,
        lock_version=issue.lock_version,
        created_at=issue.created_at,
        updated_at=issue.updated_at,
    )
