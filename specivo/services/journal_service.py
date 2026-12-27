"""JournalService — record issue field changes and comments."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload, selectinload
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import (
    ATTACHMENT_DETAIL,
    FIELD_DETAILS,
    JOURNAL_SOURCE_WEB,
    RECURRING_DETAIL,
    SPRINT_DETAIL,
    SPRINT_EVENTS,
    Journal,
    JournalDetail,
)
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.services import agent_write_guard, domain_events
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.markdown_budget import check_markdown_length
from specivo.services.permission_service import Permission, check_permission

logger = logging.getLogger(__name__)

# Fields on Issue that are journalized when changed.
# Each tuple is (issue_attribute_name, prop_key_in_journal_details).
_JOURNALIZED_ATTRS: list[tuple[str, str]] = [
    ("tracker_id", "tracker_id"),
    ("status_id", "status_id"),
    ("priority_id", "priority_id"),
    ("subject", "subject"),
    ("description", "description"),
    ("assigned_to_id", "assigned_to_id"),
    ("category_id", "category_id"),
    ("parent_id", "parent_id"),
    ("start_date", "start_date"),
    ("due_date", "due_date"),
    ("estimated_hours", "estimated_hours"),
    ("original_estimate", "original_estimate"),
    ("remaining_estimate", "remaining_estimate"),
    ("done_ratio", "done_ratio"),
    ("is_private", "is_private"),
    ("fixed_version_id", "fixed_version_id"),
    ("sprint_id", "sprint_id"),
    ("issue_metadata", "issue_metadata"),
]

# Cap on journal-detail values for structured (dict/list) fields.
# Prevents a single bulky metadata blob from bloating the history table
# or the UI diff view.
_STRUCTURED_VALUE_MAX_CHARS = 500


def _to_str(value: object) -> str | None:
    """Serialize a field value to its canonical string form.

    Used as the equality key when diffing old vs new attribute snapshots —
    so the result MUST NOT be lossily truncated, otherwise two distinct
    structured values that share a long prefix would falsely compare equal
    and silently skip the journal detail.  Storage truncation lives in
    ``_truncate_for_storage`` and is applied only when persisting the
    detail row.

    None is preserved as None (means "field was not set / cleared").
    Empty string remains empty string (different from None).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dict, list)):
        # Structured values (e.g. issue_metadata) serialize to a deterministic
        # compact JSON string.  Full length — caller decides whether to cap
        # before persisting.
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return str(value)


def _truncate_for_storage(value: str | None) -> str | None:
    """Cap a serialized value at ``_STRUCTURED_VALUE_MAX_CHARS`` for storage.

    Prevents a single bulky metadata blob from bloating the journal_details
    table or the UI diff view.  The full value lives on the issue row itself.
    """
    if value is None or len(value) <= _STRUCTURED_VALUE_MAX_CHARS:
        return value
    return value[: _STRUCTURED_VALUE_MAX_CHARS - 3] + "..."


def comment_clause() -> ColumnElement[bool]:
    """SQL condition on ``Journal`` for an entry that is a comment.

    A comment has a non-blank ``notes`` body, or files attached to it (a
    comment may consist of files alone). An entry recording only field
    changes is not one.
    """
    from specivo.models.attachment import Attachment

    has_files = (
        select(Attachment.id)
        .where(Attachment.container_type == "Journal", Attachment.container_id == Journal.id)
        .exists()
    )
    return or_(and_(Journal.notes.is_not(None), func.length(func.trim(Journal.notes)) > 0), has_files)


class JournalPage(NamedTuple):
    """One page of an issue's activity feed (see ``JournalService.page_for_issue``)."""

    journals: list[Journal]
    total: int
    page: int
    total_pages: int
    newest_at: datetime | None
    newest_id: int | None = None


class IssueLiveState(NamedTuple):
    """What changed on an issue since a reader's page was rendered (see ``JournalService.live_state``)."""

    lock_version: int
    newest_journal_id: int | None
    new_journal_ids: list[int]
    new_journals: int
    fields_changed: bool


# At most this many new journal ids in a live state; ``new_journals`` still counts them all.
LIVE_STATE_MAX_IDS = 100


