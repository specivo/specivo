"""Bulk operations service — update/delete multiple issues at once."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.schemas.bulk import BulkResult, BulkResultItem
from specivo.schemas.issue import IssueUpdate
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import check_permission

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _issue_savepoint(session: AsyncSession, issue: Issue) -> AsyncIterator[None]:
    """Write one issue of a batch in a savepoint; a concurrent edit or a broken constraint becomes a refusal.

    The savepoint undoes what the write flushed, and expiring the issue drops
    what it had not, so a refused issue keeps nothing and the next issue's
    flush cannot write it without a journal entry. A refusal is an
    :class:`AppError` the batch records; any other error propagates.
    """
    try:
        async with session.begin_nested():
            yield
    except StaleDataError:
        session.expire(issue)
        raise AppError(
            code="conflict_lock_version",
            message="The issue was changed meanwhile; reload it and try again.",
            status_code=409,
        ) from None
    except IntegrityError as exc:
        session.expire(issue)
        # The class and SQLSTATE only: the error's text quotes the row's values.
        raise AppError(
            code="integrity_error", message=f"The issue could not be saved ({describe_error(exc)}).", status_code=409
        ) from None
    except Exception:
        session.expire(issue)
        raise


# Fields from the updates dict that map directly to IssueUpdate fields.
_UPDATABLE_FIELDS = frozenset(
    {
        "tracker_id",
        "status_id",
        "priority_id",
        "subject",
        "description",
        "assigned_to_id",
        "category_id",
        "parent_id",
        "start_date",
        "due_date",
        "estimated_hours",
        "original_estimate",
        "remaining_estimate",
        "done_ratio",
        "is_private",
        "metadata",
        "fixed_version_id",
    }
)


class BulkService:
    """Service for bulk issue operations with per-issue error handling."""

    _issue_service = IssueService()

    async def _load_visible(self, session: AsyncSession, issue_id: int, user: User) -> Issue | None:
        """Return issue *issue_id* if *user* may see it, else None.

        An issue the caller cannot see (another project's private issue, or
        one outside the API key's project limit) is reported as not found,
        never by its key, so ids cannot be probed.
        """
        try:
            return await self._issue_service.get_by_id(session, issue_id, user=user)
        except NotFoundError:
            return None

    async def bulk_update(
        self,
        session: AsyncSession,
        issue_ids: list[int],
        updates: dict[str, Any],
        user: User,
    ) -> BulkResult:
        """Update multiple issues. Returns succeeded + failed lists.

        Per-issue: check permissions, workflow validation, create journals.
        Partial failure: some succeed, some fail with error details.
        """
        succeeded: list[BulkResultItem] = []
        failed: list[BulkResultItem] = []

        for issue_id in issue_ids:
            display_key = f"#{issue_id}"
            try:
                # Load issue
                issue = await self._load_visible(session, issue_id, user)
                if issue is None:
                    failed.append(
                        BulkResultItem(
                            id=issue_id,
                            key=f"#{issue_id}",
                            success=False,
                            error={"code": "not_found", "message": f"Issue {issue_id} not found"},
                        )
                    )
                    continue

                display_key = issue.display_key

                # Permission check
                if not await check_permission(user, issue.project_id, "edit_issues", session):
                    failed.append(
                        BulkResultItem(
                            id=issue_id,
                            key=display_key,
                            success=False,
                            error={"code": "permission_denied", "message": "No edit permission"},
                        )
                    )
                    continue

                # Build IssueUpdate with current lock_version (auto-handle)
                update_fields: dict[str, Any] = {"lock_version": issue.lock_version}
                for field in _UPDATABLE_FIELDS:
                    if field in updates:
                        update_fields[field] = updates[field]

                data = IssueUpdate(**update_fields)

                # Apply update via IssueService (handles workflow, journals, etc.).
                # It sets fields one by one and may refuse one late (a version
                # or category of another project): see _issue_savepoint.
                async with _issue_savepoint(session, issue):
                    issue = await self._issue_service.update(session, issue, data, user)

                succeeded.append(
                    BulkResultItem(
                        id=issue_id,
                        key=display_key,
                        success=True,
                    )
                )

            except (AppError, PydanticValidationError) as exc:
                # A refusal (workflow, validation, conflict) is recorded and the next issue goes on.
                # Anything else (the database, a bug) fails the whole request.
                code = getattr(exc, "code", "validation_error")
                message = str(exc)
                failed.append(
                    BulkResultItem(
                        id=issue_id,
                        key=display_key,
                        success=False,
                        error={"code": code, "message": message},
                    )
                )
                logger.debug("Bulk update failed for issue %d: %s", issue_id, message)

        return BulkResult(succeeded=succeeded, failed=failed)

    async def bulk_delete(
        self,
        session: AsyncSession,
        issue_ids: list[int],
        user: User,
    ) -> BulkResult:
        """Delete multiple issues. Permission check per issue."""
        succeeded: list[BulkResultItem] = []
        failed: list[BulkResultItem] = []

        # An issue with subtasks cannot be deleted, so delete deepest first: in
        # a nested set a subtask's lft is above its parent's, and a selection
        # holding a parent with all its subtasks is deleted whole, in any order.
        lft_by_id = dict((await session.execute(select(Issue.id, Issue.lft).where(id_in(Issue.id, issue_ids)))).all())
        ordered = sorted(issue_ids, key=lambda i: lft_by_id.get(i) or 0, reverse=True)

        for issue_id in ordered:
            display_key = f"#{issue_id}"
            try:
                issue = await self._load_visible(session, issue_id, user)
                if issue is None:
                    failed.append(
                        BulkResultItem(
                            id=issue_id,
                            key=f"#{issue_id}",
                            success=False,
                            error={"code": "not_found", "message": f"Issue {issue_id} not found"},
                        )
                    )
                    continue

                display_key = issue.display_key

                # Permission check
                if not await check_permission(user, issue.project_id, "delete_issues", session):
                    failed.append(
                        BulkResultItem(
                            id=issue_id,
                            key=display_key,
                            success=False,
                            error={"code": "permission_denied", "message": "No delete permission"},
                        )
                    )
                    continue

                async with _issue_savepoint(session, issue):
                    await self._issue_service.delete(session, issue, actor=user)

                succeeded.append(
                    BulkResultItem(
                        id=issue_id,
                        key=display_key,
                        success=True,
                    )
                )

            except AppError as exc:
                # A refusal is recorded and the next issue goes on; anything else fails the request.
                code = exc.code
                message = str(exc)
                failed.append(
                    BulkResultItem(
                        id=issue_id,
                        key=display_key,
                        success=False,
                        error={"code": code, "message": message},
                    )
                )
                logger.debug("Bulk delete failed for issue %d: %s", issue_id, message)

        # Report in the order the caller listed the issues.
        position = {issue_id: n for n, issue_id in enumerate(issue_ids)}
        succeeded.sort(key=lambda item: position[item.id])
        failed.sort(key=lambda item: position[item.id])
        return BulkResult(succeeded=succeeded, failed=failed)
