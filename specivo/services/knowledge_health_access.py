"""What one reader may see of a project's knowledge health, worked out once per report.

Reading the report needs what reading the decision log needs: ``view_issues``
or ``view_wiki`` in the project, with its module on
(``decision_access.project_for_reader``: a project the reader may not read and
a missing one are the same 404, an API key limited to other projects included).
Within the report every finding is filtered for the reader, in SQL:

- an **issue** (a subject, or the evidence of a page finding) only when the
  reader may see it where it is: ``view_issues`` with issue tracking on in its
  project (:attr:`ReaderAccess.issue_projects`), and the issue visibility of
  their roles, private issues and the key's project limit included
  (:attr:`ReaderAccess.issue_clause`, ``module_visible_issues_clause``);
- a **wiki page** only with ``view_wiki`` and the wiki module on in the project
  (:attr:`ReaderAccess.wiki`), and never one in the trash;
- a **decision** with the decision log's read rule (``view_issues`` or
  ``view_wiki``), which the report itself needs;
- a **comment** that is a private note only to its author or with
  ``view_private_notes``, subject to the person's rights for a bound agent.

A finding is left out, from the rows and from the counts, when its subject or
any evidence it would show is hidden from the reader.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_

from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.services import decision_access, private_note_access
from specivo.services.permission_service import Permission, projects_granting

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


@dataclass(frozen=True, slots=True)
class ReaderAccess:
    """What *reader* may see in and around *project*; see the module docstring."""

    reader: User
    project: Project
    #: ``view_issues`` with issue tracking on, in the report's project.
    issues: bool
    #: ``view_wiki`` with the wiki on, in the report's project.
    wiki: bool
    note_grant: private_note_access.NoteGrant
    #: The projects whose issues the reader may view (module on), the report's own included when it is one.
    issue_projects: frozenset[int]
    #: The projects whose wiki the reader may read (module on).
    wiki_projects: frozenset[int]
    #: ``module_visible_issues_clause``: ``IssueService.visible_issues_clause`` and issue tracking on.
    issue_clause: ColumnElement[bool] | None
    #: ``meeting_visibility.visible_meetings_clause``: the meetings (``Meeting``) the reader may open.
    meeting_clause: ColumnElement[bool]

    @property
    def decisions(self) -> bool:
        """The decision log's read rule (``decision_access``)."""
        return self.issues or self.wiki

    def visible_issue(self) -> ColumnElement[bool]:
        """The issues (``Issue``, unaliased) the reader may see, in any project."""
        where: ColumnElement[bool] = id_in(Issue.project_id, sorted(self.issue_projects))
        return where if self.issue_clause is None else and_(where, self.issue_clause)

    def readable_note(self) -> ColumnElement[bool]:
        """The comments in the report's project whose text the reader may read."""
        return self.note_grant.clause(self.reader.id)


async def reader_access(session: AsyncSession, reader: User, project: Project) -> ReaderAccess:
    """Work out :class:`ReaderAccess` for *reader* in *project* (a few membership queries, cached per session)."""
    from specivo.services.issue_module_clause import module_visible_issues_clause
    from specivo.services.meeting_visibility import visible_meetings_clause

    candidates = await decision_access.candidate_projects(session, reader)
    issue_projects = await projects_granting(session, reader, candidates, Permission.VIEW_ISSUES, module=True)
    wiki_projects = await projects_granting(session, reader, candidates, Permission.VIEW_WIKI, module=True)
    note_grant = private_note_access.NoteGrant.HIDDEN
    if project.id in issue_projects:
        note_grant = await private_note_access.project_grant(session, reader, project.id)
    return ReaderAccess(
        reader=reader,
        project=project,
        issues=project.id in issue_projects,
        wiki=project.id in wiki_projects,
        note_grant=note_grant,
        issue_projects=frozenset(issue_projects),
        wiki_projects=frozenset(wiki_projects),
        issue_clause=await module_visible_issues_clause(session, reader),
        meeting_clause=await visible_meetings_clause(session, reader),
    )
