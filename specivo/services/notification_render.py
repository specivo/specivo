"""Turn notification rows into what a reader sees: sentences, names, links and an excerpt.

A row stores ids and structure only. Everything a person reads is resolved
here, when the row is shown, in the active locale and under the reader's
current permissions:

* the issue, only when the reader may see it now
  (``IssueService.visible_issues_clause``). A row whose issue the reader can
  no longer see renders as "An item you can no longer access": no project,
  subject, link, excerpt, actors or changes;
* for a ``meeting`` row, the meeting, only when the reader may open it now
  (``meeting_visibility.visible_meetings_clause``), with the same fallback;
  its changes are field names only;
* for a ``system`` row about a recurring pattern, the pattern, only when the
  reader may see it now (``notification_render_patterns``), with the same
  fallback; an incoming mail alert only while the reader is an administrator
  (``notification_render_inbound``);
* for a ``conversation`` row, the chat, only when the reader may open it now
  (``notification_render_chats``), with the same fallback;
* the journal, with the private note rule (``view_private_notes`` in the
  project, or the reader wrote it); an unreadable journal gives no excerpt
  and no anchor;
* actors, only those the reader may list (``visible_users_clause``); on a
  ``meeting`` row read by an agent, only those its person may list too
  (``meeting_visibility``, rule 5); anyone else is "Someone", without an id;
* field names and values through :mod:`specivo.services.activity_lookups`, as
  the issue history names them.

One page is rendered in one batch: a constant number of queries whatever the
number of rows. Call it inside ``recipient_locale`` to render for someone
other than the current request (mail).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import quote

from babel.lists import format_list
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import notification_templates as tpl
from specivo.core.i18n import LOCALE_ERRORS, get_locale
from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.meeting import Meeting
from specivo.models.notification import Notification, NotificationKind, NotificationReason
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import notification_render_chats as render_chats
from specivo.services import notification_render_inbound as render_inbound
from specivo.services import notification_render_patterns as render_patterns
from specivo.services.activity_lookups import ActivityLookups, activity_lookup_maps, is_parent_change, lookup_key
from specivo.services.metadata_fields import humanise
from specivo.services.permission_service import Permission, projects_granting
from specivo.services.user_listing import visible_users_clause

logger = logging.getLogger(__name__)

#: Characters of the journal notes shown under a notification.
EXCERPT_LENGTH = 200
#: Names spelled out in a title before "and N others".
TITLE_NAMES = 3

_WHITESPACE = re.compile(r"\s+")


@dataclass(slots=True)
class ProjectView:
    key: str
    name: str


@dataclass(slots=True)
class SubjectView:
    ref: str
    title: str
    url: str
    type: str = "issue"


@dataclass(slots=True)
class ActorView:
    id: int | None
    name: str
    is_agent: bool = False
    # "AI agent" or "Automation" for an actor that is not a person.
    agent_label: str | None = None


@dataclass(slots=True)
class ChangeView:
    field: str
    label: str
    old: str | None = None
    new: str | None = None


@dataclass(slots=True)
class NotificationView:
    """One row as the reader sees it now; the API item is built from it."""

    id: int
    kind: str
    reason: str
    kind_label: str
    reason_label: str
    read_at: datetime | None
    done_at: datetime | None
    created_at: datetime
    last_event_at: datetime
    event_count: int
    accessible: bool
    title: str
    issue_id: int | None = None
    project: ProjectView | None = None
    subject: SubjectView | None = None
    actors: list[ActorView] = field(default_factory=list)
    actor_count: int = 0
    changes: list[ChangeView] = field(default_factory=list)
    excerpt: str | None = None

    @property
    def is_unread(self) -> bool:
        return self.read_at is None and self.done_at is None

    @property
    def is_done(self) -> bool:
        return self.done_at is not None

    @property
    def actor_id(self) -> int | None:
        """The latest actor the reader may see, for an avatar."""
        return next((a.id for a in self.actors if a.id is not None), None)

    @property
    def url(self) -> str | None:
        return self.subject.url if self.subject is not None else None


def excerpt(notes: str | None) -> str | None:
    """The first :data:`EXCERPT_LENGTH` characters of *notes* as plain text, whitespace collapsed."""
    if not notes:
        return None
    text = _WHITESPACE.sub(" ", notes).strip()
    if not text:
        return None
    if len(text) <= EXCERPT_LENGTH:
        return text
    return text[:EXCERPT_LENGTH].rstrip() + "…"


def join_names(names: Sequence[str], hidden: int = 0) -> str:
    """Names joined for the active locale ("Maya, Ivan and Lee"), with "and N others" past :data:`TITLE_NAMES`."""
    shown = list(names)
    others = hidden
    if len(shown) > TITLE_NAMES:
        others += len(shown) - (TITLE_NAMES - 1)
        shown = shown[: TITLE_NAMES - 1]
    if not shown:
        return str(tpl.SOMEONE)
    if others:
        shown.append(tpl.OTHER_ACTORS.format(count=others))
    return _format_list(shown)


def _format_list(names: Sequence[str]) -> str:
    try:
        return str(format_list(list(names), locale=get_locale()))
    except LOCALE_ERRORS:  # an unknown locale must not break a page
        return ", ".join(names)


def _field_label(name: str) -> str:
    label = tpl.FIELD_LABELS.get(name)
    return str(label) if label is not None else humanise(name)


def _combined_changes(data: dict[str, Any]) -> list[tuple[str, str | None, str | None]]:
    """``(field, old, new)`` over all events of a row: the first old value and the last new one per field."""
    order: list[str] = []
    values: dict[str, list[str | None]] = {}
    for event in data.get("events") or []:
        for change in event.get("changes") or []:
            name = change.get("field")
            if not isinstance(name, str) or not name:
                continue
            if name not in values:
                order.append(name)
                values[name] = [change.get("old"), change.get("new")]
            else:
                values[name][1] = change.get("new")
    return [(name, values[name][0], values[name][1]) for name in order]


def _cascade_title(row: Notification, view: NotificationView) -> str | None:
    """The title of a row standing alone for a batched scheduling cascade: "... rescheduled this and N others"."""
    events = (row.data or {}).get("events") or []
    count = events[-1].get("cascade_issues") if row.event_count == 1 and events else None
    if not isinstance(count, int) or count < 2:
        return None
    actor = view.actors[0].name if view.actors else str(tpl.SOMEONE)
    return tpl.RESCHEDULED_WITH_OTHERS.format(actor=actor, count=count - 1)


def _actor_ids(row: Notification) -> list[int]:
    ids = [int(i) for i in (row.data or {}).get("actor_ids") or [] if i is not None]
    if not ids and row.actor_id is not None:
        ids = [row.actor_id]
    return ids


class NotificationRenderer:
    """Renders a page of one reader's rows in one batch."""

    async def render(self, session: AsyncSession, reader: User, rows: Sequence[Notification]) -> list[NotificationView]:
        if not rows:
            return []
        issues = await self._visible_issues(session, reader, {r.issue_id for r in rows if r.issue_id is not None})
        meetings = await _visible_meetings(session, reader, rows)
        patterns = await render_patterns.visible_patterns(session, reader, rows)
        accessible = [
            r for r in rows if _subject_visible(r, issues, meetings) and render_patterns.subject_visible(r, patterns)
        ]
        journals = await self._readable_journals(session, reader, accessible, issues)
        actors = await self._row_actors(session, reader, accessible)
        changes = {r.id: _combined_changes(r.data or {}) for r in accessible}
        names = await self._lookups(session, reader, accessible, changes)
        views = [self._view(r, issues, journals, actors.get(r.id, {}), changes.get(r.id, []), names) for r in rows]
        views = await render_chats.complete(session, reader, views, rows)
        views = render_patterns.with_patterns(_with_meetings(views, rows, meetings), rows, patterns)
        return render_inbound.with_inbound(views, rows, reader, await render_inbound.source_names(session, rows))

    # ------------------------------------------------------------------
    # Batch loads
    # ------------------------------------------------------------------

    async def _visible_issues(
        self, session: AsyncSession, reader: User, issue_ids: set[int]
    ) -> dict[int, tuple[Issue, Project]]:
        if not issue_ids:
            return {}
        from specivo.services.issue_service import IssueService

        stmt = select(Issue, Project).join(Project, Project.id == Issue.project_id).where(id_in(Issue.id, issue_ids))
        clause = await IssueService().visible_issues_clause(session, reader)
        if clause is not None:
            stmt = stmt.where(clause)
        return {issue.id: (issue, project) for issue, project in (await session.execute(stmt)).all()}

    async def _readable_journals(
        self,
        session: AsyncSession,
        reader: User,
        rows: Iterable[Notification],
        issues: dict[int, tuple[Issue, Project]],
    ) -> dict[int, Journal]:
        """The rows' journals the reader may read: not private, written by the reader, or ``view_private_notes``."""
        wanted = {r.journal_id: r.issue_id for r in rows if r.journal_id is not None and r.issue_id is not None}
        if not wanted:
            return {}
        stmt = select(Journal).where(id_in(Journal.id, wanted))
        found = {j.id: j for j in (await session.execute(stmt)).scalars() if wanted.get(j.id) == j.issue_id}
        private_projects = {
            j.project_id for j in found.values() if j.is_private and j.user_id != reader.id and j.issue_id in issues
        }
        allowed: set[int] = set()
        if private_projects:
            projects = {p.id: p for _, p in issues.values() if p.id in private_projects}
            allowed = await projects_granting(session, reader, projects.values(), Permission.VIEW_PRIVATE_NOTES)
        return {
            jid: j for jid, j in found.items() if not j.is_private or j.user_id == reader.id or j.project_id in allowed
        }

    async def _row_actors(
        self, session: AsyncSession, reader: User, rows: Sequence[Notification]
    ) -> dict[int, dict[int, ActorView]]:
        """The actors each of *rows* may name, by row id.

        A ``meeting`` row names only actors the reader and an agent's person
        may both list (:func:`_meeting_viewers`); any other row, those the
        reader may list.
        """
        ids: dict[bool, set[int]] = {True: set(), False: set()}
        for row in rows:
            ids[row.meeting_id is not None].update(_actor_ids(row))
        plain = await self._actors(session, [reader], ids[False])
        bound = await self._actors(session, await _meeting_viewers(session, reader), ids[True])
        return {row.id: bound if row.meeting_id is not None else plain for row in rows}

    async def _actors(self, session: AsyncSession, viewers: Sequence[User], ids: set[int]) -> dict[int, ActorView]:
        """The actors every one of *viewers* may list, by id; anyone missing renders as "Someone"."""
        if not ids:
            return {}
        stmt = select(User.id, User.display_name, User.login, User.is_service_account).where(id_in(User.id, ids))
        for viewer in viewers:
            visible = await visible_users_clause(session, viewer)
            if visible is not None:
                stmt = stmt.where(visible)
        out: dict[int, ActorView] = {}
        for row in (await session.execute(stmt)).all():
            automation = str(row.login).startswith("$")
            is_agent = bool(row.is_service_account) or automation
            label = None
            if automation:
                label = str(tpl.AUTOMATION_LABEL)
            elif is_agent:
                label = str(tpl.AGENT_LABEL)
            out[int(row.id)] = ActorView(int(row.id), row.display_name, is_agent, label)
        return out

    async def _lookups(
        self,
        session: AsyncSession,
        reader: User,
        rows: Sequence[Notification],
        changes: dict[int, list[tuple[str, str | None, str | None]]],
    ) -> ActivityLookups:
        """Names for the ids the rows' changes hold, by the issue history's rules."""
        pseudo = [
            SimpleNamespace(
                project_id=row.project_id,
                details=[
                    JournalDetail(property="attr", prop_key=name, old_value=old, new_value=new)
                    for name, old, new in changes.get(row.id, [])
                ],
            )
            for row in rows
            if changes.get(row.id)
        ]
        if not pseudo:
            return ActivityLookups()
        return await activity_lookup_maps(session, reader, cast("list[Journal]", pseudo), people_by_login=False)

    # ------------------------------------------------------------------
    # One row
    # ------------------------------------------------------------------

    def _view(
        self,
        row: Notification,
        issues: dict[int, tuple[Issue, Project]],
        journals: dict[int, Journal],
        actors: dict[int, ActorView],
        changes: list[tuple[str, str | None, str | None]],
        names: ActivityLookups,
    ) -> NotificationView:
        view = NotificationView(
            id=row.id,
            kind=row.kind,
            reason=row.reason,
            kind_label=str(tpl.KIND_LABELS.get(row.kind, row.kind)),
            reason_label=str(tpl.REASON_LABELS.get(row.reason, row.reason)),
            read_at=row.read_at,
            done_at=row.done_at,
            created_at=row.created_at,
            last_event_at=row.last_event_at,
            event_count=row.event_count,
            accessible=False,
            title=str(tpl.INACCESSIBLE_TITLE),
        )
        found = issues.get(row.issue_id) if row.issue_id is not None else None
        if row.issue_id is not None and found is None:
            return view

        view.accessible = True
        view.issue_id = row.issue_id
        journal = journals.get(row.journal_id) if row.journal_id is not None else None
        if found is not None:
            issue, project = found
            anchor = f"#journal-{journal.id}" if journal is not None else ""
            view.project = ProjectView(project.key, project.name)
            view.subject = SubjectView(
                ref=issue.display_key,
                title=issue.subject,
                url=f"/issue/{quote(issue.display_key, safe='')}/{anchor}",
            )
        if journal is not None:
            view.excerpt = excerpt(journal.notes)

        ids = _actor_ids(row)
        view.actors = [actors.get(i) or ActorView(None, str(tpl.SOMEONE)) for i in ids]
        view.actor_count = len(ids)
        view.changes = self._changes(changes, names)
        view.title = self._row_title(row, view)
        return view

    def _changes(self, changes: list[tuple[str, str | None, str | None]], names: ActivityLookups) -> list[ChangeView]:
        out: list[ChangeView] = []
        for name, old, new in changes:
            detail = JournalDetail(property="attr", prop_key=name, old_value=old, new_value=new)
            if names.hides(detail, anonymous=False):
                continue
            if lookup_key("attr", name) is not None:
                # An id: shown by name only, and left out when the reader may not be shown the record.
                old_shown, new_shown = names.name(detail, old), names.name(detail, new)
            elif is_parent_change(detail):
                old_shown = names.name(detail, old) or old
                new_shown = names.name(detail, new) or new
            else:
                old_shown, new_shown = old, new
            out.append(ChangeView(name, _field_label(name), old_shown, new_shown))
        return out

    def _row_title(self, row: Notification, view: NotificationView) -> str:
        return _cascade_title(row, view) or self._title(row, view)

    def _title(self, row: Notification, view: NotificationView) -> str:
        visible = [a.name for a in view.actors if a.id is not None]
        hidden = sum(1 for a in view.actors if a.id is None)
        reply = row.kind == NotificationKind.COMMENT and row.reason == NotificationReason.REPLY
        if row.event_count > 1:
            grouped = tpl.REPLY_GROUPED if reply else tpl.GROUPED.get(row.kind, tpl.ISSUE_CHANGE_GROUPED)
            return grouped.format(count=row.event_count, actors=join_names(visible, hidden))
        actor = view.actors[0].name if view.actors else str(tpl.SOMEONE)
        if reply:
            return tpl.REPLY_SINGLE.format(actor=actor)
        if row.kind == NotificationKind.STATUS_CHANGE:
            status = next((c.new for c in view.changes if c.field == "status_id" and c.new), None)
            if status is None:
                return tpl.STATUS_CHANGE_SINGLE_UNNAMED.format(actor=actor)
            return tpl.STATUS_CHANGE_SINGLE.format(actor=actor, status=status)
        return tpl.SINGLE.get(row.kind, tpl.ISSUE_CHANGE_SINGLE).format(actor=actor)


