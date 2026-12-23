"""The versions and sprints the meeting form offers, and the check of what it posts.

The form picks both through a search-as-you-type field (``filterCombobox``),
so the candidates are read a page at a time. One rule decides what the field
suggests and what the server accepts from it:

- **Versions**: those the reader may see from the project (shared ones
  included, ``VersionService.visible_versions``) that are not closed, in
  picker order (``picker_order``);
- **Sprints**: the project's sprints that are not completed, the earliest
  first;
- plus, on an existing meeting, its own version and sprint, even when closed
  or completed since, so saving the form keeps them.

``MeetingService`` checks on every write that the version is visible and the
sprint belongs to the project; :meth:`MeetingFormChoices.check` adds the
form's narrower rule on top, for the web form only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select

from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import format_date
from specivo.core.i18n import gettext as _
from specivo.models.project import Project
from specivo.models.sprint import Sprint
from specivo.services.version_service import VersionService, picker_order

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User
    from specivo.models.version import Version

#: The most rows one page of suggestions may ask for.
MAX_PAGE = 50


@dataclass(frozen=True, slots=True)
class Choice:
    """One version or sprint as the form shows it: its id, its name and a short note beside it."""

    id: int
    name: str
    note: str = ""

    def as_row(self) -> dict[str, object]:
        return {"id": self.id, "name": self.name, "note": self.note}


@dataclass(frozen=True, slots=True)
class FormChoices:
    """The version and sprint the form shows as chosen (None when none is)."""

    version: Choice | None = None
    sprint: Choice | None = None


def _version_status(status: str) -> str:
    return {"locked": _("Locked"), "closed": _("Closed")}.get(status, "")


def _sprint_status(status: str) -> str:
    return {"active": _("Active"), "planned": _("Planned"), "completed": _("Completed")}.get(status, "")


def _version_choice(version: Version, owner_key: str, project: Project) -> Choice:
    """The project key of a version shared from elsewhere and a status other than open, as the note."""
    notes = [owner_key] if owner_key and owner_key != project.key else []
    status = _version_status(version.status)
    return Choice(version.id, version.name, " · ".join([*notes, status] if status else notes))


def _sprint_choice(sprint: Sprint) -> Choice:
    """The sprint's status and its dates, as the note."""
    notes = [_sprint_status(sprint.status)]
    if sprint.start_date is not None and sprint.end_date is not None:
        notes.append(f"{format_date(sprint.start_date)} – {format_date(sprint.end_date)}")
    return Choice(sprint.id, sprint.name, " · ".join(n for n in notes if n))


def _kept(meeting: Meeting | None) -> tuple[int | None, int | None]:
    if meeting is None:
        return None, None
    return meeting.fixed_version_id, meeting.sprint_id


class MeetingFormChoices:
    """See the module docstring."""

    async def _versions(self, session: AsyncSession, project: Project, reader: User, keep: int | None) -> list[Version]:
        visible = await VersionService().visible_versions(session, project, reader)
        return picker_order(v for v in visible if v.status != "closed" or v.id == keep)

    async def _owner_keys(self, session: AsyncSession, versions: list[Version]) -> dict[int, str]:
        owner_ids = {v.project_id for v in versions}
        if not owner_ids:
            return {}
        rows = await session.execute(select(Project.id, Project.key).where(Project.id.in_(owner_ids)))
        return {pid: key for pid, key in rows.tuples()}

    async def versions(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
        meeting: Meeting | None = None,
        *,
        query: str = "",
        offset: int = 0,
        limit: int = 20,
    ) -> list[Choice]:
        """A page of the versions the form offers whose name holds *query* (ignoring case)."""
        wanted = query.strip().casefold()
        rows = await self._versions(session, project, reader, _kept(meeting)[0])
        if wanted:
            rows = [v for v in rows if wanted in v.name.casefold()]
        page = rows[offset : offset + min(limit, MAX_PAGE)]
        keys = await self._owner_keys(session, page)
        return [_version_choice(v, keys.get(v.project_id, ""), project) for v in page]

    def _sprint_query(self, project: Project, keep: int | None) -> Select[Sprint]:
        allowed = Sprint.status != "completed"
        if keep is not None:
            allowed = or_(allowed, Sprint.id == keep)
        return select(Sprint).where(Sprint.project_id == project.id, allowed)

    async def sprints(
        self,
        session: AsyncSession,
        project: Project,
        meeting: Meeting | None = None,
        *,
        query: str = "",
        offset: int = 0,
        limit: int = 20,
    ) -> list[Choice]:
        """A page of the sprints the form offers whose name holds *query* (ignoring case), the earliest first."""
        stmt = self._sprint_query(project, _kept(meeting)[1])
        wanted = query.strip().lower()
        if wanted:
            # strpos, not LIKE: the text is matched as typed, % and _ included.
            stmt = stmt.where(func.strpos(func.lower(Sprint.name), wanted) > 0)
        stmt = stmt.order_by(Sprint.start_date.asc().nullslast(), Sprint.name, Sprint.id)
        rows = await session.scalars(stmt.offset(offset).limit(min(limit, MAX_PAGE)))
        return [_sprint_choice(s) for s in rows]

    async def chosen(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
        meeting: Meeting | None,
        version_id: str,
        sprint_id: str,
    ) -> FormChoices:
        """The version and sprint the form shows as chosen; an id the form may not offer shows as none."""
        version = await self._version_by_id(session, project, reader, meeting, _as_id(version_id))
        sprint = await self._sprint_by_id(session, project, meeting, _as_id(sprint_id))
        return FormChoices(version=version, sprint=sprint)

    async def _version_by_id(
        self, session: AsyncSession, project: Project, reader: User, meeting: Meeting | None, version_id: int | None
    ) -> Choice | None:
        if version_id is None:
            return None
        rows = await self._versions(session, project, reader, _kept(meeting)[0])
        found = next((v for v in rows if v.id == version_id), None)
        if found is None:
            return None
        keys = await self._owner_keys(session, [found])
        return _version_choice(found, keys.get(found.project_id, ""), project)

    async def _sprint_by_id(
        self, session: AsyncSession, project: Project, meeting: Meeting | None, sprint_id: int | None
    ) -> Choice | None:
        if sprint_id is None:
            return None
        stmt = self._sprint_query(project, _kept(meeting)[1]).where(Sprint.id == sprint_id)
        found = await session.scalar(stmt)
        return _sprint_choice(found) if found is not None else None

    async def check(
        self,
        session: AsyncSession,
        project: Project,
        reader: User,
        meeting: Meeting | None,
        version_id: int | None,
        sprint_id: int | None,
    ) -> None:
        """422 on the field unless the form may offer the version and the sprint (see the module docstring)."""
        if version_id is not None and await self._version_by_id(session, project, reader, meeting, version_id) is None:
            raise ValidationError(
                _("Choose an open version of this project or one shared with it."), field="fixed_version_id"
            )
        if sprint_id is not None and await self._sprint_by_id(session, project, meeting, sprint_id) is None:
            raise ValidationError(_("Choose a sprint of this project that is not completed."), field="sprint_id")


def _as_id(value: str) -> int | None:
    """A posted id as a number; anything else (empty, text, out of range) is no id."""
    if not value.isdecimal() or len(value) > 10 or int(value) > MAX_DB_INT:
        return None
    return int(value)
