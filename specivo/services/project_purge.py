"""Hide projects at request time and permanently purge them in transactions of bounded size."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, cast

from sqlalchemy import delete, exists, select
from sqlalchemy.engine import CursorResult

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.background_hand_off import BackgroundHandOff
from specivo.core.database import get_engine, get_session_factory
from specivo.core.delete_batches import Batch, Cascade
from specivo.core.exceptions import ConflictError, NotFoundError
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.locks import try_advisory_lock
from specivo.core.task_limits import soft_limit_reached
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.passage_quote_copy import PassageQuoteCopy
from specivo.models.project import EnabledModule, Project
from specivo.realtime.control import access_changed
from specivo.services import acting_principal
from specivo.services.attachment_cleanup import remove_project_attachment_batch
from specivo.services.entity_link_key_refresh import request_key_refresh
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from typing import Any

    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

BATCH_SIZE = 2000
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
    locked.deleting_at = utcnow()
    modules = await session.execute(delete(EnabledModule).where(EnabledModule.project_id == locked.id))
    removed_modules = cast(CursorResult, modules).rowcount
    locked.purge_progress = {"public.enabled_modules": removed_modules}
    access_changed(session, project_id=locked.id)
    clear_role_cache(session)
    await request_key_refresh(session, locked.id, locked.key, deleted=True)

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


async def pending_project_ids() -> list[int]:
    async with get_session_factory()() as session:
        return list(
            await session.scalars(
                select(Project.id)
                .where(Project.deleting_at.is_not(None))
                .order_by(Project.deleting_at, Project.id)
                .limit(_DISPATCH_LIMIT)
            )
        )


async def list_progress(session: AsyncSession) -> list[tuple[str, int]]:
    rows = (
        await session.execute(
            select(Project.key, Project.purge_progress)
            .where(Project.deleting_at.is_not(None))
            .order_by(Project.deleting_at, Project.id)
            .limit(_DISPATCH_LIMIT)
        )
    ).all()
    return [
        (key, sum(count for name, count in (progress or {}).items() if name != "references_cleared"))
        for key, progress in rows
    ]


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
    def __init__(self, project_id: int, batch_size: int) -> None:
        if not 1 <= batch_size <= BATCH_SIZE:
            raise ValueError(f"Batch size must be between 1 and {BATCH_SIZE}")
        self.project_id = project_id
        self.batch_size = batch_size

    async def run(self) -> None:
        async with get_session_factory()() as session:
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
        await self._remove_conversation_references()
        for table in core.order:
            for batch in core.cleanup(table):
                await self._run_batch(batch)
            if table == "issues":
                await self._clear_issue_roots(core)
            if table != core.root and table not in search:
                await self._run_batch(core.delete(table))
        for batch in conversation_batches:
            await self._run_batch(batch)
        await self._finish(core)

    async def _clear_issue_roots(self, plan: Cascade) -> None:
        for fk in plan.self_cascades():
            if (fk.child, fk.columns) != ("issues", ("root_id",)):
                raise ValueError(f"Project purge has no rule for {fk.child} cascading to itself")
        async with get_session_factory()() as session:
            await _refuse_cross_project_roots(session, self.project_id)
        await self._run_batch(
            Batch("public", "issues", "r.project_id = :project_id AND r.root_id IS NOT NULL", ("root_id",))
        )

    async def _remove_conversation_references(self) -> None:
        after = 0
        while not soft_limit_reached():
            async with get_session_factory()() as session:
                ids = await conversations.project_conversation_ids(
                    session, self.project_id, after=after, limit=self.batch_size
                )
            if not ids:
                return
            for model in (PassageQuoteCopy, PassageLink):
                await self._batches(model.__tablename__, _delete_conversation_refs(model, ids))
            after = ids[-1]

    async def _run_batch(self, batch: Batch) -> None:
        name = f"{batch.schema}.{batch.table}" if not batch.clear else "references_cleared"
        await self._batches(name, batch.execute)

    async def _batches(self, name: str, execute: Callable[[AsyncSession, int, int], Awaitable[int]]) -> None:
        while not soft_limit_reached():
            async with get_session_factory()() as session, session.begin():
                project = await session.get(Project, self.project_id, with_for_update=True)
                if project is None or project.deleting_at is None:
                    return
                removed = await execute(session, self.project_id, self.batch_size)
                if not removed:
                    return
                previous = project.purge_progress or {}
                project.purge_progress = previous | {name: previous.get(name, 0) + removed}

    async def _finish(self, plan: Cascade) -> None:
        if soft_limit_reached():
            return
        async with get_session_factory()() as session, session.begin():
            project = await session.get(Project, self.project_id, with_for_update=True)
            if project is None or project.deleting_at is None:
                return
            if await plan.has_direct_dependents(session, self.project_id) or await conversations.project_has_purge_data(
                session, self.project_id
            ):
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


def _delete_conversation_refs(
    model: type[PassageLink] | type[PassageQuoteCopy], ids: list[int]
) -> Callable[[AsyncSession, int, int], Awaitable[int]]:
    async def execute(session: AsyncSession, _project_id: int, size: int) -> int:
        picked = select(model.id).where(model.conversation_id.in_(ids)).limit(size)
        result = await session.execute(delete(model).where(model.id.in_(picked)))
        return cast(CursorResult, result).rowcount

    return execute


async def purge(project_id: int, batch_size: int = BATCH_SIZE) -> None:
    """One worker per project. Progress survives delivery retries and process loss."""
    async with try_advisory_lock(get_engine(), int(LockNamespace.PROJECT_PURGE), project_id) as acquired:
        if acquired:
            await ProjectPurger(project_id, batch_size).run()