async def _meeting_viewers(session: AsyncSession, reader: User) -> list[User]:
    """Who must be able to list an actor named on a ``meeting`` row: the reader, and an agent's person.

    Every meeting read of an agent is bound by the person it acts for, names
    included (``meeting_visibility``, rule 5; ``meeting_participants.people_out``).
    """
    from specivo.services.nameable_users import viewers

    return await viewers(session, reader)


async def _visible_meetings(
    session: AsyncSession, reader: User, rows: Sequence[Notification]
) -> dict[int, tuple[Meeting, Project]]:
    """The meetings of the ``meeting`` rows of *rows* the reader may open now, with their projects."""
    meeting_ids = {r.meeting_id for r in rows if r.meeting_id is not None}
    if not meeting_ids:
        return {}
    from specivo.services.meeting_visibility import visible_meetings_clause

    stmt = (
        select(Meeting, Project)
        .join(Project, Project.id == Meeting.project_id)
        .where(Meeting.id.in_(meeting_ids), await visible_meetings_clause(session, reader))
    )
    return {meeting.id: (meeting, project) for meeting, project in (await session.execute(stmt)).all()}


def _with_meetings(
    views: list[NotificationView], rows: Sequence[Notification], meetings: dict[int, tuple[Meeting, Project]]
) -> list[NotificationView]:
    """*views* with each ``meeting`` row's view completed (or made inaccessible) from *meetings*."""
    return [_meeting_view(v, r, meetings) if r.meeting_id is not None else v for v, r in zip(views, rows, strict=True)]


