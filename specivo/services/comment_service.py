"""CommentService: issue comments that carry files.

A comment and the files sent with it are saved in one transaction: the
comment row, the attachment rows (``container_type="Journal"``) and their
history details. Files are written to disk as they are read; when anything
fails before the transaction commits, the files written so far are removed
again, so a failed submit leaves no file behind.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.core.constants import MAX_FILES_PER_COMMENT as MAX_FILES_PER_COMMENT
from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.attachment import Attachment
from specivo.models.journal import JOURNAL_SOURCE_WEB, Journal
from specivo.services import agent_write_guard, issue_ownership
from specivo.services.api_key_scope import acts_as_admin, admin_reaches
from specivo.services.attachment_rights import require_can_change
from specivo.services.attachment_service import AttachmentService
from specivo.services.journal_service import JournalService
from specivo.services.permission_service import Permission, check_permission

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from fastapi import Request, UploadFile
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.user import User

logger = logging.getLogger(__name__)


@dataclass
class CommentSave:
    """The comment a save wrote, and the files it added and removed."""

    journal: Journal
    added: list[Attachment] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


class CommentService:
    """Create and edit issue comments together with their files."""

    def __init__(self) -> None:
        self._attachments = AttachmentService()
        self._journals = JournalService()

    async def can_edit(self, session: AsyncSession, user: User, journal: Journal) -> bool:
        """Whether *user* may edit comment *journal*: its text and its files.

        ``edit_notes``, or ``edit_own_notes`` on their own comment, the rule
        that decides who may add files to it (admins pass).
        """
        if user.is_anonymous or journal.issue_id is None:
            return False
        return await self._attachments.can_attach_to_container(session, user, "Journal", journal.id)

    async def editable_ids(
        self, session: AsyncSession, user: User, project_id: int, journals: Sequence[Journal]
    ) -> set[int]:
        """The ids of the comments among *journals*, all of one issue in project *project_id*, that *user* may edit.

        The rule of :meth:`can_edit`, with the two permissions resolved once
        for the project rather than once per comment.
        """
        if user.is_anonymous:
            return set()
        comments = [j for j in journals if j.issue_id is not None]
        if not comments:
            return set()
        if await check_permission(user, project_id, Permission.EDIT_NOTES, session):
            return {j.id for j in comments}
        if await check_permission(user, project_id, Permission.EDIT_OWN_NOTES, session):
            return {j.id for j in comments if j.user_id == user.id}
        return set()

    @staticmethod
    async def can_resolve(
        session: AsyncSession, user: User, issue: Issue, *, assignee_ids: Collection[int] = ()
    ) -> bool:
        """Whether *user* may resolve or reopen a comment thread of *issue*.

        An administrator, a holder of ``edit_issues``, or a user whose own the
        issue is (``issue_ownership``: its assignee, the person an agent
        created it for, or its author, an agent's authorship only for the
        person it works for now). *assignee_ids* are more users whose
        assignment counts as *user*'s (an agent, for the person it works
        for); an agent's authorship counts for its person only through the
        person the issue records (``on_behalf_of_id``).
        """
        return (
            admin_reaches(user, issue.project_id)
            or issue_ownership.owns_issue(user, issue)
            or issue.assigned_to_id in assignee_ids
            or await check_permission(user, issue.project_id, Permission.EDIT_ISSUES, session)
        )

    async def resolve_thread(
        self, session: AsyncSession, issue: Issue, journal_id: int, user: User, summary: str
    ) -> Journal:
        """Resolve the thread of comment *journal_id* on *issue* as *user*, with *summary*.

        403 unless :meth:`can_resolve`; 404 for a comment *user* may not read
        (its notes are returned); an agent's person is held to the same rules.
        """
        await self._require_resolve(session, issue, journal_id, user)
        return await self._journals.resolve_thread(session, journal_id, issue.id, user, summary)

    async def unresolve_thread(self, session: AsyncSession, issue: Issue, journal_id: int, user: User) -> Journal:
        """Reopen the thread of comment *journal_id* on *issue*; the rules of :meth:`resolve_thread`."""
        await self._require_resolve(session, issue, journal_id, user)
        return await self._journals.unresolve_thread(session, journal_id, issue.id, user)

    async def _require_resolve(self, session: AsyncSession, issue: Issue, journal_id: int, user: User) -> None:
        if not await self.can_resolve(session, user, issue):
            raise PermissionDeniedError("Only the author, assignee, or a user with edit permission can resolve")
        journal = await self._journals.get_readable(session, journal_id, issue.id, user)
        await agent_write_guard.comment_resolve(session, user, issue, journal)

    @staticmethod
    def can_add_files(user: User, journal: Journal) -> bool:
        """Whether files may be added to *journal* by *user*, who may edit it.

        A private note's files are shown to admins only (``can_view_container``),
        so anyone else would add files they could not see afterwards.
        """
        return not journal.is_private or acts_as_admin(user)

    async def create(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        notes: str,
        files: Sequence[UploadFile],
        *,
        reply_to_id: int | None = None,
        api_key_id: int | None = None,
        request: Request | None = None,
        source: str = JOURNAL_SOURCE_WEB,
    ) -> CommentSave:
        """Add a comment with *files* to *issue*.

        The comment needs text or at least one file. Each file is recorded in
        the comment's own history entry. The caller checks the right to
        comment, and commits.

        Raises ``ValidationError`` for an empty comment, too many files, or a
        file refused by size or type (named in the message).
        """
        files = [f for f in files if f.filename]
        self._check_count(len(files))
        if not notes.strip() and not files:
            raise ValidationError(_("Write a comment or attach a file."), field="notes")

        journal = await self._journals.add_comment(
            session, issue, user, notes, api_key_id=api_key_id, reply_to_id=reply_to_id, source=source
        )
        save = CommentSave(journal=journal)
        await self._add_files(session, journal, user, files, save, history_id=journal.id, request=request)
        return save

    async def edit(
        self,
        session: AsyncSession,
        issue: Issue,
        journal: Journal,
        user: User,
        *,
        notes: str | None,
        files: Sequence[UploadFile] = (),
        remove_attachment_ids: Sequence[int] = (),
        request: Request | None = None,
    ) -> CommentSave:
        """Change comment *journal*: its text (when *notes* is not None), add *files*, remove files.

        The caller checks :meth:`can_edit`; an agent's person is checked here
        (``agent_write_guard.comment_edit``), under the journal lock and
        before anything is written.
        Removing a file someone else attached takes the right to change it
        (``attachment_rights.require_can_change``), ``PermissionDeniedError``
        otherwise; an id that is not a file of this comment is
        ``NotFoundError``. The file changes are recorded in the issue's
        history in one new entry. The comment must keep text or a file
        (``ValidationError``).
        """
        if journal.issue_id != issue.id:
            raise NotFoundError(f"Journal {journal.id} not found on this issue")
        files = [f for f in files if f.filename]
        if files and not self.can_add_files(user, journal):
            raise ValidationError(_("Files cannot be added to a private note."), field="files")

        # Two edits of one comment run one after the other: the per-issue
        # journal lock (held to the end of the transaction) is taken before the
        # comment and its files are read, so a file removed by the first edit
        # is gone when the second looks, and is not removed (and recorded) twice.
        await self._journals.lock_issue(session, issue.id)
        await session.refresh(journal)
        await agent_write_guard.comment_edit(session, user, issue, journal, adds_files=bool(files))
        current = await self._attachments.list_for_container(session, "Journal", journal.id)
        by_id = {a.id: a for a in current}
        to_remove: list[Attachment] = []
        for attachment_id in dict.fromkeys(remove_attachment_ids):
            attachment = by_id.get(attachment_id)
            if attachment is None:
                raise NotFoundError(f"Attachment {attachment_id} not found on this comment")
            # The person's right to read this comment was checked by comment_edit above.
            await require_can_change(session, user, attachment, container_seen=True)
            to_remove.append(attachment)

        self._check_count(len(current) - len(to_remove) + len(files))
        text = (journal.notes or "") if notes is None else notes
        if not text.strip() and len(current) == len(to_remove) and not files:
            raise ValidationError(_("Write a comment or attach a file."), field="notes")

        if notes is not None:
            await self._journals.edit_comment(session, journal, user, notes)

        # New files first: a file refused by size or type then fails the save
        # before any file has been removed (a removed file is gone from disk
        # at once, a rolled-back row would point at nothing).
        save = CommentSave(journal=journal)
        history = await self._add_files(session, journal, user, files, save, history_id=None, request=request)
        try:
            for attachment in to_remove:
                save.removed.append(attachment.filename)
                history = await self._attachments.delete(
                    session, attachment, user=user, request=request, history=history
                )
        except BaseException:
            # The save fails: the new files' rows go with the rollback, so
            # their files on disk go too.
            self.discard_files(save.added)
            raise
        return save

    async def _add_files(
        self,
        session: AsyncSession,
        journal: Journal,
        user: User,
        files: Sequence[UploadFile],
        save: CommentSave,
        *,
        history_id: int | None,
        request: Request | None,
    ) -> Journal | None:
        """Attach *files* to *journal*; on failure, remove the ones already written.

        *history_id* names the entry the first file's history detail joins
        (see ``JournalService.upload_journal``); the rest follow the first.
        Returns the history entry the files were recorded in, if any.
        """
        history: Journal | None = None
        try:
            for upload in files:
                try:
                    uploaded = await self._attachments.upload(
                        session,
                        "Journal",
                        journal.id,
                        upload,
                        user,
                        request=request,
                        journal_id=history_id,
                    )
                except ValueError as exc:
                    raise ValidationError(f"{upload.filename}: {exc}", field="files") from exc
                save.added.append(uploaded.attachment)
                if uploaded.journal is not None:
                    history = uploaded.journal
                    history_id = history.id
        except BaseException:
            self.discard_files(save.added)
            raise
        return history

    def discard_files(self, attachments: Sequence[Attachment]) -> None:
        """Remove the stored files of *attachments* whose rows will not be committed."""
        for attachment in attachments:
            path = self._attachments._file_path(attachment.disk_filename)
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove uncommitted attachment %d (%s)", attachment.id, type(exc).__name__)

    @staticmethod
    def _check_count(count: int) -> None:
        if count > MAX_FILES_PER_COMMENT:
            raise ValidationError(
                _("A comment can carry at most %(count)s files.") % {"count": MAX_FILES_PER_COMMENT},
                field="files",
            )

    async def get_comment(self, session: AsyncSession, issue: Issue, journal_id: int, user: User) -> Journal:
        """Comment *journal_id* of *issue* that *user* may read, else ``NotFoundError``."""
        journal = await self._journals.get_readable(session, journal_id, issue.id, user)
        has_files = await session.scalar(
            select(Attachment.id)
            .where(Attachment.container_type == "Journal", Attachment.container_id == journal.id)
            .limit(1)
        )
        if not (journal.notes or "").strip() and has_files is None:
            # An entry recording field changes only is not a comment.
            raise NotFoundError(f"Comment {journal_id} not found on this issue")
        return journal
