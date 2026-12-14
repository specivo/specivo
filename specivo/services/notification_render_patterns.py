"""Render ``system`` notification rows about a recurring pattern (``data["subject"]``).

The only such row today tells a pattern's previous author that someone took
the series over (``recurring_take_over.notify_previous_author``). As every
row, it stores ids only; the pattern's name and link are resolved when the
row is read, and only when the reader may see the pattern now
(``pattern_visibility``). Otherwise the row renders as "An item you can no
longer access", with no project, actors or changes.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import notification_templates as tpl
from specivo.models.notification import Notification, NotificationKind
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User

if TYPE_CHECKING:
    from specivo.services.notification_render import NotificationView

#: The ``data["subject"]["type"]`` of a row about a recurring pattern.
PATTERN_SUBJECT = "recurring_pattern"

VisiblePatterns = dict[int, tuple[RecurringPattern, Project]]


def pattern_id_of(row: Notification) -> int | None:
    """The recurring pattern a ``system`` *row* is about, or None."""
    if row.kind != NotificationKind.SYSTEM:
        return None
    subject = (row.data or {}).get("subject")
    if not isinstance(subject, dict) or subject.get("type") != PATTERN_SUBJECT:
        return None
    pattern_id = subject.get("id")
    return pattern_id if type(pattern_id) is int else None


async def visible_patterns(session: AsyncSession, reader: User, rows: Sequence[Notification]) -> VisiblePatterns:
    """The patterns *rows* are about that *reader* may see now, with their projects."""
    ids = {pid for pid in (pattern_id_of(row) for row in rows) if pid is not None}
    if not ids:
        return {}
    from specivo.services import pattern_visibility

    stmt = select(RecurringPattern, Project).join(Project, Project.id == RecurringPattern.project_id)
    found = (await session.execute(stmt.where(RecurringPattern.id.in_(ids)))).all()
    if not found:
        return {}
    clause = await pattern_visibility.visible_in_projects_clause(session, reader, {p.id: p for _, p in found}.values())
    seen = set(
        (await session.execute(select(RecurringPattern.id).where(RecurringPattern.id.in_(ids), clause))).scalars()
    )
    return {pattern.id: (pattern, project) for pattern, project in found if pattern.id in seen}


def subject_visible(row: Notification, patterns: VisiblePatterns) -> bool:
    """Whether *row* is about no pattern, or about one in *patterns*."""
    pattern_id = pattern_id_of(row)
    return pattern_id is None or pattern_id in patterns


def with_patterns(
    views: list[NotificationView], rows: Sequence[Notification], patterns: VisiblePatterns
) -> list[NotificationView]:
    """*views* with each row about a pattern completed (or made inaccessible) from *patterns*."""
    return [_pattern_view(view, row, patterns) for view, row in zip(views, rows, strict=True)]


def _pattern_view(view: NotificationView, row: Notification, patterns: VisiblePatterns) -> NotificationView:
    from specivo.services.notification_render import ProjectView, SubjectView, join_names

    pattern_id = pattern_id_of(row)
    if pattern_id is None:
        return view
    found = patterns.get(pattern_id)
    if found is None:
        view.accessible = False
        view.project, view.subject = None, None
        view.actors, view.actor_count, view.changes = [], 0, []
        view.title = str(tpl.INACCESSIBLE_TITLE)
        return view
    pattern, project = found
    key = quote(project.key, safe="")
    view.accessible = True
    view.project = ProjectView(project.key, project.name)
    view.subject = SubjectView(
        ref=project.key,
        title=pattern.name,
        url=f"/projects/{key}/recurring-patterns/{pattern.id}/",
        type=PATTERN_SUBJECT,
    )
    visible = [a.name for a in view.actors if a.id is not None]
    hidden = sum(1 for a in view.actors if a.id is None)
    if row.event_count > 1:
        view.title = tpl.PATTERN_TAKEN_OVER_GROUPED.format(count=row.event_count, actors=join_names(visible, hidden))
    else:
        actor = view.actors[0].name if view.actors else str(tpl.SOMEONE)
        view.title = tpl.PATTERN_TAKEN_OVER_SINGLE.format(actor=actor)
    return view
