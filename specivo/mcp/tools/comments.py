"""MCP tools: issue comments and their change history."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import prefixed, public_url
from specivo.core.exceptions import ValidationError
from specivo.mcp.client_context import mcp_api_key_id_var
from specivo.mcp.mirror_lines import marked
from specivo.mcp.tools._common import _issue_svc, _journal_svc, _log_tool, _require_permission
from specivo.mcp.untrusted import content, one_line
from specivo.models.attachment import Attachment
from specivo.models.journal import (
    ATTACHMENT_DETAIL,
    JOURNAL_SOURCE_FORGE,
    RECURRING_DETAIL,
    RELATION_DELAY_DETAIL,
    SCHEDULE_DETAIL,
    SPRINT_DETAIL,
    JournalDetail,
)
from specivo.models.user import User
from specivo.services.activity_lookups import ActivityLookups, activity_lookup_maps
from specivo.services.attachment_service import AttachmentService
from specivo.services.security_audit_service import AuditEvent


async def _add_comment(
    session: AsyncSession,
    user: User,
    issue_ref: str,
    notes: str,
) -> str:
    issue = await _issue_svc.get_by_display_key(session, issue_ref, user=user)
    await _require_permission(session, user, issue.project_id, "add_issue_notes")
    journal = await _journal_svc.add_comment(session, issue, user, notes, api_key_id=mcp_api_key_id_var.get())
    await session.flush()
    await _log_tool(session, user, AuditEvent.COMMENT_ADDED, "add_comment", {"issue_ref": issue_ref})
    return f"Added comment to {issue.display_key} (journal #{journal.sequence}).\nNotes: {one_line(notes[:100])}"


async def _list_comments(
    session: AsyncSession,
    user: User,
    issue_ref: str,
    limit: int = 10,
    offset: int = 0,
    order: str = "desc",
    include_changes: bool = False,
) -> str:
    """Return a paginated, formatted list of comments for an issue.

    Only comments are returned (a ``notes`` body or files attached), each
    with the files the user may open; pure field-change journals are
    excluded, unless *include_changes*: then every
    entry is listed with its field changes, named and left out as the issue
    page does for the same user (see :mod:`specivo.services.activity_lookups`).
    """
    # Validate inputs up front — fail fast before DB work.
    if not isinstance(limit, int) or limit < 1 or limit > 50:
        raise ValidationError("limit must be an integer between 1 and 50")
    if not isinstance(offset, int) or offset < 0:
        raise ValidationError("offset must be a non-negative integer")
    if order not in ("asc", "desc"):
        raise ValidationError("order must be 'asc' or 'desc'")

    issue = await _issue_svc.get_by_display_key(session, issue_ref, user=user)
    # Permission check BEFORE any data is returned.
    await _require_permission(session, user, issue.project_id, "view_issues")

    comments, total = await _journal_svc.list_comments(
        session, issue.id, limit=limit, offset=offset, order=order, include_changes=include_changes
    )
    names = await activity_lookup_maps(session, user, comments, people_by_login=False) if include_changes else None
    files = await AttachmentService().comment_attachments(session, comments, user)

    end = offset + len(comments)
    what = "History" if include_changes else "Comments"
    header = f"{what} for {issue.display_key} ({total} total, showing {offset}..{end}):"
    lines: list[str] = [header, ""]

    if not comments:
        lines.append("  (none)")
    else:
        for j in comments:
            author = one_line(j.user.display_name) if j.user else "(unknown)"
            lines.append(marked(f"[#{j.id}] {author}  {j.created_at}", j.source == JOURNAL_SOURCE_FORGE))
            if names is not None:
                shown = [d for d in j.details if not names.hides(d, anonymous=user.is_anonymous)]
                lines.extend(f"  * {one_line(_change_line(d, names))}" for d in shown)
            # Each comment its own block, so no comment can pass for the header of another.
            lines.extend(content(j.notes, f"comment #{j.id}"))
            if j.edited_at is not None:
                lines.append(f"  (edited {j.edited_at})")
            if j.id in files:
                lines.append("  Attachments:")
                lines.extend(f"    - {_file_line(a)}" for a in files[j.id])
            lines.append("")

    if end < total:
        lines.append(f"(more: use offset={end})")

    await _log_tool(
        session,
        user,
        AuditEvent.ISSUE_READ,
        "list_comments",
        {"issue_ref": issue_ref, "limit": limit, "offset": offset, "order": order},
        project_id=issue.project_id,
    )
    return "\n".join(lines).rstrip() + "\n"


def _file_line(attachment: Attachment) -> str:
    """One file of a comment: name, size, type, id and where to download it."""
    url = AttachmentService.download_url(attachment.id)
    where = public_url(url) or prefixed(url)
    kind = one_line(attachment.content_type or "application/octet-stream")
    name = one_line(attachment.filename)
    return f"{name} ({_size(attachment.filesize)}, {kind}) id {attachment.id}: {where}"


def _size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _schedule_line(detail: JournalDetail, names: ActivityLookups) -> str:
    """A move of a scheduling cascade: what it followed, by key only when the user may see that issue."""
    ref = names.schedule_ref(detail, anonymous=False)
    if detail.prop_key == "parent":
        return f"rescheduled with its parent {ref}" if ref else "rescheduled with its parent issue"
    days = detail.old_value or ""
    delay = f" (delay {days} day{'' if days in ('1', '-1') else 's'})" if days else ""
    return f"rescheduled: follows {ref}{delay}" if ref else f"rescheduled: follows a preceding issue{delay}"


def _relation_delay_line(detail: JournalDetail, _names: ActivityLookups) -> str:
    """A precedes relation's delay changed; shown only to readers who may see the other issue (``hides``)."""
    return f"relation delay to {detail.prop_key}: {detail.old_value or '(none)'} -> {detail.new_value or '(none)'} days"


