"""Hide projects at request time and permanently purge them in transactions of bounded size."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from sqlalchemy import delete, exists, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import async_sessionmaker

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.background_hand_off import BackgroundHandOff
from specivo.core.delete_batches import Batch, Cascade
from specivo.core.error_text import describe_error
from specivo.core.exceptions import ConflictError, NotFoundError
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.locks import try_advisory_lock
from specivo.core.task_limits import soft_limit_reached
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.passage_quote_copy import PassageQuoteCopy
from specivo.models.project import EnabledModule, Project
from specivo.models.repository import RepositoryIntegration
from specivo.models.webhook import Webhook
from specivo.realtime.control import access_changed
from specivo.services import acting_principal, chat_links
from specivo.services.attachment_cleanup import remove_project_attachment_batch
from specivo.services.calendar_feed_service import invalidate_on_project_purge
from specivo.services.entity_link_key_refresh import request_key_refresh
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from datetime import datetime
    from typing import Any

    from fastapi import Request
    from sqlalchemy import Table
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from specivo.models.user import User

BATCH_SIZE = 2000
_ISSUE_LINK_CONVERSATIONS_PER_BATCH = 50
_ISSUE_PASSAGE_LINK = ("passage_links", ("target_issue_id",))
type BatchCount = int | dict[str, int]
type BatchWork = Callable[[AsyncSession, int, int], Awaitable[BatchCount]]
_DISPATCH_LIMIT = 25
logger = logging.getLogger(__name__)
_hand_off = BackgroundHandOff("project-purge")
_audit = SecurityAuditService()


def publish(project_id: int) -> None:
    from specivo.tasks.project_purge import purge_project

    try:
        purge_project.delay(project_id)
    except Exception:
        logger.warning("Purge queue unavailable for project %d", project_id, exc_info=True)


def _dispatch(ids: list[int]) -> None:
    for project_id in ids:
        _hand_off.submit(publish, project_id)


_queue = AfterCommitQueue[int]("specivo.project_purge", _dispatch)


def _audit_details(project: Project) -> dict[str, Any]:
    return {"project_key": project.key, "name": project.name, "identifier": project.identifier}


async def request_purge(session: AsyncSession, project: Project, actor: User, request: Request | None) -> None:
    """Reserve the key and cut off access in the same commit that makes the work durable."""
    locked = await session.get(Project, project.id, with_for_update=True, populate_existing=True)
    if locked is None or locked.deleting_at is not None:
        raise NotFoundError(f"Project '{project.key}' not found")
    if await session.scalar(select(exists().where(Project.parent_id == locked.id))):
        raise ConflictError(f"Project '{locked.key}' has subprojects; delete or move them before deleting it")
    await _refuse_cross_project_roots(session, locked.id)
    await conversations.retention.refuse_held_project(session, locked.id)
    locked.deleting_at = utcnow()
    await _disable_deliveries(session, locked.id)
    modules = await session.execute(delete(EnabledModule).where(EnabledModule.project_id == locked.id))
    removed_modules = cast(CursorResult, modules).rowcount
    locked.purge_progress = {"public.enabled_modules": removed_modules}
    access_changed(session, project_id=locked.id)
    clear_role_cache(session)
    await request_key_refresh(session, locked.id, locked.key, deleted=True)
    await invalidate_on_project_purge(session)

    principal = acting_principal.principal_for(actor.id)
    details = _audit_details(locked) | {"rows_removed": removed_modules}
    if principal is not None:
        if principal.autonomous:
            details["autonomous"] = True
        else:
            details["on_behalf_of"] = principal.on_behalf_of_id
    origin = SecurityAuditService.request_info(request)
    await _audit.log_event(
        session,
        AuditEvent.PROJECT_DELETE_STARTED,
        user_id=actor.id,
        project_id=locked.id,
        resource_type="project",
        resource_id=locked.id,
        details=details,
        request_id=origin["request_id"],
        ip_address=origin["ip_address"],
        user_agent=origin["user_agent"],
    )
    _queue.append(session, locked.id)


async def _refuse_cross_project_roots(session: AsyncSession, project_id: int) -> None:
    doomed = select(Issue.id).where(Issue.project_id == project_id)
    cross_project = exists().where(Issue.project_id != project_id, Issue.root_id.in_(doomed))
    if await session.scalar(select(cross_project)):
        raise ConflictError("Repair the cross-project issue tree before deleting this project")


async def _disable_deliveries(session: AsyncSession, project_id: int) -> None:
    for model in (RepositoryIntegration, Webhook):
        await session.execute(
            update(model).where(model.project_id == project_id, model.is_active).values(is_active=False)
        )


async def pending_project_ids(session: AsyncSession) -> list[int]:
    return list(
        await session.scalars(
            select(Project.id)
            .where(Project.deleting_at.is_not(None))
            .order_by(Project.purge_attempted_at.asc().nulls_first(), Project.deleting_at, Project.id)
            .limit(_DISPATCH_LIMIT)
        )
    )


@dataclass(frozen=True)
class PurgeProgress:
    key: str
    deleting_at: datetime
    attempted_at: datetime | None
    attempts: int
    error: str | None
    removed: int


async def list_progress(session: AsyncSession) -> tuple[list[PurgeProgress], bool]:
    progress = list(
        await session.execute(
            select(
                Project.key,
                Project.deleting_at,
                Project.purge_attempted_at,
                Project.purge_attempts,
                Project.purge_last_error,
                Project.purge_progress,
            )
            .where(Project.deleting_at.is_not(None))
            .order_by(Project.deleting_at, Project.id)
            .limit(_DISPATCH_LIMIT + 1)
        )
    )
    return [
        PurgeProgress(
            key,
            cast("datetime", started),
            attempted,
            tries,
            error,
            sum(count for name, count in (counts or {}).items() if name != "references_cleared"),
        )
        for key, started, attempted, tries, error, counts in progress[:_DISPATCH_LIMIT]
    ], len(progress) > _DISPATCH_LIMIT


async def core_plan(session: AsyncSession) -> Cascade:
    return await Cascade.load(session, "public", "projects", "id")


def _search_descendants(plan: Cascade) -> set[str]:
    """Clear indexed copies before deleting their sources and containers."""
    found = {"search_sources"}
    for table in reversed(plan.order):
        if any(fk.parent in found for fk in plan.paths[table]):
            found.add(table)
    return found


class ProjectPurger:
    def __init__(self, factory: async_sessionmaker[AsyncSession], project_id: int, batch_size: int) -> None:
        if not 1 <= batch_size <= BATCH_SIZE:
            raise ValueError(f"Batch size must be between 1 and {BATCH_SIZE}")
        self.factory = factory
        self.project_id = project_id
        self.batch_size = batch_size

    async def run(self) -> None:
        async with self.factory() as session:
            project = await session.get(Project, self.project_id)
            if project is None or project.deleting_at is None:
                return
            core = await core_plan(session)
            conversation_batches = await conversations.project_purge_batches(session)

        search = _search_descendants(core)
        for table in core.order:
            if table in search:
                await self._run_batch(core.delete(table))
        await self._batches("attachments", remove_project_attachment_batch)
        for table in core.order:
            for batch in core.cleanup(table):
                await self._run_batch(batch)
            if table == "issues":
                await self._clear_issue_roots(core)
            if table != core.root and table not in search:
                await self._purge_core_table(core, table)
        await self._remove_conversation_references()
        for batch in conversation_batches:
            await self._run_batch(batch)
        await self._finish(core)

    async def _clear_issue_roots(self, plan: Cascade) -> None:
        for fk in plan.self_cascades():
            if (fk.child, fk.columns) != ("issues", ("root_id",)):
                raise ValueError(f"Project purge has no rule for {fk.child} cascading to itself")
        async with self.factory() as session:
            await _refuse_cross_project_roots(session, self.project_id)
        await self._run_batch(
            Batch("public", "issues", "r.project_id = :project_id AND r.root_id IS NOT NULL", ("root_id",))
        )

    async def _remove_conversation_references(self) -> None:
        after = 0
        while not soft_limit_reached():
            async with self.factory() as session:
                ids = await conversations.project_conversation_ids(
                    session, self.project_id, after=after, limit=self.batch_size
                )
            if not ids:
                return
            for model in (PassageQuoteCopy, PassageLink):
                await self._batches(model.__tablename__, _delete_conversation_refs(model, ids))
            after = ids[-1]

    async def _purge_core_table(self, plan: Cascade, table: str) -> None:
        if table == "issues":
            batch = plan.delete(table, handled_child=_ISSUE_PASSAGE_LINK)
            await self._batches("public.issues", _issue_batch(batch))
            return
        if table in {"journals", "journal_details"}:
            for batch in plan.deletes(table):
                await self._run_batch(batch)
            return
        batch = plan.delete(table)
        if table == "passage_links":
            # Issue links are settled by the issue batch, in the same transaction.
            batch = Batch(batch.schema, batch.table, batch.predicate + " AND r.target_issue_id IS NULL")
        await self._run_batch(batch)

    async def _run_batch(self, batch: Batch) -> None:
        name = f"{batch.schema}.{batch.table}" if not batch.clear else "references_cleared"
        await self._batches(name, batch.execute)

    async def _batches(self, name: str, execute: BatchWork) -> None:
        while not soft_limit_reached():
            async with self.factory() as session, session.begin():
                project = await session.get(Project, self.project_id, with_for_update=True)
                if project is None or project.deleting_at is None:
                    return
                removed = await execute(session, self.project_id, self.batch_size)
                if not removed:
                    return
                counts = {name: removed} if isinstance(removed, int) else removed
                previous = project.purge_progress or {}
                project.purge_progress = previous | {key: previous.get(key, 0) + count for key, count in counts.items()}

    async def _finish(self, plan: Cascade) -> None:
        if soft_limit_reached():
            return
        async with self.factory() as session, session.begin():
            project = await session.get(Project, self.project_id, with_for_update=True)
            if project is None or project.deleting_at is None:
                return
            blocker = await plan.direct_dependent(session, self.project_id)
            if blocker is None:
                blocker = await conversations.project_purge_blocker(session, self.project_id)
            if blocker is not None:
                project.purge_last_error = f"Rows remain in {blocker}"
                logger.warning("Project %d purge is waiting for rows in %s", self.project_id, blocker)
                return
            progress = project.purge_progress or {}
            await session.execute(delete(Project).where(Project.id == project.id))
            await _audit.log_event(
                session,
                AuditEvent.PROJECT_DELETED,
                project_id=project.id,
                resource_id=project.id,
                resource_type="project",
                details=_audit_details(project) | {"counts": progress},
            )


def _issue_batch(batch: Batch) -> BatchWork:
    async def execute(session: AsyncSession, project_id: int, size: int) -> dict[str, int]:
        ids = await batch.locked_ids(session, project_id, size)
        if not ids:
            return {}
        link_ids = await _issue_link_ids(session, ids, size)
        removed = await chat_links.forget_purged_links(session, link_ids) if link_ids else 0
        # A link-heavy issue can take more than one batch. Never let a cascade
        # take its remaining links, or let links plus issues exceed this batch.
        blocked = (
            set(
                await session.scalars(
                    select(PassageLink.target_issue_id).where(PassageLink.target_issue_id.in_(ids)).distinct()
                )
            )
            if link_ids
            else set()
        )
        doomed = [issue_id for issue_id in ids if issue_id not in blocked][: size - removed]
        await _delete_issues(session, doomed)
        return {
            key: count for key, count in (("public.issues", len(doomed)), ("public.passage_links", removed)) if count
        }

    return execute


async def _issue_link_ids(session: AsyncSession, issue_ids: list[int], size: int) -> list[int]:
    """Bound the links and the conversation locks their removal can take."""
    rows = await session.execute(
        select(PassageLink.id, PassageLink.conversation_id)
        .where(PassageLink.target_issue_id.in_(issue_ids))
        .order_by(PassageLink.id)
        .limit(size)
    )
    link_ids: list[int] = []
    conversations_seen: set[int] = set()
    for link_id, conversation_id in rows:
        conversations_seen.add(conversation_id)
        if len(conversations_seen) > _ISSUE_LINK_CONVERSATIONS_PER_BATCH:
            break
        link_ids.append(link_id)
    return link_ids


async def _delete_issues(session: AsyncSession, ids: list[int]) -> None:
    if ids:
        await session.execute(delete(cast("Table", Issue.__table__)).where(Issue.id.in_(ids)))
        for statement in conversations.forget_statements(conversations.REF_ISSUE, ids):
            await session.execute(statement)


def _delete_conversation_refs(
    model: type[PassageLink] | type[PassageQuoteCopy], ids: list[int]
) -> Callable[[AsyncSession, int, int], Awaitable[int]]:
    async def execute(session: AsyncSession, _project_id: int, size: int) -> int:
        picked = select(model.id).where(model.conversation_id.in_(ids)).limit(size)
        result = await session.execute(delete(model).where(model.id.in_(picked)))
        return cast(CursorResult, result).rowcount

    return execute


async def purge(engine: AsyncEngine, project_id: int, batch_size: int = BATCH_SIZE) -> None:
    """One worker per project. Progress survives delivery retries and process loss."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with try_advisory_lock(engine, int(LockNamespace.PROJECT_PURGE), project_id) as acquired:
        if not acquired:
            return
        async with factory.begin() as session:
            attempt = await session.execute(
                update(Project)
                .where(Project.id == project_id, Project.deleting_at.is_not(None))
                .values(purge_attempted_at=utcnow(), purge_attempts=Project.purge_attempts + 1, purge_last_error=None)
                .returning(Project.id)
            )
            if attempt.scalar_one_or_none() is None:
                return
        try:
            await ProjectPurger(factory, project_id, batch_size).run()
        except (Exception, asyncio.CancelledError) as exc:
            error = describe_error(exc)
            try:
                await _record_error(factory, project_id, error)
            except Exception as record_error:  # noqa: BLE001 - the purge error is what counts; this one is logged
                logger.warning(
                    "Project %d purge failed with %s; recording it failed with %s",
                    project_id,
                    error,
                    describe_error(record_error),
                )
            raise
        if soft_limit_reached():
            await _record_error(factory, project_id, "Soft time limit reached")


async def _record_error(factory: async_sessionmaker[AsyncSession], project_id: int, error: str) -> None:
    async with factory.begin() as session:
        await session.execute(update(Project).where(Project.id == project_id).values(purge_last_error=error))
