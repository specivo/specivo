"""One ``issues`` delivery being mirrored, and the link rows it works on.

:func:`find_link` locks the link row of a forge issue. A transfer leaves a
row without an issue under the old forge id (``applied.moved_to``), so an
event of the old repository finds the row that moved on.

A project can have several repositories, each with a webhook secret of its
own, so a delivery only speaks for its own repository (``FoundLink.foreign``),
and the integration only writes to issues of its own project
(:meth:`MirrorWork.owns`).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import Exists, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.hooks.providers import ForgeIssueEvent, provider_label
from specivo.models.issue import Issue
from specivo.models.issue_mirror import LINK_TRANSFERRED, MirroredIssue
from specivo.models.issue_source_ref import IssueSourceRef
from specivo.models.project import Project
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    ISSUES_EVENT,
    RepositoryDelivery,
    RepositoryIntegration,
)
from specivo.models.user import User
from specivo.services.issue_mirror import applied as mirror_applied
from specivo.services.issue_mirror import text as mirror_text


@dataclass(frozen=True, slots=True)
class MirrorWork:
    """The delivery at hand: its event, the integration it came through, and that integration's host."""

    session: AsyncSession
    integration: RepositoryIntegration
    event: ForgeIssueEvent
    host: str
    received_at: datetime

    @property
    def ref(self) -> str:
        """``owner/repo#8``, by the integration's name of the repository."""
        return f"{self.integration.repo_full_name}#{self.event.number}"

    @property
    def repo_id(self) -> str | None:
        """The forge's id of the repository the delivery speaks for: its own word, else the verified one."""
        return self.event.repo_id or self.integration.external_repo_id

    def owns(self, issue: Issue) -> bool:
        """Whether *issue* is still in the integration's project: mirroring was turned on for that one only."""
        return issue.project_id == self.integration.project_id

    @property
    def repository_private(self) -> bool | None:
        """What the delivery says, else what the last verified one said."""
        said = self.event.repo_private
        return self.integration.external_repo_private if said is None else said

    def texts(self, link: MirroredIssue | None = None) -> dict[str, str | None]:
        """The subject and description Specivo keeps of the event (:mod:`.text`); links by *link*'s address."""
        repo, number = self.integration.repo_full_name, self.event.number
        if link is not None:
            repo, number = link.repo_full_name, link.external_number
        url = mirror_text.issue_url(self.host, repo, number)
        provider = self.integration.provider
        return {
            mirror_applied.SUBJECT: mirror_text.subject(self.event, provider),
            mirror_applied.DESCRIPTION: mirror_text.description(self.event, url, provider),
        }

    def texts_before(self, link: MirroredIssue) -> dict[str, str | None]:
        """:meth:`texts` as they were before an edit, for the fields the edit changed."""
        event = self.event
        before = replace(event, title=event.title_from or "", body=event.body_from or "")
        texts = replace(self, event=before).texts(link)
        if event.title_from is None:
            del texts[mirror_applied.SUBJECT]
        if event.body_from is None:
            del texts[mirror_applied.DESCRIPTION]
        return texts


@dataclass(frozen=True, slots=True)
class FoundLink:
    """A locked link row.

    *direct* is False when the event named the forge id the issue had before a
    transfer. *foreign* is True when the row of the named id is not known to
    belong to the repository the event speaks for.
    """

    link: MirroredIssue
    direct: bool
    foreign: bool = False


def busy(message: str) -> AppError:
    """A temporary error: another delivery is changing the same link, so this one is tried again."""
    return AppError(code="mirror_link_busy", message=message, status_code=503)


def _is_foreign(work: MirrorWork, row: MirroredIssue) -> bool:
    if work.repo_id is not None and row.external_repo_id is not None:
        return work.repo_id != row.external_repo_id
    # An id is missing: only the integration that follows the row, or a row nobody follows.
    return row.integration_id not in (None, work.integration.id)


async def find_link(work: MirrorWork, external_id: str) -> FoundLink | None:
    """The locked link of the forge issue *external_id* in the integration's project, or None.

    Asked twice before it says None: a transfer that commits while this waits
    for the lock gives the row another id, and only a new statement sees the
    row it left behind.
    """
    row = await _lock_row(work, external_id) or await _lock_row(work, external_id)
    if row is None:
        return None
    foreign = _is_foreign(work, row)
    moved_to = (row.applied or {}).get(mirror_applied.MOVED_TO)
    if moved_to is None:
        return FoundLink(row, direct=True, foreign=foreign)
    moved = await work.session.get(MirroredIssue, int(moved_to), with_for_update=True, populate_existing=True)
    # The row that moved on only goes with the project, and then this one goes too.
    return FoundLink(moved if moved is not None else row, direct=False, foreign=foreign)