def _sprint_line(detail: JournalDetail, names: ActivityLookups) -> str:
    return f"sprint {names.sprint_name(detail)} (id {detail.old_value}) {detail.prop_key}"


def _recurring_line(detail: JournalDetail, names: ActivityLookups) -> str:
    """Generated from a recurring pattern: named only when the user may see the pattern."""
    name = names.pattern_name(detail)
    return (
        f"created from recurring pattern {name} (id {detail.old_value})" if name else "created from a recurring pattern"
    )


#: Changes that are no field change, by ``JournalDetail.property``.
_SPECIAL_LINES = {
    RECURRING_DETAIL: _recurring_line,
    SPRINT_DETAIL: _sprint_line,
    SCHEDULE_DETAIL: _schedule_line,
    RELATION_DELAY_DETAIL: _relation_delay_line,
}


def _change_line(detail: JournalDetail, names: ActivityLookups) -> str:
    """One field change as text: a value naming a record shows its name and id, when the user may see it."""
    if detail.property == "relation":
        verb = "added" if detail.new_value and not detail.old_value else "removed"
        return f"relation {detail.prop_key} {verb}: {detail.new_value or detail.old_value}"
    special = _SPECIAL_LINES.get(detail.property)
    if special is not None:
        return special(detail, names)
    if detail.property == ATTACHMENT_DETAIL:
        removed = detail.old_value is not None and detail.new_value is None
        name = names.attachment_name(detail)
        verb = "deleted" if removed else "added"
        return f"file {name} {verb}" if name else f"file {verb}"
    if detail.prop_key in ("description", "issue_metadata"):
        return f"{detail.prop_key} updated"

    def shown(value: str | None) -> str:
        if value is None or value == "":
            return "(none)"
        name = names.name(detail, value)
        return f"{name} (id {value})" if name is not None else value

    field_name = names.field_label(detail)
    label = detail.prop_key if field_name is None else f"{field_name} ({detail.prop_key}, custom field)"
    return f"{label}: {shown(detail.old_value)} -> {shown(detail.new_value)}"
