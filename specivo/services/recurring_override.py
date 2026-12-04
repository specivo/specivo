"""Checks for one occurrence's skip or override: the payload, and who may see the generated issue.

An override is stored on the pattern and merged over the template when the
occurrence is generated, as the pattern's author and without the issue checks
a template saved earlier has passed (``recurring_generation``). So every field
is checked here, when the override is saved (422, nothing stored), the way
``IssueService`` checks it on an issue:

- ``subject`` and ``estimated_hours``: by the schema (:class:`OccurrenceOverride`);
- ``description``: the Markdown length limit;
- ``priority_id``: an existing, active priority;
- ``assigned_to_id``: someone the caller may assign the project's issues to;
- ``metadata``: the project's metadata schemas for the template tracker, for
  the keys the override changes over the template (computed keys are dropped).

An occurrence already generated is acted on only when the caller can see its
issue (``RecurringPatternService``); otherwise the skip or override is
recorded and the issue, and its id, are left alone (:class:`OccurrenceChange`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.lookups import IssuePriority
from specivo.models.project import Project
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.schemas.recurring_pattern import OccurrenceOverride
from specivo.services.computed_metadata_service import strip_computed
from specivo.services.issue_assignees import check_assignee
from specivo.services.markdown_budget import check_markdown_length
from specivo.services.metadata_schema_service import MetadataSchemaService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OccurrenceChange:
    """A saved skip or override, and the generated issue's id when the caller may see it (else None)."""

    exception: RecurrenceException
    issue_id: int | None


async def checked_override_payload(
    session: AsyncSession,
    project: Project,
    pattern: RecurringPattern,
    payload: OccurrenceOverride,
    actor: User,
) -> dict[str, Any]:
    """Check every field of *payload* for *actor* (module docstring) and return the dict to store."""
    stored = payload.stored()
    check_markdown_length(stored.get("description"), "description")
    if stored.get("priority_id") is not None:
        await _require_active_priority(session, stored["priority_id"])
    if stored.get("assigned_to_id") is not None:
        await check_assignee(session, project, stored["assigned_to_id"], actor, field="assigned_to_id")
    if stored.get("metadata") is not None:
        stored["metadata"] = await _checked_metadata(session, project, pattern, stored["metadata"])
    return stored


def usable_override(payload: dict[str, Any] | None) -> dict[str, Any]:
    """The fields of a stored *payload* that pass the override schema; the others are dropped and logged.

    Overrides saved before their fields were checked may hold anything; the
    generator reads them through this, so a bad field cannot stop a series.
    """
    usable: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        try:
            OccurrenceOverride.model_validate({key: value})
        except PydanticValidationError:
            logger.warning("Recurring override: dropped the stored field %r, which no longer passes the checks", key)
            continue
        usable[key] = value
    return usable


async def _require_active_priority(session: AsyncSession, priority_id: int) -> None:
    """Refuse (422) a priority that does not exist or is not active."""
    active = await session.scalar(
        select(IssuePriority.id).where(IssuePriority.id == priority_id, IssuePriority.active.is_(True))
    )
    if active is None:
        raise ValidationError(_("Unknown or inactive priority"), field="priority_id")


async def _checked_metadata(
    session: AsyncSession, project: Project, pattern: RecurringPattern, metadata: dict[str, Any]
) -> dict[str, Any]:
    """Drop computed keys and check what *metadata* changes over the template's metadata.

    As an issue update judges only the keys it changes, an override is judged
    for its own keys; with metadata carry-over off, the template's keys are
    not on the generated issue, but they were checked when the template was saved.
    """
    metadata = strip_computed(metadata, project.settings)
    template = pattern.template_metadata or {}
    await MetadataSchemaService().validate_metadata(
        session,
        project.id,
        pattern.template_tracker_id,
        {**template, **metadata},
        previous=template,
    )
    return metadata
