"""Reviewing a transcript (today: a meeting's): edit a passage's text or speaker, split, merge, delete, verify.

The router checks the module, that the caller may open the meeting (404) and
holds ``manage_meetings`` (403). Every operation here then starts with the
policy's :meth:`~specivo.conversations.policy.ConversationPolicy.begin_write`:
for a meeting the "on behalf of" guard (``meeting_access.guard``: an agent's
person must hold ``manage_meetings`` too, 403 ``on_behalf_of_not_permitted``),
the meeting's row lock with the check again under it that the caller and the
agent's person may still open the meeting (``meeting_access.recheck_under_lock``),
and then the conversation's row lock. So all edits of one transcript, and its
imports, run one after the other: positions and numbers are changed by one
writer at a time.

Operations
----------
``edit`` (``PATCH``)
    New text and/or another speaker; ``lock_version`` is required and a stale
    one answers 409 ``conflict_lock_version``. A text change writes an
    ``edit_text`` row, a speaker change a ``change_speaker`` row. The
    passage's link spans follow the text or are dropped (``on_edit``).
``split``
    Cuts the text at code point ``at`` (moved off the inside of a Thai
    combining sequence or an emoji: :mod:`specivo.conversations.services.transcript_text`;
    422 ``bad_split_point`` when a part would be empty). The times meet at
    ``at_ms`` when given (it must lie within the passage's times), else in
    proportion to the text. The first part keeps the number; the second gets
    the next number of ``conversations.passage_sequence`` and the next position;
    every later passage moves one position down and keeps its number. Same
    speaker.
``merge``
    Joins the passage with the next one in reading order: texts with one
    space, the start of the first and the end of the second. The first keeps
    its number, the second is removed and the later positions close up.
    Passages of different speakers answer 422 ``different_speakers`` unless
    ``force``; the first one's speaker is kept. 422 ``no_next_passage`` for
    the last passage, 422 ``passage_too_long`` past the passage text limit.
``delete``
    Refused with 409 ``passage_has_links`` while the passage carries a link
    that blocks it (``passage_hooks.has_links`` decides); later positions close up.
``verify`` / ``unverify``
    Verified counts only as a person's act: through any API key, verify
    answers 403 ``api_key_not_allowed`` whoever the agent acts for. Verify
    records the verifier and the time; 422 ``no_transcript`` for a meeting
    without one. Unverify takes it back. Both are idempotent (a no-op writes
    nothing) and write the audit events ``meeting_transcript_verified`` /
    ``meeting_transcript_unverified``.
``redact``
    Hides a span of the passage's text, or all of it, and the text of its
    history, from everyone but administrators in a browser; a number that is no
    passage any more hides its history only. An act of a person in a browser
    session: any API key and a login token sent as ``Authorization: Bearer``
    get 403 ``api_key_not_allowed`` (verify, an act of attribution, accepts a
    login token). It does not unverify
    the transcript. The rules are in :mod:`specivo.conversations.services.transcript_redaction`.
``purge_redaction``
    Deletes what a redaction hid, for good, administrators included. Only a
    global or project administrator in a browser session (403
    ``api_key_not_allowed`` for any key and a login token, 403
    ``permission_denied`` for anyone else), with
    ``confirm`` (422 ``confirmation_required``). A second purge writes
    nothing. The rules are in :mod:`specivo.conversations.services.transcript_redaction`.
``undo_redaction``
    Shows what a redaction hid to every reader again. Only an instance
    administrator in a browser session (403 ``api_key_not_allowed`` for any
    key and a login token, 403 ``permission_denied`` for anyone else, a
    project administrator included), with ``confirm`` (422
    ``confirmation_required``); 409 ``redaction_purged`` after a purge, with
    nothing changed. The rules are in :mod:`specivo.conversations.services.redaction_undo`.

Split, merge and delete take an optional ``lock_version`` of the passage
(409 when stale), so two reviewers working on one passage cannot both win.

Any change to the text, speaker or passages of a **verified** transcript sets
it back to ``imported``: an ``unverify`` row (``reason`` ``edited``) and its
audit event follow the change's own row.

Numbering invariants, after any sequence of operations: numbers are unique
and never reused (a split takes a fresh one, a merge or delete retires one),
positions are ``1..n`` without gaps.

Every change writes its ``passage_revisions`` row with the acting principal
(:mod:`specivo.conversations.services.passage_revisions`), calls the passage
link hooks and the search re-index hook
(:mod:`specivo.conversations.services.passage_hooks`) and announces the change
to the owner's readers (a meeting: ``meeting.updated``; ids and field names
only). The second part of a split gets a new UUID v7 id from its own
``occurred_at``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from specivo.conversations import ports
from specivo.conversations.ids import timestamp_of, uuid7_at
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import REDACTED_PLACEHOLDER, Passage, Speaker, normalize_label
from specivo.conversations.policy import (
    EVENT_TRANSCRIPT_VERIFIED,
    ConversationPolicy,
    TranscriptOwner,
    not_reviewable,
    policy_for,
)
from specivo.conversations.schemas.people import TranscriptStatus
from specivo.conversations.schemas.transcript_review import (
    PassageEditIn,
    PassageMergeIn,
    PassageRedactIn,
    PassageRedactionOut,
    PassageRedactionPurgeIn,
    PassageRedactionUndoIn,
    PassageRedactionUndoOut,
    PassageSplitIn,
    TranscriptChangeOut,
    TranscriptVerificationOut,
)
from specivo.conversations.services import passage_hooks, passage_revisions, redaction_undo, transcript_redaction
from specivo.conversations.services.conversation_service import take_numbers
from specivo.conversations.services.transcript_service import PassageFilters, TranscriptService, too_long
from specivo.conversations.services.transcript_text import (
    BadSpanError,
    BadSplitPointError,
    join_texts,
    merged_times,
    point_in_range,
    redaction_span,
    safe_split_point,
    split_text,
    split_time,
    split_times,
)
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS
from specivo.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

CODE_BAD_SPLIT = "bad_split_point"
CODE_DIFFERENT_SPEAKERS = "different_speakers"
CODE_NO_NEXT = "no_next_passage"
CODE_HAS_LINKS = "passage_has_links"
CODE_TOO_LONG_PASSAGE = "passage_too_long"
CODE_NO_TRANSCRIPT = "no_transcript"
CODE_API_KEY_NOT_ALLOWED = "api_key_not_allowed"
CODE_BAD_SPAN = "bad_redaction_span"
CODE_PASSAGE_MERGED = "passage_merged"
CODE_CONFIRMATION_REQUIRED = "confirmation_required"
CODE_REDACTION_PURGED = "redaction_purged"

_transcripts = TranscriptService()


def _conflict() -> ConflictError:
    return ConflictError(_("The passage was changed by someone else; reload it and try again"))


def _passage_not_found(policy: ConversationPolicy) -> NotFoundError:
    if policy.reviewable:
        return NotFoundError(_("The meeting has no passage with this number"))
    return NotFoundError(_("The conversation has no message with this number"))


def _bad_split(field: str) -> AppError:
    return AppError(
        code=CODE_BAD_SPLIT,
        message=_("The passage cannot be split there: both parts need text, and the time must lie within it."),
        status_code=422,
        details={"field": field},
    )


def _api_key_not_allowed(message: str) -> AppError:
    return AppError(code=CODE_API_KEY_NOT_ALLOWED, message=message, status_code=403)


@dataclass(frozen=True, slots=True)
class _Write:
    """One review write: the conversation (row-locked), its policy and its owner (row-locked first)."""

    conversation: Conversation
    policy: ConversationPolicy
    owner: TranscriptOwner


@dataclass(frozen=True, slots=True)
class Hidden:
    """What a redaction did: its write, its id (None: nothing left to hide), whether the passage is still there."""

    write: _Write
    redaction_id: uuid.UUID | None
    in_passage: bool


class TranscriptReviewService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Shared steps
    # ------------------------------------------------------------------

    async def _begin(
        self, session: AsyncSession, conversation: Conversation, actor: User, *, review: bool = True
    ) -> _Write:
        """The policy's checks and row locks; 422 for a *review* step of a kind that has none (a chat)."""
        policy = policy_for(conversation.kind)
        if review and not policy.reviewable:
            raise not_reviewable()
        owner = await policy.begin_write(session, conversation, actor)
        return _Write(conversation, policy, owner)

    def _of(self, conversation: Conversation) -> tuple[Any, Any]:
        return Passage.kind == conversation.kind, Passage.conversation_id == conversation.id

    async def _passage(
        self, session: AsyncSession, conversation: Conversation, number: int, lock_version: int | None
    ) -> Passage:
        """Passage *number*, row-locked and freshly read; 404, or 409 for a stale *lock_version*."""
        passage = await session.scalar(
            select(Passage)
            .where(*self._of(conversation), Passage.number == number)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if passage is None:
            raise _passage_not_found(policy_for(conversation.kind))
        if lock_version is not None and lock_version != passage.lock_version:
            raise _conflict()
        return passage

    async def _flush(self, session: AsyncSession) -> None:
        try:
            await session.flush()
        except StaleDataError as exc:  # pragma: no cover - the row lock makes this unreachable
            raise _conflict() from exc

    async def _shift_positions(self, session: AsyncSession, conversation: Conversation, after: int, by: int) -> None:
        """Move every passage after position *after* by *by* positions (numbers stay)."""
        await session.execute(
            update(Passage)
            .where(*self._of(conversation), Passage.position > after)
            .values(position=Passage.position + by)
            .execution_options(synchronize_session=False)
        )

    async def _labels(
        self, session: AsyncSession, conversation: Conversation, *speaker_ids: int | None
    ) -> dict[int, str]:
        """The labels of the conversation's speakers among *speaker_ids* (another conversation's are never read)."""
        ids = {sid for sid in speaker_ids if sid is not None}
        if not ids:
            return {}
        rows = await session.execute(
            select(Speaker.id, Speaker.label).where(Speaker.conversation_id == conversation.id, Speaker.id.in_(ids))
        )
        return {sid: label for sid, label in rows.all()}

    async def _finish(
        self,
        session: AsyncSession,
        write: _Write,
        actor: User,
        action: str,
        changed: Sequence[uuid.UUID],
        removed: Sequence[uuid.UUID] = (),
        written: passage_hooks.Written = (),
    ) -> None:
        """After a change: unverify a verified transcript, re-index (*removed*: passage ids gone), announce.

        *written*: the texts *actor* wrote (a text edit), ``passage_hooks.Written``.
        """
        await passage_revisions.unverify_after_change(session, write.conversation, write.owner, actor, action)
        await self._flush(session)
        await passage_hooks.reindex(session, write.conversation.id, list(changed), list(removed), actor, written)
        await write.policy.announce(session, write.owner, actor, ["transcript"])

    async def _out(
        self,
        session: AsyncSession,
        write: _Write,
        actor: User,
        numbers: Sequence[int],
        removed: Sequence[int] = (),
    ) -> TranscriptChangeOut:
        passages, _total = await _transcripts.list_passages(
            session, write.conversation, actor, PassageFilters(numbers=tuple(numbers)), 0, max(len(numbers), 1)
        )
        return TranscriptChangeOut(
            passages=passages,
            removed_numbers=list(removed),
            transcript_status=cast("TranscriptStatus", write.owner.transcript_status),
            meeting_lock_version=write.owner.lock_version,
        )

    # ------------------------------------------------------------------
    # Edit
    # ------------------------------------------------------------------

    async def edit(
        self, session: AsyncSession, conversation: Conversation, number: int, data: PassageEditIn, actor: User
    ) -> TranscriptChangeOut:
        """Change the passage's text and/or speaker; see the module docstring."""
        write = await self._begin(session, conversation, actor)
        passage = await self._passage(session, conversation, number, data.lock_version)
        # Resolve the speaker first (it may query and flush), then change both fields in one versioned update.
        new_speaker = await self._speaker(session, conversation, data) if data.changes_speaker else passage.speaker_id
        actions: list[str] = []
        at = timestamp_of(passage.id)  # the passage's stored month, which a reschedule does not move
        if data.text is not None and data.text != passage.text:
            passage_revisions.record(
                session,
                conversation,
                actor,
                "edit_text",
                at=at,
                passage_number=number,
                old_text=passage.text,
                new_text=data.text,
            )
            actions.append("edit_text")
        if new_speaker != passage.speaker_id:
            labels = await self._labels(session, conversation, passage.speaker_id, new_speaker)
            passage_revisions.record(
                session,
                conversation,
                actor,
                "change_speaker",
                at=at,
                passage_number=number,
                old_speaker_id=passage.speaker_id,
                new_speaker_id=new_speaker,
                details={
                    "old_speaker": labels.get(passage.speaker_id) if passage.speaker_id else None,
                    "new_speaker": labels.get(new_speaker) if new_speaker else None,
                },
            )
            actions.append("change_speaker")
        old_text = passage.text
        if data.text is not None:
            passage.text = data.text
        passage.speaker_id = new_speaker
        if actions:
            await self._flush(session)
            written: list[tuple[uuid.UUID, str, str]] = []
            if "edit_text" in actions:
                await passage_hooks.on_edit(session, passage.id, old_text, passage.text)
                written.append((passage.id, old_text, passage.text))
            await self._finish(session, write, actor, actions[-1], [passage.id], written=written)
        return await self._out(session, write, actor, [number])

    async def _speaker(self, session: AsyncSession, conversation: Conversation, data: PassageEditIn) -> int | None:
        """The speaker id *data* names: one of the conversation's by id, by label (created unmapped if new), or none."""
        if data.speaker is not None:
            found = await session.scalar(
                select(Speaker.id).where(Speaker.conversation_id == conversation.id, Speaker.label == data.speaker)
            )
            if found is not None:
                return int(found)
            row = Speaker(
                conversation_id=conversation.id, label=data.speaker, label_normalized=normalize_label(data.speaker)
            )
            session.add(row)
            await session.flush()
            return row.id
        if data.speaker_id is None:
            return None
        found = await session.scalar(
            select(Speaker.id).where(Speaker.conversation_id == conversation.id, Speaker.id == data.speaker_id)
        )
        if found is None:
            raise ValidationError(_("The meeting has no speaker with this id"), field="speaker_id")
        return int(found)

    # ------------------------------------------------------------------
    # Split
    # ------------------------------------------------------------------

    async def split(
        self, session: AsyncSession, conversation: Conversation, number: int, data: PassageSplitIn, actor: User
    ) -> TranscriptChangeOut:
        """Split the passage at ``data.at``; see the module docstring."""
        write = await self._begin(session, conversation, actor)
        passage = await self._passage(session, conversation, number, data.lock_version)
        old_text, old_times = passage.text, (passage.start_ms, passage.end_ms)
        try:
            cut = safe_split_point(old_text, data.at)
            first, second = split_text(old_text, data.at)
        except BadSplitPointError as exc:
            raise _bad_split("at") from exc
        point = self._split_ms(passage, data, cut)
        cap = write.policy.passage_cap
        if cap is not None and await _transcripts.count(session, conversation) + 1 > cap:
            raise too_long(cap)
        first_times, second_times = split_times(passage.start_ms, passage.end_ms, point)
        new_number = await take_numbers(session, conversation, 1)
        await self._shift_positions(session, conversation, cast("int", passage.position), 1)
        occurred_at = (
            write.policy.passage_time(write.owner, second_times[0])
            if second_times[0] is not None
            else passage.occurred_at
        )
        new = Passage(
            kind=conversation.kind,
            id=uuid7_at(occurred_at),
            conversation_id=conversation.id,
            project_id=conversation.project_id,
            number=new_number,
            position=cast("int", passage.position) + 1,
            speaker_id=passage.speaker_id,
            occurred_at=occurred_at,
            start_ms=second_times[0],
            end_ms=second_times[1],
            text_origin=passage.text_origin,
            text=second,
        )
        session.add(new)
        passage.text = first
        passage.start_ms, passage.end_ms = first_times
        await self._flush(session)
        await passage_hooks.on_split(session, passage.id, new.id, cut, old_text.index(second, cut))
        passage_revisions.record(
            session,
            conversation,
            actor,
            "split",
            at=timestamp_of(passage.id),
            passage_number=number,
            numbers=[number, new_number],
            old_text=old_text,
            new_text=first,
            details=_split_details(new_number, second, data.at, cut, point, old_times),
        )
        await self._finish(session, write, actor, "split", [passage.id, new.id])
        return await self._out(session, write, actor, [number, new_number])

    def _split_ms(self, passage: Passage, data: PassageSplitIn, cut: int) -> int | None:
        if data.at_ms is None:
            return split_time(passage.start_ms, passage.end_ms, cut, len(passage.text))
        if not point_in_range(passage.start_ms, passage.end_ms, data.at_ms):
            raise _bad_split("at_ms")
        return data.at_ms

    # ------------------------------------------------------------------
    # Merge
    # ------------------------------------------------------------------

    async def merge(
        self, session: AsyncSession, conversation: Conversation, number: int, data: PassageMergeIn, actor: User
    ) -> TranscriptChangeOut:
        """Merge the passage with the next one; see the module docstring."""
        write = await self._begin(session, conversation, actor)
        first = await self._passage(session, conversation, number, data.lock_version)
        second = await session.scalar(
            select(Passage)
            .where(*self._of(conversation), Passage.position > first.position)
            .order_by(Passage.position, Passage.number)
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if second is None:
            raise AppError(code=CODE_NO_NEXT, message=_("This is the last passage."), status_code=422)
        if first.speaker_id != second.speaker_id and not data.force:
            raise AppError(
                code=CODE_DIFFERENT_SPEAKERS,
                message=_("The passages have different speakers; merge with force to keep the first one's."),
                status_code=422,
            )
        merged = join_texts(first.text, second.text)
        if len(merged) > TRANSCRIPT_MAX_PASSAGE_CHARS:
            raise AppError(
                code=CODE_TOO_LONG_PASSAGE,
                message=_("A passage holds at most %(count)d characters.") % {"count": TRANSCRIPT_MAX_PASSAGE_CHARS},
                status_code=422,
            )
        await passage_hooks.on_merge(session, first.id, second.id, _merge_shift(first.text, second.text))
        labels = await self._labels(session, conversation, second.speaker_id)
        passage_revisions.record(
            session,
            conversation,
            actor,
            "merge",
            at=timestamp_of(first.id),
            passage_number=number,
            numbers=[number, second.number],
            old_text=first.text,
            new_text=merged,
            details={
                "merged_number": second.number,
                "merged_text": second.text,
                "merged_speaker": labels.get(second.speaker_id) if second.speaker_id else None,
                "forced": first.speaker_id != second.speaker_id,
                "old_times": [[first.start_ms, first.end_ms], [second.start_ms, second.end_ms]],
            },
        )
        first.start_ms, first.end_ms = merged_times((first.start_ms, first.end_ms), (second.start_ms, second.end_ms))
        first.text = merged
        removed, removed_id, removed_position = second.number, second.id, cast("int", second.position)
        await passage_hooks.on_delete(session, [removed_id], actor)
        await session.delete(second)
        await self._flush(session)
        await self._shift_positions(session, conversation, removed_position, -1)
        await self._finish(session, write, actor, "merge", [first.id], [removed_id])
        return await self._out(session, write, actor, [number], [removed])

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    async def delete(
        self,
        session: AsyncSession,
        conversation: Conversation,
        number: int,
        actor: User,
        lock_version: int | None = None,
    ) -> None:
        """Delete the passage; 409 ``passage_has_links`` while a link hook finds a link that blocks it."""
        write = await self._begin(session, conversation, actor)
        passage = await self._passage(session, conversation, number, lock_version)
        if await passage_hooks.has_links(session, passage.id):
            raise AppError(
                code=CODE_HAS_LINKS,
                message=_("The passage is linked; remove its links before deleting it."),
                status_code=409,
            )
        labels = await self._labels(session, conversation, passage.speaker_id)
        passage_revisions.record(
            session,
            conversation,
            actor,
            "delete",
            at=timestamp_of(passage.id),
            passage_number=number,
            old_text=passage.text,
            old_speaker_id=passage.speaker_id,
            details={
                "position": passage.position,
                "old_speaker": labels.get(passage.speaker_id) if passage.speaker_id else None,
                "old_times": [passage.start_ms, passage.end_ms],
            },
        )
        position, passage_id = cast("int", passage.position), passage.id
        await passage_hooks.on_delete(session, [passage_id], actor)
        await session.delete(passage)
        await self._flush(session)
        await self._shift_positions(session, conversation, position, -1)
        await self._finish(session, write, actor, "delete", [], [passage_id])

    # ------------------------------------------------------------------
    # Verify
    # ------------------------------------------------------------------

    async def verify(self, session: AsyncSession, conversation: Conversation, actor: User) -> TranscriptVerificationOut:
        """Mark the transcript verified by *actor*, a person signed in; see the module docstring."""
        principal = ports.access().principal(actor)
        if principal is not None and principal.api_key_id is not None:
            raise _api_key_not_allowed(_("Only a person signed in can mark a transcript verified; API keys cannot."))
        write = await self._begin(session, conversation, actor)
        owner = write.owner
        if (
            owner.transcript_status == passage_revisions.STATUS_NONE
            or await _transcripts.count(session, conversation) == 0
        ):
            raise AppError(code=CODE_NO_TRANSCRIPT, message=_("The meeting has no transcript yet."), status_code=422)
        if owner.transcript_status != passage_revisions.STATUS_VERIFIED:
            owner.transcript_status = passage_revisions.STATUS_VERIFIED
            owner.verified_by_id = actor.id
            owner.verified_at = datetime.now(UTC)
            passage_revisions.record(session, conversation, actor, "verify", at=write.policy.base_time(owner))
            await write.policy.audit(session, owner, actor, EVENT_TRANSCRIPT_VERIFIED, {})
            await session.flush()
            await write.policy.announce(session, owner, actor, ["transcript_status"])
        return await self._status(session, owner, actor)

    async def unverify(
        self, session: AsyncSession, conversation: Conversation, actor: User
    ) -> TranscriptVerificationOut:
        """Take the verified mark back (the transcript is ``imported`` again); a no-op when it is not verified."""
        write = await self._begin(session, conversation, actor)
        if write.owner.transcript_status == passage_revisions.STATUS_VERIFIED:
            await passage_revisions.set_unverified(
                session, conversation, write.owner, actor, passage_revisions.REASON_REQUEST
            )
            await session.flush()
            await write.policy.announce(session, write.owner, actor, ["transcript_status"])
        return await self._status(session, write.owner, actor)

    # ------------------------------------------------------------------
    # Redact
    # ------------------------------------------------------------------

    async def redact(
        self, session: AsyncSession, conversation: Conversation, number: int, data: PassageRedactIn, actor: User
    ) -> TranscriptChangeOut:
        """Hide a span of passage *number*, or all of it, and its history; see the module docstring."""
        hidden = await self.hide(session, conversation, number, data, actor)
        return await self._out(session, hidden.write, actor, [number] if hidden.in_passage else [])

    async def hide(
        self, session: AsyncSession, conversation: Conversation, number: int, data: PassageRedactIn, actor: User
    ) -> Hidden:
        """The redaction itself, for any kind of conversation; the caller reads the passage back."""
        if not ports.access().in_browser(actor):
            raise _api_key_not_allowed(
                _("Only a person signed in in a browser can redact a transcript; API keys and login tokens cannot.")
            )
        write = await self._begin(session, conversation, actor, review=False)
        passage = await self._redaction_target(session, conversation, number, data)
        span = self._span(passage, data) if passage is not None else None
        redaction = await transcript_redaction.apply(session, conversation, write.owner, actor, number, passage, span)
        if redaction is None:  # nothing left to hide: nothing written
            return Hidden(write, None, passage is not None)
        await self._flush(session)
        if passage is not None:
            hidden = (int(redaction.start or 0), int(redaction.end or 0))
            await passage_hooks.on_redact(session, passage.id, *hidden, len(REDACTED_PLACEHOLDER))
            await passage_hooks.reindex(session, conversation.id, [passage.id], [], actor)
        await write.policy.announce(session, write.owner, actor, ["transcript"])
        return Hidden(write, redaction.id, passage is not None)

    async def purge_redaction(
        self,
        session: AsyncSession,
        conversation: Conversation,
        redaction_id: uuid.UUID,
        data: PassageRedactionPurgeIn,
        actor: User,
    ) -> PassageRedactionOut:
        """Delete what redaction *redaction_id* hid, for good; see the module docstring."""
        if not ports.access().in_browser(actor):
            raise _api_key_not_allowed(
                _("Only a person signed in in a browser can purge redacted text; API keys and login tokens cannot.")
            )
        write = await self._begin(session, conversation, actor)
        if not await transcript_redaction.can_see_redacted(session, actor, conversation.project_id):
            raise PermissionDeniedError(_("Only a global or project administrator can purge redacted text."))
        redaction = await transcript_redaction.find(session, conversation, redaction_id)
        if not data.confirm:
            raise AppError(
                code=CODE_CONFIRMATION_REQUIRED,
                message=_("Purging deletes the hidden text for good. Confirm to go on."),
                status_code=422,
                details={"field": "confirm"},
            )
        if await transcript_redaction.purge(session, conversation, write.owner, actor, redaction):
            # Open pages of other readers reload their history: the hidden text is gone for them too.
            await write.policy.announce(session, write.owner, actor, ["transcript"])
        items, _total = await transcript_redaction.list_for_reader(
            session, conversation, actor, redaction_id=redaction.id
        )
        return items[0]

    async def undo_redaction(
        self,
        session: AsyncSession,
        conversation: Conversation,
        redaction_id: uuid.UUID,
        data: PassageRedactionUndoIn,
        actor: User,
    ) -> PassageRedactionUndoOut:
        """Undo redaction *redaction_id*: every reader sees what it hid again; see the module docstring."""
        if not ports.access().in_browser(actor):
            raise _api_key_not_allowed(
                _("Only a person signed in in a browser can undo a redaction; API keys and login tokens cannot.")
            )
        if not redaction_undo.can_undo(actor):
            raise PermissionDeniedError(_("Only an instance administrator can undo a redaction."))
        write = await self._begin(session, conversation, actor)
        redaction = await transcript_redaction.find(session, conversation, redaction_id)
        if redaction.purged_at is not None:
            raise AppError(
                code=CODE_REDACTION_PURGED,
                message=_("The hidden text of this redaction was purged: there is nothing left to restore."),
                status_code=409,
            )
        if not data.confirm:
            raise AppError(
                code=CODE_CONFIRMATION_REQUIRED,
                message=_("Undoing shows the hidden text to every reader of the meeting again. Confirm to go on."),
                status_code=422,
                details={"field": "confirm"},
            )
        number = redaction.passage_number
        undone = await redaction_undo.undo(session, conversation, write.owner, actor, redaction)
        await self._flush(session)
        if undone.passage is not None and undone.old_text is not None:
            await passage_hooks.on_edit(session, undone.passage.id, undone.old_text, undone.passage.text)
            await passage_hooks.reindex(session, conversation.id, [undone.passage.id], [], actor)
        await write.policy.announce(session, write.owner, actor, ["transcript"])
        await session.refresh(write.owner)
        return PassageRedactionUndoOut(
            redaction_id=redaction_id,
            passage_number=number,
            revision_id=undone.revision.id,
            restored_revisions=undone.restored,
            kept_revisions=undone.kept,
            span_placed=undone.placed,
            unplaced=undone.unplaced,
            transcript_status=cast("TranscriptStatus", write.owner.transcript_status),
            meeting_lock_version=write.owner.lock_version,
        )

    async def _redaction_target(
        self, session: AsyncSession, conversation: Conversation, number: int, data: PassageRedactIn
    ) -> Passage | None:
        """Passage *number*, row-locked (409 for a stale ``lock_version``), or None for one only in the history.

        A number that is no passage any more takes no span, and must have existed (404 otherwise).
        """
        try:
            return await self._passage(session, conversation, number, data.lock_version)
        except NotFoundError:
            if not data.whole or not await transcript_redaction.number_in_history(session, conversation, number):
                raise
        into = await transcript_redaction.merged_into(session, conversation, number)
        if into is not None:
            raise AppError(
                code=CODE_PASSAGE_MERGED,
                message=_("This passage was merged into another one; redact that passage instead."),
                status_code=409,
                details={"into": into},
            )
        return None

    def _span(self, passage: Passage, data: PassageRedactIn) -> transcript_redaction.Span | None:
        """The span to hide, widened to whole characters; None for the whole text.

        422 ``bad_redaction_span`` outside the text, 422 ``passage_too_long`` when the placeholder
        would make the text longer than a passage may be.
        """
        if data.start is None or data.end is None:
            return None
        try:
            start, end = redaction_span(passage.text, data.start, data.end)
        except BadSpanError as exc:
            raise AppError(
                code=CODE_BAD_SPAN,
                message=_("The span must lie within the passage's text."),
                status_code=422,
                details={"field": "start" if data.start >= len(passage.text) else "end"},
            ) from exc
        if len(passage.text) - (end - start) + len(REDACTED_PLACEHOLDER) > TRANSCRIPT_MAX_PASSAGE_CHARS:
            raise AppError(
                code=CODE_TOO_LONG_PASSAGE,
                message=_("A passage holds at most %(count)d characters.") % {"count": TRANSCRIPT_MAX_PASSAGE_CHARS},
                status_code=422,
            )
        return transcript_redaction.Span(start, end)

    async def status_out(
        self, session: AsyncSession, conversation: Conversation, reader: User
    ) -> TranscriptVerificationOut:
        """The transcript's review status as *reader* sees it (the verifier named as the history names them)."""
        owner = await policy_for(conversation.kind).owner(session, conversation)
        return await self._status(session, owner, reader)

    async def _status(self, session: AsyncSession, owner: TranscriptOwner, reader: User) -> TranscriptVerificationOut:
        await session.refresh(owner)
        # Who verified is who made the ``verify`` revision: named by the history's rule (``People.actors_out``).
        people = await ports.people().actors_out(
            session, reader, owner.project_id, {owner.verified_by_id} if owner.verified_by_id is not None else set()
        )
        return TranscriptVerificationOut(
            transcript_status=cast("TranscriptStatus", owner.transcript_status),
            verified_by=people.get(owner.verified_by_id) if owner.verified_by_id is not None else None,
            verified_at=owner.verified_at,
            meeting_lock_version=owner.lock_version,
        )


def _split_details(
    new_number: int, second: str, requested: int, cut: int, point: int | None, old_times: tuple[int | None, int | None]
) -> dict[str, Any]:
    return {
        "new_number": new_number,
        "second_text": second,
        "at": cut,
        "requested_at": requested,
        "at_ms": point,
        "old_times": list(old_times),
    }


def _merge_shift(first: str, second: str) -> int:
    """How far the second passage's code point offsets move in the merged text (``join_texts``)."""
    left = first.rstrip()
    lead = len(second) - len(second.lstrip())
    joiner = 1 if left and second.strip() else 0
    return len(left) + joiner - lead