def _pages(total: int, per_page: int) -> int:
    """How many pages of *per_page* a feed of *total* entries fills (at least one)."""
    return max(1, (total + per_page - 1) // per_page)


class JournalService:
    """Service layer for creating and listing journals."""

    async def _lock_issue(self, session: AsyncSession, issue_id: int) -> None:
        """Take the per-issue journal lock until the surrounding transaction ends.

        A PostgreSQL advisory lock keyed on ``issue_id``, in its own namespace
        (``LockNamespace.JOURNAL_ISSUE``) so it never waits on another
        feature's lock of the same number: whoever holds it is the only
        transaction adding journals to the issue, so reading the latest entry
        and writing the next one cannot interleave with another writer. It is
        reentrant within a transaction.
        """
        await session.execute(select(func.pg_advisory_xact_lock(int(LockNamespace.JOURNAL_ISSUE), issue_id)))

    async def lock_issue(self, session: AsyncSession, issue_id: int) -> None:
        """Take the per-issue journal lock (see :meth:`_lock_issue`) for a caller outside this service."""
        await self._lock_issue(session, issue_id)

    async def _next_sequence(self, session: AsyncSession, issue_id: int) -> int:
        """Return the next sequence number for this issue's journals.

        Takes the per-issue lock (``_lock_issue``) to prevent race conditions
        when multiple transactions create journals for the same issue
        concurrently. The lock is released automatically when the surrounding
        transaction commits or rolls back.
        """
        await self._lock_issue(session, issue_id)
        result = await session.execute(
            select(func.coalesce(func.max(Journal.sequence), 0)).where(Journal.issue_id == issue_id)
        )
        current_max = result.scalar_one()
        return current_max + 1

    async def record_change(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        old_attrs: dict,
        new_attrs: dict,
        notes: str | None = None,
        api_key_id: int | None = None,
        *,
        description_baseline: bool = False,
    ) -> Journal | None:
        """Diff old vs new issue attributes and create a journal entry; see :meth:`record_change_with_details`."""
        journal, _details = await self.record_change_with_details(
            session, issue, user, old_attrs, new_attrs, notes, api_key_id, description_baseline=description_baseline
        )
        return journal

    async def record_change_with_details(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        old_attrs: dict,
        new_attrs: dict,
        notes: str | None = None,
        api_key_id: int | None = None,
        *,
        description_baseline: bool = False,
    ) -> tuple[Journal | None, tuple[tuple[str, str, str | None, str | None], ...]]:
        """Diff old vs new issue attributes and create a journal entry.

        Also returns the details written, as ``(property, prop_key, old, new)``
        in the order they were added, so a caller (the domain events) need
        not read them back.

        Creates ``JournalDetail`` rows for each field that changed.
        For description changes, stores the FULL old and new text (not a diff).

        Returns the created ``Journal``, or ``None`` when there are no changes
        and no notes (pure no-op update — nothing to record).

        Parameters
        ----------
        old_attrs:
            Snapshot of journalized attribute values taken BEFORE the update
            was applied to the issue.  Keys are issue attribute names.
        new_attrs:
            Snapshot taken AFTER the update.  Keys match old_attrs.
        description_baseline:
            The entry only keeps a new issue's first description, so no activity list shows it.
        """
        details: list[tuple[str, str, str | None, str | None]] = []

        for attr, prop_key in _JOURNALIZED_ATTRS:
            old_raw = old_attrs.get(attr)
            new_raw = new_attrs.get(attr)

            old_str = _to_str(old_raw)
            new_str = _to_str(new_raw)

            if old_str != new_str:
                details.append(("attr", prop_key, _truncate_for_storage(old_str), _truncate_for_storage(new_str)))

        if not details and not notes:
            return None, ()

        sequence = await self._next_sequence(session, issue.id)

        journal = Journal(
            issue_id=issue.id,
            wiki_page_id=None,
            project_id=issue.project_id,
            user_id=user.id,
            notes=notes,
            is_private=False,
            sequence=sequence,
            api_key_id=api_key_id,
            is_description_baseline=description_baseline,
        )
        session.add(journal)
        await session.flush()  # obtain journal.id for JournalDetail FKs

        for prop_type, prop_key, old_val, new_val in details:
            detail = JournalDetail(
                journal_id=journal.id,
                property=prop_type,
                prop_key=prop_key,
                old_value=old_val,
                new_value=new_val,
            )
            session.add(detail)

        logger.debug(
            "Recorded journal %d (seq=%d) for issue %s: %d detail(s), notes=%r",
            journal.id,
            sequence,
            issue.display_key,
            len(details),
            notes,
        )
        return journal, tuple(details)

    async def record_relation_change(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        relation_type: str,
        other_issue_key: str,
        added: bool,
    ) -> Journal:
        """Record a relation add or remove in the issue journal.

        *relation_type* is the user-facing label (``blocks``, ``blocked``),
        *other_issue_key* the other issue's display key, *added* False for a removal.
        """
        old, new = (None, other_issue_key) if added else (other_issue_key, None)
        return await self.record_relation_detail(session, issue, user, ("relation", relation_type, old, new))

    async def record_relation_detail(
        self, session: AsyncSession, issue: Issue, user: User, detail: tuple[str, str, str | None, str | None]
    ) -> Journal:
        """A history entry of *issue* by *user* holding one relation *detail*: (property, prop_key, old, new).

        For a relation added or removed (``relation``) and a ``precedes``
        relation's delay changed (``relation_delay``).
        """
        sequence = await self._next_sequence(session, issue.id)
        journal = Journal(
            issue_id=issue.id,
            wiki_page_id=None,
            project_id=issue.project_id,
            user_id=user.id,
            notes=None,
            is_private=False,
            sequence=sequence,
        )
        session.add(journal)
        await session.flush()
        prop, prop_key, old_value, new_value = detail
        session.add(
            JournalDetail(
                journal_id=journal.id, property=prop, prop_key=prop_key, old_value=old_value, new_value=new_value
            )
        )
        logger.debug("Recorded %s journal %d (seq=%d) for issue %s", prop, journal.id, sequence, issue.display_key)
        await domain_events.issue_history_added(session, issue, journal, user, "relation")
        return journal

    async def record_attachment_added(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        attachment_id: int,
        filename: str,
        journal: Journal | None = None,
    ) -> Journal:
        """Record that a file was attached to *issue*, in *journal* or a new one.

        Pass *journal* to record the file with the edit or comment it came
        with, or with the earlier files of the same upload batch; see
        :meth:`upload_journal`. The detail keeps the id as ``prop_key`` and
        the file name as ``new_value``, like :meth:`record_attachment_removed`.
        """
        if journal is None:
            journal = Journal(
                issue_id=issue.id,
                wiki_page_id=None,
                project_id=issue.project_id,
                user_id=user.id,
                notes=None,
                is_private=False,
                sequence=await self._next_sequence(session, issue.id),
            )
            session.add(journal)
            await session.flush()

        session.add(
            JournalDetail(
                journal_id=journal.id,
                property=ATTACHMENT_DETAIL,
                prop_key=str(attachment_id),
                old_value=None,
                new_value=filename,
            )
        )
        await domain_events.issue_history_added(session, issue, journal, user, ATTACHMENT_DETAIL)
        return journal

    async def upload_journal(self, session: AsyncSession, issue: Issue, user: User, journal_id: int) -> Journal | None:
        """Return the journal of *issue* an upload by *user* may join, or None for a new one.

        *journal_id* names the entry the upload came with: the edit or comment
        it was sent with, or the journal the first file of the batch was
        recorded in. It must be *user*'s own entry on *issue*
        (``ValidationError`` otherwise, so history cannot be credited to
        somebody else or moved to another issue).

        The upload gets an entry of its own instead (None) when the named one
        is private, since the file is visible to every reader of the issue and
        its history entry must be too. This also applies to the description
        baseline and to entries followed by newer activity.

        The per-issue journal lock is taken first and held to the end of the
        transaction, so no other entry can be added between this check and
        the upload's detail being written.
        """
        await self._lock_issue(session, issue.id)
        journal = await session.get(Journal, journal_id, populate_existing=True)
        if journal is None or journal.issue_id != issue.id or journal.user_id != user.id:
            raise ValidationError(_("The history entry does not belong to this issue."), field="journal_id")
        if journal.is_private or journal.is_description_baseline:
            return None
        latest = await session.scalar(select(func.max(Journal.sequence)).where(Journal.issue_id == issue.id))
        return journal if journal.sequence == latest else None

    async def record_attachment_removed(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        attachment_id: int,
        filename: str,
        journal: Journal | None = None,
    ) -> Journal:
        """Record that a file was removed from *issue* (or one of its comments), in *journal* or a new one.

        The attachment row goes with the file, so the detail keeps the file
        name (``old_value``) for history to show; ``prop_key`` keeps the id.
        Pass *journal* to record several changes saved together in one entry.
        """
        if journal is None:
            journal = Journal(
                issue_id=issue.id,
                wiki_page_id=None,
                project_id=issue.project_id,
                user_id=user.id,
                notes=None,
                is_private=False,
                sequence=await self._next_sequence(session, issue.id),
            )
            session.add(journal)
            await session.flush()

        session.add(
            JournalDetail(
                journal_id=journal.id,
                property=ATTACHMENT_DETAIL,
                prop_key=str(attachment_id),
                old_value=filename,
                new_value=None,
            )
        )
        await domain_events.issue_history_added(session, issue, journal, user, ATTACHMENT_DETAIL)
        return journal

    async def record_recurring_source(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        pattern_id: int,
        pattern_name: str,
    ) -> Journal:
        """Record that *issue* was generated from a recurring pattern.

        Renders in the activity feed as a "Created from recurring pattern"
        system line. ``old_value`` is the pattern id, ``new_value`` its name
        then, never shown (``activity_lookups`` names the visible pattern).
        """
        sequence = await self._next_sequence(session, issue.id)
        journal = Journal(
            issue_id=issue.id,
            wiki_page_id=None,
            project_id=issue.project_id,
            user_id=user.id,
            notes=None,
            is_private=False,
            sequence=sequence,
        )
        session.add(journal)
        await session.flush()

        detail = JournalDetail(
            journal_id=journal.id,
            property=RECURRING_DETAIL,
            prop_key="pattern",
            old_value=str(pattern_id),
            new_value=pattern_name,
        )
        session.add(detail)
        return journal

    async def record_sprint_event(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        sprint: Sprint,
        event: str,
        api_key_id: int | None = None,
    ) -> Journal:
        """Record that the sprint *issue* is in was started or completed.

        *event* is ``"started"`` or ``"completed"`` and becomes the detail's
        ``prop_key``. Renders in the activity feed as a "Sprint «name» started"
        (or completed) line linking to the sprint. ``old_value`` carries the
        sprint id and ``new_value`` its name when the event happened; readers
        name the sprint from its id (``activity_lookups``), so the stored name
        is a record, not what is shown.
        """
        if event not in SPRINT_EVENTS:
            raise ValueError(f"Unknown sprint event: {event!r}")
        sequence = await self._next_sequence(session, issue.id)
        journal = Journal(
            issue_id=issue.id,
            wiki_page_id=None,
            project_id=issue.project_id,
            user_id=user.id,
            notes=None,
            is_private=False,
            sequence=sequence,
            api_key_id=api_key_id,
        )
        session.add(journal)
        await session.flush()

        session.add(
            JournalDetail(
                journal_id=journal.id,
                property=SPRINT_DETAIL,
                prop_key=event,
                old_value=str(sprint.id),
                new_value=sprint.name,
            )
        )
        return journal

    async def add_comment(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        notes: str,
        api_key_id: int | None = None,
        reply_to_id: int | None = None,
        *,
        source: str = JOURNAL_SOURCE_WEB,
    ) -> Journal:
        """Add a comment (notes-only journal, no field changes).

        Parameters
        ----------
        reply_to_id:
            Optional journal ID to reply to (1-level threading only).
            The referenced journal must exist, belong to the same issue,
            and itself not be a reply.
        Returns the created ``Journal``.
        """
        check_markdown_length(notes, "notes")
        await agent_write_guard.comment_add(session, user, issue)
        if reply_to_id is not None:
            result = await session.execute(select(Journal).where(Journal.id == reply_to_id))
            parent_journal = result.scalar_one_or_none()
            if parent_journal is None:
                raise NotFoundError(f"Journal {reply_to_id} not found")
            if parent_journal.issue_id != issue.id:
                raise ValidationError(_("Cannot reply to a journal on a different issue"))
            # Flatten reply-to-reply: redirect to the root parent (2-level max)
            if parent_journal.reply_to_id is not None:
                reply_to_id = parent_journal.reply_to_id
            if parent_journal.is_private and not acts_as_admin(user):
                raise ValidationError("Cannot reply to a private note")

        sequence = await self._next_sequence(session, issue.id)

        journal = Journal(
            issue_id=issue.id,
            wiki_page_id=None,
            project_id=issue.project_id,
            user_id=user.id,
            notes=notes,
            is_private=False,
            sequence=sequence,
            api_key_id=api_key_id,
            reply_to_id=reply_to_id,
            source=source,
        )
        session.add(journal)
        await session.flush()

        logger.debug(
            "Added comment journal %d (seq=%d) for issue %s",
            journal.id,
            sequence,
            issue.display_key,
        )
        from specivo.services.mention_service import MentionService  # it imports this module

        # Every caller records the @mentions; the notification writer notifies them.
        mentions = (
            []
            if domain_events.is_suppressed(session)
            else await MentionService().process_mentions(session, journal, notes, user)
        )
        await domain_events.issue_commented(session, issue, journal, user, [m.user_id for m in mentions])
        return journal

    async def edit_comment(self, session: AsyncSession, journal: Journal, user: User, notes: str) -> Journal:
        """Replace the text of comment *journal*, marking it edited by *user*.

        The caller checks the right to edit it. Unchanged text leaves the
        comment as it was, so saving only file changes does not mark the text
        edited.
        """
        check_markdown_length(notes, "notes")
        if (journal.notes or "") == notes:
            return journal
        journal.notes = notes
        journal.edited_at = utcnow()
        journal.edited_by_id = user.id
        await session.flush()
        return journal

    async def can_view_private_notes(self, session: AsyncSession, user: User, project_id: int) -> bool:
        """Whether *user* may read every private note of project *project_id*.

        The *View private notes* permission (admins hold every permission).
        Without it a user still reads the private notes they wrote themselves
        (``own_private_of`` / :meth:`readable_clause`).
        """
        return await check_permission(user, project_id, Permission.VIEW_PRIVATE_NOTES, session)

    async def readable_clause(self, session: AsyncSession, user: User, project_id: int) -> Any:
        """SQL condition on ``Journal`` for the entries *user* may read in project *project_id*."""
        if await self.can_view_private_notes(session, user, project_id):
            return Journal.id.is_not(None)
        return or_(Journal.is_private.is_(False), Journal.user_id == user.id)

    async def get_readable(self, session: AsyncSession, journal_id: int, issue_id: int, user: User) -> Journal:
        """Return journal *journal_id* of issue *issue_id* if *user* may read it.

        For routes that take a journal id next to an issue they already
        checked: the journal must belong to that issue, and a private journal
        needs *View private notes* or to be the user's own, as in the activity
        feed. Anything else is ``NotFoundError``, the same as an id that does
        not exist.
        """
        project_id = await session.scalar(select(Issue.project_id).where(Issue.id == issue_id))
        if project_id is None:
            raise NotFoundError(f"Journal {journal_id} not found on this issue")
        stmt = select(Journal).where(
            Journal.id == journal_id,
            Journal.issue_id == issue_id,
            await self.readable_clause(session, user, project_id),
        )
        journal = await session.scalar(stmt)
        if journal is None:
            raise NotFoundError(f"Journal {journal_id} not found on this issue")
        return journal

    async def resolve_thread(
        self,
        session: AsyncSession,
        journal_id: int,
        issue_id: int,
        user: User,
        summary: str,
    ) -> Journal:
        """Mark a journal thread as resolved.

        Raises ``NotFoundError`` if the journal does not exist or belongs
        to a different issue.
        """
        result = await session.execute(
            select(Journal)
            .where(Journal.id == journal_id, Journal.issue_id == issue_id)
            .options(selectinload(Journal.user))
        )
        journal = result.scalar_one_or_none()
        if journal is None:
            raise NotFoundError(f"Journal {journal_id} not found on this issue")

        journal.is_resolved = True
        journal.resolved_by_id = user.id
        journal.resolved_at = utcnow()
        journal.resolved_summary = summary
        await session.flush()
        return journal

    async def unresolve_thread(
        self,
        session: AsyncSession,
        journal_id: int,
        issue_id: int,
        user: User,  # noqa: ARG002
    ) -> Journal:
        """Clear resolution on a journal thread.

        Raises ``NotFoundError`` if the journal does not exist or belongs
        to a different issue.
        """
        result = await session.execute(
            select(Journal)
            .where(Journal.id == journal_id, Journal.issue_id == issue_id)
            .options(selectinload(Journal.user))
        )
        journal = result.scalar_one_or_none()
        if journal is None:
            raise NotFoundError(f"Journal {journal_id} not found on this issue")

        journal.is_resolved = False
        journal.resolved_by_id = None
        journal.resolved_at = None
        journal.resolved_summary = None
        await session.flush()
        return journal

    async def count_comments(self, session: AsyncSession, issue_id: int) -> int:
        """Count the comments of an issue (see :func:`comment_clause`).

        Pure field-change journals are excluded — only real user comments,
        with text or with files, are counted.
        """
        stmt = select(func.count(Journal.id)).where(
            Journal.issue_id == issue_id,
            comment_clause(),
            Journal.is_private.is_(False),
        )
        result = await session.execute(stmt)
        return int(result.scalar_one())

    async def list_comments(
        self,
        session: AsyncSession,
        issue_id: int,
        limit: int = 10,
        offset: int = 0,
        order: str = "desc",
        include_changes: bool = False,
    ) -> tuple[list[Journal], int]:
        """Return a page of comment journals for an issue plus total count.

        Filters to comments (:func:`comment_clause`), or with *include_changes* to public activity,
        including field changes. Eagerly loads authors and, with *include_changes*, field changes.

        ``order`` must be ``"asc"`` or ``"desc"`` (by ``created_at``).
        """
        if order not in ("asc", "desc"):
            raise ValidationError("order must be 'asc' or 'desc'")

        public = and_(Journal.issue_id == issue_id, ~Journal.is_private, ~Journal.is_description_baseline)
        base_where = public if include_changes else and_(public, comment_clause())

        total_stmt = select(func.count(Journal.id)).where(base_where)
        total = int((await session.execute(total_stmt)).scalar_one())

        order_col = Journal.created_at.asc() if order == "asc" else Journal.created_at.desc()
        stmt = (
            select(Journal)
            .where(base_where)
            .options(joinedload(Journal.user), *([selectinload(Journal.details)] if include_changes else []))
            .order_by(order_col, Journal.id.asc() if order == "asc" else Journal.id.desc())
            .offset(offset)
            .limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all()), total

    @staticmethod
    def _issue_journals_stmt(issue_id: int, include_private: bool, own_private_of: int | None) -> Select:
        """Journals of *issue_id* the reader may see, with their authors and details (see ``list_for_issue``)."""
        stmt = (
            select(Journal)
            .where(Journal.issue_id == issue_id, ~Journal.is_description_baseline)
            .options(
                joinedload(Journal.user),
                joinedload(Journal.resolved_by),
                selectinload(Journal.details),
            )
        )
        if not include_private:
            if own_private_of is not None:
                stmt = stmt.where(or_(Journal.is_private.is_(False), Journal.user_id == own_private_of))
            else:
                stmt = stmt.where(Journal.is_private.is_(False))
        return stmt

    async def page_for_issue(
        self,
        session: AsyncSession,
        issue_id: int,
        *,
        per_page: int,
        page: int | None = None,
        include_private: bool = False,
        own_private_of: int | None = None,
    ) -> JournalPage:
        """One page of the issue's activity feed (oldest first), with the total, in one query plus the details.

        The feed is paged from its start, ``per_page`` entries a page, the
        way ``list_for_issue`` sliced would. Without *page*, or past the
        end, the last page: read newest first, so the default view costs the
        same as any other page and never loads the whole history. The total
        and the newest entry's time come from window functions on the same
        rows.
        """
        base = self._issue_journals_stmt(issue_id, include_private, own_private_of).add_columns(
            func.count().over().label("total"),
            func.max(Journal.created_at).over().label("newest"),
            func.max(Journal.id).over().label("newest_id"),
        )
        if page is not None:
            rows = (
                await session.execute(
                    base.order_by(Journal.created_at.asc(), Journal.id.asc())
                    .offset((page - 1) * per_page)
                    .limit(per_page)
                )
            ).all()
            if rows:
                total = int(rows[0].total)
                return JournalPage(
                    [row[0] for row in rows], total, page, _pages(total, per_page), rows[0].newest, rows[0].newest_id
                )
        rows = (
            await session.execute(base.order_by(Journal.created_at.desc(), Journal.id.desc()).limit(per_page))
        ).all()
        total = int(rows[0].total) if rows else 0
        pages = _pages(total, per_page)
        on_last = total - (pages - 1) * per_page
        journals = [row[0] for row in rows[:on_last]]
        journals.reverse()
        return JournalPage(
            journals,
            total,
            pages,
            pages,
            rows[0].newest if rows else None,
            rows[0].newest_id if rows else None,
        )

    async def live_state(
        self,
        session: AsyncSession,
        issue: Issue,
        user: User,
        *,
        since: int,
        lock_version: int | None,
        fields_since: int | None = None,
    ) -> IssueLiveState:
        """What changed on *issue* for *user* since their page showed journal *since* and *lock_version*.

        *since* is the newest entry the activity shows (it moves on when the
        activity is reloaded); *fields_since* the newest entry when the page,
        with its fields, was rendered (*since* when not given). Field changes
        are judged from *fields_since*, since reloading the activity does not
        reload the fields.

        For the issue page's live indicator after a reconnect, when events may
        have been missed. It reports what those events would have reported,
        and nothing the page could not show the reader:

        - ``new_journal_ids`` / ``new_journals``: entries newer than *since*
          that *user* may read (private notes as on the page) and did not
          write themselves; the ids are capped at :data:`LIVE_STATE_MAX_IDS`.
        - ``fields_changed``: an entry newer than *fields_since* by someone
          else changed a field or the description (:data:`FIELD_DETAILS`;
          not files, relations or sprint events),
          as ``issue.updated`` reports it to every reader of the issue,
          private note or not; or the issue's ``lock_version`` is no longer
          *lock_version* and no field change at all (the reader's own
          included) is newer than *fields_since*: a change that left no history,
          such as a parent's dates following its sub-issues.
        - ``newest_journal_id``: the newest entry *user* may read.

        Only field changes, which every reader of the issue is told about,
        explain a new ``lock_version`` (comments, files and relations do not
        touch the issue row). So the answer reveals nothing about entries
        *user* may not read, whatever *since* and *lock_version* the caller
        makes up. The caller has checked that *user* may see the issue. Two
        queries (plus the private notes permission), whatever the history's
        length.
        """
        readable = and_(await self.readable_clause(session, user, issue.project_id), ~Journal.is_description_baseline)
        fields_from = since if fields_since is None else fields_since

        def field_changes(by_others: bool) -> Any:
            # Its own alias: a subquery on Journal itself would be correlated to the outer rows.
            entry = aliased(Journal)
            stmt = (
                select(JournalDetail.id)
                .join(entry, entry.id == JournalDetail.journal_id)
                .where(
                    entry.issue_id == issue.id,
                    entry.id > fields_from,
                    ~entry.is_description_baseline,
                    JournalDetail.property.in_(FIELD_DETAILS),
                )
            )
            if by_others:
                stmt = stmt.where(entry.user_id != user.id)
            return stmt.exists()

        summary = (
            await session.execute(
                select(
                    select(func.max(Journal.id)).where(Journal.issue_id == issue.id, readable).scalar_subquery(),
                    field_changes(by_others=True),
                    field_changes(by_others=False),
                )
            )
        ).one()
        newest_id, by_others, any_field_change = summary
        rows = (
            await session.execute(
                select(Journal.id, func.count().over().label("total"))
                .where(Journal.issue_id == issue.id, Journal.id > since, Journal.user_id != user.id, readable)
                .order_by(Journal.id.asc())
                .limit(LIVE_STATE_MAX_IDS)
            )
        ).all()
        unexplained = lock_version is not None and lock_version != issue.lock_version and not any_field_change
        return IssueLiveState(
            lock_version=issue.lock_version,
            newest_journal_id=newest_id,
            new_journal_ids=[row.id for row in rows],
            new_journals=int(rows[0].total) if rows else 0,
            fields_changed=bool(by_others) or unexplained,
        )

    async def list_for_issue(
        self,
        session: AsyncSession,
        issue_id: int,
        include_private: bool = False,
        own_private_of: int | None = None,
    ) -> list[Journal]:
        """List journals for an issue, ordered by created_at ascending.

        Private journals are left out unless *include_private* (the reader
        holds *View private notes*); those written by user *own_private_of*
        are kept either way.

        Ties on ``created_at`` (entries written in one transaction share the
        same server-side timestamp) are broken by id, so the order — and the
        activity pages sliced from it — is deterministic.

        Eagerly loads ``user`` and ``details`` relationships (authors joined
        into the main SELECT, details in one more query).
        """
        stmt = self._issue_journals_stmt(issue_id, include_private, own_private_of).order_by(
            Journal.created_at.asc(), Journal.id.asc()
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())
