"""One ``issues`` delivery being mirrored, and the link rows it works on.

:func:`find_link` locks the link row of a forge issue. A transfer leaves a
row without an issue under the old forge id (``applied.moved_to``), so an
event of the old repository finds the row that moved on.

**Whose word counts.** A signature proves which integration a delivery came
through, and nothing else. Every field of the payload (the repository's id and
name, the issue's id, where it was transferred from or to) is a claim by
whoever holds that integration's webhook secret, and a project can have
several repositories with different people behind them. Trusted is what a
project manager configured: the integration and its ``repo_full_name``, which no
delivery ever writes (a new name goes to ``reported_repo_name``). One rule
decides which link an integration may change, :func:`may_change`. A repository
id only narrows it (known on both sides and different: refused); equal ids
give no rights. An issue changes hands only when the integration that has it
says so (:mod:`.transfers`), and the integration only writes to issues of its
own project (:meth:`MirrorWork.owns`). An event about an issue without a link
may only leave a mark for its own integration (:func:`mark`).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Exists, and_, exists, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.hooks.providers import ForgeIssueEvent, provider_label
from specivo.models.issue import Issue
from specivo.models.issue_mirror import (
    LINK_DELETED_ON_FORGE,
    LINK_LINKED,
    LINK_TRANSFERRED,
    MirroredIssue,
)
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
from specivo.services.issue_mirror import budget, deletions
from specivo.services.issue_mirror import text as mirror_text

_LINK_KEY = ["project_id", "provider", "host", "external_id"]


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
        return f"{self.integration.current_repo_name}#{self.event.number}"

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
        repo, number = self.integration.current_repo_name, self.event.number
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
    transfer: the row is where it went, and the old repository has no more say
    in it. *foreign* is True when the integration may not change the row of the
    named id (:func:`may_change`).
    """

    link: MirroredIssue
    direct: bool
    foreign: bool = False


def busy(message: str) -> AppError:
    """A temporary error: another delivery is changing the same link, so this one is tried again."""
    return AppError(code="mirror_link_busy", message=message, status_code=503)


def may_change(integration: RepositoryIntegration, link: MirroredIssue) -> bool:
    """Whether deliveries of *integration* may change *link* (module docstring).

    - A marker (:func:`mark`) concerns the integrations that set it, and is no link.
    - Never, when both repository ids are known and differ.
    - The integration that follows the link may.
    - Another one may only take over a link that is free and is about the
      repository a manager connected, by its name. Free is a link nobody
      follows (its repository was disconnected), and one its integration gave
      away to a repository that was not connected then.
    """
    if is_marker(link):
        return mark_of(integration, link) is not None
    if None not in (integration.external_repo_id, link.external_repo_id) and (
        integration.external_repo_id != link.external_repo_id
    ):
        return False
    if link.integration_id == integration.id:
        return True
    given_away = link.link_state == LINK_TRANSFERRED and not (link.applied or {}).get(mirror_applied.GONE)
    free = link.integration_id is None or given_away
    return free and integration.repo_full_name.lower() == link.repo_full_name.lower()


async def find_link(work: MirrorWork, external_id: str) -> FoundLink | None:
    """The locked link of the forge issue *external_id* in the integration's project, or None.

    Asked twice before it says None: a transfer that commits while this waits
    for the lock gives the row another id, and only a new statement sees the
    row it left behind. A marker other integrations set is nothing to this one.
    """
    row = await _lock_row(work, external_id) or await _lock_row(work, external_id)
    if row is None or (is_marker(row) and mark_of(work.integration, row) is None):
        return None
    foreign = not may_change(work.integration, row)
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


def mark_of(integration: RepositoryIntegration, link: MirroredIssue) -> str | None:
    """How *integration* said the forge issue of the marker *link* ended (a link state); None when it said nothing."""
    marks = (link.applied or {}).get(mirror_applied.MARKS) or {}
    state: str | None = marks.get(str(integration.id))
    return state


async def find_mark(work: MirrorWork, integration: RepositoryIntegration, external_id: str) -> str | None:
    """:func:`mark_of` another *integration* of the project for the forge id, on the locked row.

    A deletion it told that is not done yet, or was given up, counts as its
    mark. That is asked first: a deletion turns from told into a mark in one
    commit, so the other order could see neither.
    """
    told = await work.session.scalar(select(deletions.is_told(integration.id, external_id)))
    row = await _lock_row(work, external_id)
    marked = None if row is None else mark_of(integration, row)
    return marked or (LINK_DELETED_ON_FORGE if told else None)


async def leave_behind(work: MirrorWork, *, moved_to: int) -> None:
    """Keep the forge id of a transferred issue, whose link was moved, pointing at the row *moved_to*."""
    await work.session.execute(
        _row_without_issue(work, LINK_TRANSFERRED, {mirror_applied.MOVED_TO: moved_to}).on_conflict_do_nothing(
            index_elements=_LINK_KEY
        )
    )


