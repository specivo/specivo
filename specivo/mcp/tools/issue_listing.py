"""The issue lines of ``specivo_list_version_issues`` and ``specivo_list_sprint_issues``."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.tools.estimates import hours_suffix, listing_totals, spent_by_issue
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.computed_metadata_service import load_project_settings, merge_computed


async def issue_listing_lines(
    session: AsyncSession,
    user: User,
    project: Project,
    issues: list[Issue],
    *,
    fields: str,
    total: int,
    all_ids: Select[Any],
) -> list[str]:
    """The lines after a listing's header: the hours totals, then one entry per issue of the page.

    *all_ids* selects the ids of every issue of the listing (unpaged) and
    *total* is their count; the totals line and the per-issue hours are left
    out at ``fields="minimal"``.
    """
    lines: list[str] = []
    spent: dict[int, Decimal] = {}
    if fields != "minimal":
        totals = await listing_totals(session, user, project, all_ids, issues=total)
        lines.append(totals.line())
        if totals.spent is not None:
            spent = await spent_by_issue(session, user, project, [i.id for i in issues])
    lines.append("")
    settings_by_project = {pid: await load_project_settings(session, pid) for pid in {i.project_id for i in issues}}

    for i in issues:
        if fields == "minimal":
            lines.append(f"  {i.display_key}  {i.subject}")
            continue
        assigned = f" → {i.assigned_to.display_name}" if i.assigned_to else ""
        status_name = i.status.name if i.status else "?"
        tracker_name = i.tracker.name if i.tracker else "?"
        priority_name = i.priority.name if i.priority else "?"
        lines.append(
            f"  {i.display_key}  [{status_name}]  {tracker_name}  {priority_name}  {i.subject}{assigned}"
            + hours_suffix(i, spent)
        )
        if fields != "full":
            continue
        lines.append(f"    done={i.done_ratio}%  sprint_id={i.sprint_id}  version_id={i.fixed_version_id}")
        effective_metadata = merge_computed(i.issue_metadata, settings_by_project.get(i.project_id))
        if effective_metadata:
            lines.append(f"    metadata={effective_metadata}")
        if i.description:
            lines.append(f"    desc: {i.description[:200].replace(chr(10), ' ')}")
        lines.append("")

    if not issues:
        lines.append("  (none)")
    return lines