async def _lock_row(work: MirrorWork, external_id: str) -> MirroredIssue | None:
    row: MirroredIssue | None = await work.session.scalar(
        select(MirroredIssue)
        .where(
            MirroredIssue.project_id == work.integration.project_id,
            MirroredIssue.provider == work.integration.provider,
            MirroredIssue.host == work.host,
            MirroredIssue.external_id == external_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return row


async def leave_behind(work: MirrorWork, *, moved_to: int | None) -> None:
    """After the ``transferred`` event at hand: a row without an issue keeps the old forge id.

    *moved_to* is the row that moved on. None when the new issue has a link
    that was not this one's: then the old id only says that its issue is gone.
    """
    stmt = pg_insert(MirroredIssue).values(
        project_id=work.integration.project_id,
        integration_id=work.integration.id,
        provider=work.integration.provider,
        host=work.host,
        external_repo_id=work.repo_id,
        external_id=work.event.external_id,
        external_number=work.event.number,
        repo_full_name=work.integration.repo_full_name,
        link_state=LINK_TRANSFERRED,
        applied={mirror_applied.GONE: True} if moved_to is None else {mirror_applied.MOVED_TO: moved_to},
    )
    await work.session.execute(
        stmt.on_conflict_do_nothing(index_elements=["project_id", "provider", "host", "external_id"])
    )


async def waiting_delivery(
    session: AsyncSession, integration_id: int, action: str, external_id: str
) -> datetime | None:
    """When the accepted *action* delivery about the forge issue *external_id* is tried next; None without one."""
    due: datetime | None = await session.scalar(
        select(func.coalesce(RepositoryDelivery.next_attempt_at, func.now()))
        .where(
            RepositoryDelivery.integration_id == integration_id,
            RepositoryDelivery.status == DELIVERY_ACCEPTED,
            RepositoryDelivery.event == ISSUES_EVENT,
            RepositoryDelivery.payload["action"].astext == action,
            RepositoryDelivery.payload["issue"]["id"].astext == external_id,
        )
        .limit(1)
    )
    return due


def open_to_everybody(issue_id: Any) -> Exists:
    """SQL: the issue *issue_id* (a column or an id) is not private and its project is public."""
    return exists().where(
        Issue.id == issue_id,
        Issue.is_private.is_(False),
        Project.id == Issue.project_id,
        Project.is_public.is_(True),
    )


def in_project(issue_id: Any, project_id: int) -> Exists:
    """SQL: the issue *issue_id* (a column) is in the project."""
    return exists().where(Issue.id == issue_id, Issue.project_id == project_id)


async def lock_issue(session: AsyncSession, link: MirroredIssue) -> Issue | None:
    """The linked issue, locked after its link row; None when it was deleted in Specivo."""
    if link.issue_id is None:
        return None
    issue: Issue | None = await session.get(Issue, link.issue_id, with_for_update=True, populate_existing=True)
    return issue


async def git_and_project(session: AsyncSession, integration: RepositoryIntegration) -> tuple[User, Project]:
    """``$git`` and the project; a permanent error when ``$git`` may not add issues there."""
    from specivo.services.permission_service import Permission, check_permission
    from specivo.services.repository_hooks import get_git_user

    git = await get_git_user(session)
    project = await session.get(Project, integration.project_id)
    if project is None:  # pragma: no cover - the integration is deleted with its project
        raise ValueError("The project of the integration is gone")
    if not await check_permission(git, project.id, Permission.ADD_ISSUES, session):
        raise PermissionDeniedError("$git may not add issues in this project; save the mirror settings again")
    return git, project


async def set_source_ref(session: AsyncSession, issue_id: int, provider: str, ref: str) -> None:
    """Make *ref* the issue's primary number on *provider*; one it had there before stays as an alias."""
    await session.execute(
        update(IssueSourceRef)
        .where(
            IssueSourceRef.issue_id == issue_id,
            IssueSourceRef.source_system == provider,
            IssueSourceRef.is_primary.is_(True),
            IssueSourceRef.ref != ref[:255],
        )
        .values(is_primary=False)
        .execution_options(synchronize_session=False)
    )
    await add_source_ref(session, issue_id, provider, ref)


async def add_source_ref(session: AsyncSession, issue_id: int, provider: str, ref: str) -> None:
    """Record *ref* as the issue's primary number on *provider*; for an issue that has no other there."""
    stmt = pg_insert(IssueSourceRef).values(
        issue_id=issue_id,
        source_system=provider,
        ref=ref[:255],
        label=f"{provider_label(provider)} {ref}"[:300],
        is_primary=True,
    )
    await session.execute(
        stmt.on_conflict_do_update(constraint="uq_issue_source_refs_issue_system_ref", set_={"is_primary": True})
    )