async def mark(work: MirrorWork, state: str) -> None:
    """Remember for the integration at hand that no issue is to be created for the forge id of its event.

    *state* says why. Nothing in the event proves that the id is about the
    integration's repository, so a mark speaks for that integration only: it
    joins the marks of others, and a :func:`claim` by another one replaces the row.
    A row that has or had an issue is left as it is. A new mark spends the
    hourly budget, else a made-up id costs its sender nothing.
    """
    marks = {str(work.integration.id): state}
    stmt = _row_without_issue(work, state, {mirror_applied.MARKS: marks}, integration_id=None)
    old = MirroredIssue.applied[mirror_applied.MARKS]
    made = await work.session.scalar(
        stmt.on_conflict_do_update(
            index_elements=_LINK_KEY,
            set_={
                "applied": func.jsonb_build_object(
                    mirror_applied.MARKS, old.op("||")(stmt.excluded.applied[mirror_applied.MARKS])
                )
            },
            where=and_(_is_marker(), old.op("?")(str(work.integration.id)).is_(False)),
        ).returning(MirroredIssue.id)
    )
    if made is not None:
        await budget.spend(budget.ISSUE_MARKS, work.integration.id)


async def claim(work: MirrorWork, values: dict[str, Any]) -> int | None:
    """Insert the link row of a new issue, or take over a marker the integration did not set; its id.

    None when the forge id has a row that counts for the integration, or the
    integration's deletion of it is told but not done (:mod:`.deletions`).
    Waits for a transaction that writes the same row.
    """
    columns = MirroredIssue.__table__.c
    told = deletions.is_told(work.integration.id, work.event.external_id)
    row = select(*(literal(value, columns[name].type).label(name) for name, value in values.items())).where(~told)
    stmt = pg_insert(MirroredIssue).from_select(list(values), row)
    kept = {column: stmt.excluded[column] for column in values}
    link_id: int | None = await work.session.scalar(
        stmt.on_conflict_do_update(
            index_elements=_LINK_KEY,
            set_={**kept, "link_state": LINK_LINKED, "created_at": func.now()},
            where=and_(
                _is_marker(),
                MirroredIssue.applied[mirror_applied.MARKS].op("?")(str(work.integration.id)).is_(False),
            ),
        ).returning(MirroredIssue.id)
    )
    return link_id


async def free_id(work: MirrorWork, external_id: str, integration: RepositoryIntegration | None) -> bool:
    """Whether a transferred link may take the forge id; a marker *integration* did not set makes way."""
    row = await _lock_row(work, external_id)
    if row is None:
        return True
    if not is_marker(row) or (integration is not None and mark_of(integration, row) is not None):
        return False
    await work.session.delete(row)
    await work.session.flush()
    return True


def is_marker(link: MirroredIssue) -> bool:
    """Whether *link* is not a link, only the marks of integrations (:func:`mark`)."""
    return mirror_applied.MARKS in (link.applied or {})


def _is_marker() -> ColumnElement[bool]:
    return MirroredIssue.issue_id.is_(None) & MirroredIssue.applied.op("?")(mirror_applied.MARKS)


def _row_without_issue(work: MirrorWork, link_state: str, applied: dict[str, Any], **values: Any) -> Any:
    return pg_insert(MirroredIssue).values(
        {
            "project_id": work.integration.project_id,
            "integration_id": work.integration.id,
            "provider": work.integration.provider,
            "host": work.host,
            "external_repo_id": work.integration.external_repo_id,
            "external_id": work.event.external_id,
            "external_number": work.event.number,
            "repo_full_name": work.integration.current_repo_name,
            "link_state": link_state,
            "applied": applied,
            **values,
        }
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
    """The linked issue, locked after its link row; None when it was deleted in Specivo.

    ``FOR NO KEY UPDATE``: a person's comment, which holds the lock of the
    issue's history and then checks its foreign key, is not blocked, so the
    two cannot wait for each other.
    """
    if link.issue_id is None:
        return None
    issue: Issue | None = await session.get(
        Issue, link.issue_id, with_for_update={"key_share": True}, populate_existing=True
    )
    return issue


async def lock_issue_and_ask(
    session: AsyncSession, link: MirroredIssue, question: ColumnElement[bool]
) -> tuple[Issue | None, bool]:
    """:func:`lock_issue`, and the answer to *question* from the same statement: asked with the link locked."""
    if link.issue_id is None:
        return None, False
    row = (
        await session.execute(
            select(Issue, question)
            .where(Issue.id == link.issue_id)
            .with_for_update(key_share=True, of=Issue)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    return (None, False) if row is None else (row[0], bool(row[1]))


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