def _meeting_view(
    view: NotificationView,
    row: Notification,
    meetings: dict[int, tuple[Meeting, Project]],
) -> NotificationView:
    """*view* (built without an issue) completed for a ``meeting`` row, or left inaccessible."""
    found = meetings.get(row.meeting_id or 0)
    if found is None:
        view.accessible = False
        view.actors, view.actor_count, view.changes = [], 0, []
        view.title = str(tpl.INACCESSIBLE_TITLE)
        return view
    meeting, project = found
    from specivo.services.entity_link_types import meeting_ref

    view.accessible = True
    view.project = ProjectView(project.key, project.name)
    view.subject = SubjectView(
        ref=meeting_ref(project.key, meeting.number),
        title=meeting.title,
        url=f"/projects/{quote(project.key, safe='')}/meetings/{meeting.number}/",
        type="meeting",
    )
    fields = [name for name, _old, _new in _combined_changes(row.data or {})]
    view.changes = [ChangeView(name, _meeting_field_label(name)) for name in fields]
    view.title = _meeting_title(row, view, bool(fields))
    return view


def _meeting_title(row: Notification, view: NotificationView, changed: bool) -> str:
    """ "Lee added you to a meeting", "Lee updated a meeting", or "3 meeting updates by Lee and Kim"."""
    if row.event_count > 1:
        visible = [a.name for a in view.actors if a.id is not None]
        hidden = sum(1 for a in view.actors if a.id is None)
        return tpl.MEETING_GROUPED.format(count=row.event_count, actors=join_names(visible, hidden))
    actor = view.actors[0].name if view.actors else str(tpl.SOMEONE)
    single = tpl.MEETING_CHANGED_SINGLE if changed else tpl.MEETING_ADDED_SINGLE
    return single.format(actor=actor)


def _subject_visible(
    row: Notification, issues: dict[int, tuple[Issue, Project]], meetings: dict[int, tuple[Meeting, Project]]
) -> bool:
    """Whether the reader may open what *row* is about (a row about nothing, a system one, always)."""
    if row.issue_id is not None:
        return row.issue_id in issues
    return row.meeting_id is None or row.meeting_id in meetings


def _meeting_field_label(name: str) -> str:
    label = tpl.MEETING_FIELD_LABELS.get(name)
    return str(label) if label is not None else humanise(name)


async def render_notifications(
    session: AsyncSession, reader: User, rows: Sequence[Notification]
) -> list[NotificationView]:
    """Render *rows* for *reader*, in the active locale."""
    return await NotificationRenderer().render(session, reader, rows)
