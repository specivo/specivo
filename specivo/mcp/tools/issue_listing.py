"""The issue lines of ``specivo_list_version_issues`` and ``specivo_list_sprint_issues``."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.mirror_lines import marked, outside_issue_ids
from specivo.mcp.tools.estimates import hours_suffix, listing_totals, spent_by_issue
from specivo.mcp.untrusted import content_block, one_line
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
    all_ids: Select[Any],
) -> list[str]:
    """The lines after a listing's header: the hours totals, then one entry per issue of the page.

    *all_ids* selects the ids of every issue of the listing (unpaged); the
    totals line and the per-issue hours are left out at ``fields="minimal"``.
    Names and subjects are on one line each; at ``fields="full"`` the entries carry the start of each description, so
    they are one content block (:mod:`specivo.mcp.untrusted`), as search hits are.
    """
    lines: list[str] = []
    spent: dict[int, Decimal] = {}
    if fields != "minimal":
        totals = await listing_totals(session, user, project, all_ids)
        lines.append(totals.line())
        if totals.spent_visible:
            spent = await spent_by_issue(session, user, project, [i.id for i in issues])
    lines.append("")
    settings_by_project = {pid: await load_project_settings(session, pid) for pid in {i.project_id for i in issues}}

    outside = await outside_issue_ids(session, [i.id for i in issues])
    entries: list[str] = []
    for i in issues:
        if fields == "minimal":
            entries.append(marked(f"  {i.display_key}  {one_line(i.subject)}", i.id in outside))
            continue
        assigned = f" → {one_line(i.assigned_to.display_name)}" if i.assigned_to else ""
        status_name = one_line(i.status.name) if i.status else "?"
        tracker_name = one_line(i.tracker.name) if i.tracker else "?"
        priority_name = one_line(i.priority.name) if i.priority else "?"
        entries.append(
            marked(
                f"  {i.display_key}  [{status_name}]  {tracker_name}  {priority_name}  {one_line(i.subject)}{assigned}"
                + hours_suffix(i, spent),
                i.id in outside,
            )
        )
        if fields == "full":
            entries.extend(_full_lines(i, settings_by_project.get(i.project_id)))

    if not issues:
        return [*lines, "  (none)"]
    return [*lines, *(content_block(entries, "issues") if fields == "full" else entries)]


def _full_lines(issue: Issue, settings: Any) -> list[str]:
    """The extra lines of ``fields="full"``: progress, metadata, the start of the description, a blank line."""
    lines = [f"    done={issue.done_ratio}%  sprint_id={issue.sprint_id}  version_id={issue.fixed_version_id}"]
    effective_metadata = merge_computed(issue.issue_metadata, settings)
    if effective_metadata:
        lines.append(f"    metadata={effective_metadata!r}")
    if issue.description:
        lines.append(f"    desc: {one_line(issue.description[:200])}")
    return [*lines, ""]
