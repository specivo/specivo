"""Transcripts of conversations (today: meetings): preview, import (replace or append) and the passage list.

The router checks the module, the meeting's visibility (404) and
``manage_meetings`` (403) before anything here runs, and reads the upload
within its size limit. This service does the rest, the same for REST and,
later, MCP and the web pages.

Preview
    Parses the file and returns the report, the speaker labels with their
    counts and the first passages. It stores nothing and does not lock or
    change the meeting.

Import
    The caller has run :func:`specivo.services.transcript_access.authorize`
    (the router does, before it reads the body). The import ends the read
    transaction (no database connection is held while parsing), parses (no lock is held while parsing; see
    :mod:`specivo.conversations.services.transcript_parsing` for threads and memory), then
    takes the owner's row lock and then the conversation's
    (``ConversationPolicy.begin_import``), so two imports of one meeting run
    one after the other and never interleave their numbers, and writes
    everything in one savepoint: either the whole transcript is stored or
    nothing is. The complete access check (for a meeting
    ``transcript_access.recheck``: credentials, project, module, visibility,
    ``manage_meetings``, "on behalf of") runs again under the lock from fresh
    rows, and the acted-for person must still be able to open the meeting
    after the write.

    - ``replace`` removes the meeting's passages first. It is refused with
      409 ``transcript_has_links`` while a passage carries a link, a
      decision or an action item that blocks it (the checks registered with
      :func:`register_link_check`: passage links,
      :mod:`specivo.services.passage_link_hooks`), unless
      ``force_links`` is set, which the audit row records; the links go with the
      passages (``passage_hooks.on_clear``: no foreign key crosses the schemas).
    - ``append`` adds the passages after the last one; a meeting holds at
      most the policy's passage cap (``TRANSCRIPT_MAX_MEETING_PASSAGES``; 422
      ``transcript_too_long``).
    - A meeting with redactions takes an import only with ``force_redactions``
      (409 ``transcript_has_redactions``): the file would bring the hidden
      words back (:mod:`specivo.conversations.services.transcript_redaction`).
    - The flag is a confirmation, not a right: an import into a meeting with
      redactions brings back what they hid, which is what undoing a redaction
      does, so it needs the undo right as well
      (``redaction_undo.can_undo``: an instance administrator in a browser
      session). Anyone else (a meeting manager, any API key or agent, a login
      token sent as Bearer, MCP) gets 403 ``transcript_redactions_forbidden``
      whatever the flags, checked under the locks after the confirmation
      (so the 409 above is unchanged) and before anything is written; the
      refusal is audited (``transcript_import_refused``: codes and flags,
      no text). This holds for an append too: the file appended may hold
      the very words a redaction hid (the original file, or the speech
      service's transcript of the recording), and nothing tells them apart.
    - Once a redaction of the meeting was **purged**, no import is taken at
      all: 403 ``transcript_purged_redactions`` for everyone, an instance
      administrator in a browser included, in either mode and whatever the
      flags, checked under the locks before the confirmations (no flag can
      help, so none is asked for) and audited as the refusal above. A purge
      makes the hidden words unrecoverable and the undo of a purged
      redaction is refused; an import of the original file would bring them
      back by another route. :func:`refuse_purged` gives the same answer to a
      dry run, which stores nothing and so is not audited. Redactions emptied
      because the transcript was replaced do not count: whoever replaced it
      confirmed that hidden words may come back, and may do so again.
    - The two flags confirm different consequences, so neither implies the
      other. Both are checked under the locks before anything is written; a
      refusal lists every consequence still unconfirmed in
      ``details["confirmations"]`` (``code`` and the ``flag`` that confirms
      it). One left keeps its own code; both give 409
      ``transcript_needs_confirmation``.
    - ``offset_ms`` is added to every time in both modes (an append of the
      second half of a recording).

    **Numbering rule.** Numbers are never reused within a conversation, not even
    by a replace when nothing linked to the old passages: a number may have
    been quoted where no link records it (an anchor ``meeting:ACME/12#p34``
    pasted into an issue, a search hit, an agent's notes), and a reused number
    would silently point that quote at different words. So every import
    continues ``conversations.passage_sequence``: a first import numbers 1..n, a
    replace of it n+1..2n, an append after deletes continues after the
    highest number ever handed out. Positions (the reading order) restart at
    1 on a replace and continue after the last passage on an append.

    Each passage gets a UUID v7 id from its ``occurred_at`` (the meeting's
    start plus ``start_ms``), which places it in its month partition.

    Speaker labels become ``speakers`` rows, one per distinct label as
    written (case-sensitive) and unmapped; a label the meeting already has
    keeps its row and its mapping. The labels nobody has mapped are then
    matched automatically (``SpeakerService.auto_match``). A replace removes the speakers no passage
    uses any more (also when it replaced no passage). The meeting becomes ``held`` with ``transcript_status``
    ``imported`` (a verified transcript is unverified, with an ``unverify`` row
    and audit event after the import row), its warning counts
    are stored (a replace resets them, an append adds to them), one
    ``passage_revisions`` row of action ``import`` records who imported, and
    on whose behalf, and an audit event ``meeting_transcript_imported`` is
    written (number, mode, counts, ``force_links``, ``force_redactions`` and how many labels were matched
    automatically; never text or labels).

An agent acting for a person (a service account whose key works for
someone) may preview and import only when that person may manage meetings in
the project and open this meeting (``meeting_access.guard``, part of
``transcript_access``); else 403 ``on_behalf_of_not_permitted``, before the
file is read.

Passage text is plain text and is returned exactly as stored; every renderer
escapes it.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from fastapi import Request
from sqlalchemy import Select, delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import ports
from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import ACTION_IMPORT, ERASED_PLACEHOLDER, Passage, Speaker, normalize_label
from specivo.conversations.policy import (
    EVENT_TRANSCRIPT_IMPORT_REFUSED,
    EVENT_TRANSCRIPT_IMPORTED,
    ConversationPolicy,
    TranscriptOwner,
    policy_for,
)
from specivo.conversations.schemas.transcript import (
    ImportMode,
    ParsedPassageOut,
    ParseIssueOut,
    PassageOut,
    SpeakerCountOut,
    TranscriptImportOut,
    TranscriptPreviewOut,
)
from specivo.conversations.services import (
    index,
    passage_hooks,
    passage_revisions,
    purge,
    redaction_undo,
    retention,
    transcript_parsing,
    transcript_redaction,
)
from specivo.conversations.services.conversation_service import take_numbers
from specivo.conversations.services.passage_reads import escape_like, reading_order
from specivo.conversations.services.speaker_names import speaker_names
from specivo.conversations.services.speaker_service import SpeakerService
from specivo.conversations.transcripts import ParsedPassage, ParseIssue, ParseResult
from specivo.core.constants import (
    TRANSCRIPT_ERRORS_SHOWN,
    TRANSCRIPT_INSERT_BATCH,
    TRANSCRIPT_MAX_TIME_MS,
    TRANSCRIPT_PREVIEW_PASSAGES,
)
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

MODE_REPLACE: ImportMode = "replace"
MODE_APPEND: ImportMode = "append"
CODE_INVALID = "transcript_invalid"
CODE_HAS_LINKS = "transcript_has_links"
CODE_TOO_LONG = "transcript_too_long"
CODE_HAS_REDACTIONS = "transcript_has_redactions"
CODE_NEEDS_CONFIRMATION = "transcript_needs_confirmation"
CODE_REDACTIONS_FORBIDDEN = "transcript_redactions_forbidden"
CODE_PURGED_REDACTIONS = "transcript_purged_redactions"
#: The option that confirms each consequence an import is refused for until it is confirmed.
FLAG_LINKS = "force_links"
FLAG_REDACTIONS = "force_redactions"

#: What an import makes of the owner: held, with an imported transcript.
OWNER_STATUS_HELD = "held"

#: A check whether a passage of a conversation carries a link, decision or action item that blocks a replace.
LinkCheck = Callable[[AsyncSession, int], Awaitable[bool]]
_link_checks: list[LinkCheck] = []
#: A check run before a forced replace removes the links of a conversation: raises to refuse it.
ForcedClearCheck = Callable[[AsyncSession, int, "User"], Awaitable[None]]
_forced_clear_checks: list[ForcedClearCheck] = []

_speakers = SpeakerService()


def register_link_check(check: LinkCheck) -> None:
    """Make a replace without ``force_links`` refuse while *check* finds something linked to the meeting's passages.

    The passage link, decision and action item services register theirs; until
    they exist nothing is linked and a replace always goes ahead.
    """
    if check not in _link_checks:
        _link_checks.append(check)


def register_forced_clear_check(check: ForcedClearCheck) -> None:
    """Run *check* before a forced replace removes linked passages; it raises to refuse the replace.

    The passage link service registers one that refuses (403) when a link the
    replace would remove points at an item the actor may not change, as
    removing that link by hand would be refused.
    """
    if check not in _forced_clear_checks:
        _forced_clear_checks.append(check)


async def transcript_has_links(session: AsyncSession, conversation_id: int) -> bool:
    """Whether any registered check finds a link, decision or action item on the conversation's passages."""
    ports.ensure_core()
    for check in _link_checks:
        if await check(session, conversation_id):
            return True
    return False


@dataclass(frozen=True, slots=True)
class TranscriptUpload:
    """A transcript file and how to import it."""

    content: bytes
    filename: str | None = None
    format: str | None = None
    mode: ImportMode = MODE_REPLACE
    offset_ms: int = 0
    #: Confirms that a replace removes the links, decisions and action items on the old passages.
    force_links: bool = False
    #: Confirms that the import brings back text that was redacted from the transcript.
    force_redactions: bool = False


@dataclass(frozen=True, slots=True)
class _Consequences:
    """What an import would do beyond storing the file: how many passages a replace removes, and why to ask."""

    existing: int = 0
    links: bool = False
    redactions: bool = False


def _needs_confirmation(consequences: _Consequences, upload: TranscriptUpload) -> AppError | None:
    """The 409 for the consequences *upload* has not confirmed, naming the flag of each; None when all are."""
    pending: list[tuple[str, str, str]] = []
    if consequences.redactions and not upload.force_redactions:
        message = _("Parts of this transcript were redacted; importing brings the file's text back, hidden words too.")
        pending.append((CODE_HAS_REDACTIONS, FLAG_REDACTIONS, message))
    if consequences.links and not upload.force_links:
        message = _("Passages of this transcript are linked; replacing it removes those links.")
        pending.append((CODE_HAS_LINKS, FLAG_LINKS, message))
    if not pending:
        return None
    flags = " ".join(f"{flag}=true" for _code, flag, _message in pending)
    details = {"confirmations": [{"code": code, "flag": flag} for code, flag, _message in pending]}
    code = pending[0][0] if len(pending) == 1 else CODE_NEEDS_CONFIRMATION
    reasons = " ".join(m for _code, _flag, m in pending)
    return AppError(
        code=code,
        message=_("%(reasons)s Import again with %(flags)s to go ahead.") % {"reasons": reasons, "flags": flags},
        status_code=409,
        details=details,
    )


def _redactions_forbidden() -> AppError:
    """403 ``transcript_redactions_forbidden``: only who may undo a redaction may import over one."""
    return AppError(
        code=CODE_REDACTIONS_FORBIDDEN,
        message=_(
            "Parts of this transcript were redacted. Importing over it brings the hidden words back, "
            "which only an instance administrator signed in in a browser may do; API keys, agents and "
            "login tokens cannot."
        ),
        status_code=403,
    )


def purged_redactions_refusal() -> AppError:
    """403 ``transcript_purged_redactions``: a redaction was purged, so nobody may import over the transcript."""
    return AppError(
        code=CODE_PURGED_REDACTIONS,
        message=_(
            "Redacted text of this transcript was purged: those words are gone for good, so no transcript "
            "can be imported into this meeting, by anyone, administrators included."
        ),
        status_code=403,
    )


async def refuse_purged(session: AsyncSession, conversation: Conversation) -> None:
    """Raise :func:`purged_redactions_refusal` when a redaction of *conversation* was purged (dry runs; no audit)."""
    if await transcript_redaction.has_purged_redactions(session, conversation.id):
        raise purged_redactions_refusal()


def _refusal_details(code: str, upload: TranscriptUpload) -> dict[str, Any]:
    """What the audit row of a refused import holds: codes and flags, never text or the file's name."""
    return {
        "code": code,
        "mode": upload.mode,
        "force_links": upload.force_links,
        "force_redactions": upload.force_redactions,
    }


async def _check_not_purged(
    session: AsyncSession,
    policy: ConversationPolicy,
    owner: TranscriptOwner,
    actor: User,
    conversation: Conversation,
    upload: TranscriptUpload,
) -> None:
    """Refuse (403, audited) any import into a conversation with a purged redaction; see the module."""
    if not await transcript_redaction.has_purged_redactions(session, conversation.id):
        return
    details = _refusal_details(CODE_PURGED_REDACTIONS, upload)
    await policy.audit_refusal(session, owner, actor, EVENT_TRANSCRIPT_IMPORT_REFUSED, details)
    raise purged_redactions_refusal()


async def _check_may_restore(
    session: AsyncSession,
    policy: ConversationPolicy,
    owner: TranscriptOwner,
    actor: User,
    consequences: _Consequences,
    upload: TranscriptUpload,
) -> None:
    """Refuse (403, audited) an import over redactions by anyone who may not undo a redaction; see the module."""
    if not consequences.redactions or redaction_undo.can_undo(actor):
        return
    details = _refusal_details(CODE_REDACTIONS_FORBIDDEN, upload)
    await policy.audit_refusal(session, owner, actor, EVENT_TRANSCRIPT_IMPORT_REFUSED, details)
    raise _redactions_forbidden()


@dataclass(frozen=True, slots=True)
class PassageFilters:
    """Filters of the passage list: a speaker label, a starting passage, words in the text, given numbers."""

    speaker: str | None = None
    from_number: int | None = None
    q: str | None = None
    numbers: tuple[int, ...] | None = None


async def release_connection(session: AsyncSession) -> None:
    """End the read transaction so no pooled connection is held while a file is read or parsed.

    Sessions keep their objects loaded across a commit (``expire_on_commit``
    is off); the import reloads the owner and the conversation under their row locks afterwards.
    """
    await session.commit()


def _issue_out(issue: ParseIssue) -> ParseIssueOut:
    return ParseIssueOut(line=issue.line, code=issue.code, message=issue.message, path=issue.path)


def _invalid(result: ParseResult) -> AppError:
    """422 ``transcript_invalid`` with the first errors, their codes unchanged."""
    return AppError(
        code=CODE_INVALID,
        message=_("The transcript cannot be imported."),
        status_code=422,
        details={
            "format": result.format,
            "errors": [e.to_dict() for e in result.errors[:TRANSCRIPT_ERRORS_SHOWN]],
            # Counted among the errors the parser reports, which stop at TRANSCRIPT_MAX_REPORTED_ISSUES.
            "error_count": len(result.errors),
        },
    )


async def _parse(upload: TranscriptUpload) -> ParseResult:
    result = await transcript_parsing.parse(upload.content, upload.filename, upload.format)
    if not result.ok:
        raise _invalid(result)
    return result


def _shift(value: int | None, offset_ms: int) -> int | None:
    return None if value is None else value + offset_ms


def _check_offset(passages: Sequence[ParsedPassage], offset_ms: int) -> None:
    if offset_ms == 0:
        return
    latest = max((t for p in passages for t in (p.start_ms, p.end_ms) if t is not None), default=0)
    if latest + offset_ms > TRANSCRIPT_MAX_TIME_MS:
        raise ValidationError(
            _("The offset moves passage times past the largest time a passage can have."), field="offset_ms"
        )


def _merged_counts(old: dict[str, int] | None, new: dict[str, int]) -> dict[str, int]:
    merged = Counter(old or {})
    merged.update(new)
    return dict(merged)


def _passage_out(passage: Passage, label: str | None, name: str | None) -> PassageOut:
    return PassageOut(
        number=passage.number,
        position=passage.position,
        speaker=label,
        speaker_name=name,
        speaker_id=passage.speaker_id,
        start_ms=passage.start_ms,
        end_ms=passage.end_ms,
        text=passage.text,
        lock_version=passage.lock_version,
        created_at=passage.created_at,
        updated_at=passage.updated_at,
    )


class TranscriptService:
    """See the module docstring."""

    async def _check_room(
        self,
        session: AsyncSession,
        conversation: Conversation,
        policy: ConversationPolicy,
        upload: TranscriptUpload,
        adding: int,
    ) -> None:
        if upload.mode != MODE_APPEND or policy.passage_cap is None:
            return
        if await self.count(session, conversation) + adding > policy.passage_cap:
            raise too_long(policy.passage_cap)

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    async def preview(
        self, session: AsyncSession, upload: TranscriptUpload, *, conversation: Conversation | None = None
    ) -> TranscriptPreviewOut:
        """The parse report of *upload*; stores nothing. 422 ``transcript_invalid`` for a fatal error.

        The caller ran ``transcript_access.authorize`` for the meeting first.
        """
        await release_connection(session)
        result = await _parse(upload)
        _check_offset(result.passages, upload.offset_ms)
        return TranscriptPreviewOut(
            format=result.format,
            passage_count=len(result.passages),
            # Also with a legal hold, which refuses the replacement: not every reader may know of one.
            deletes_history_on_replace=conversation is not None and conversation.passage_sequence > 0,
            speakers=[SpeakerCountOut(label=s.label, count=s.count) for s in result.speakers],
            passages=[
                ParsedPassageOut(
                    **{
                        **p.to_dict(),
                        "start_ms": _shift(p.start_ms, upload.offset_ms),
                        "end_ms": _shift(p.end_ms, upload.offset_ms),
                    }
                )
                for p in result.passages[:TRANSCRIPT_PREVIEW_PASSAGES]
            ],
            warnings=[_issue_out(w) for w in result.warnings],
            warning_counts=dict(result.warning_counts),
        )

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    async def import_(
        self,
        session: AsyncSession,
        conversation: Conversation,
        actor: User,
        upload: TranscriptUpload,
        request: Request | None = None,
    ) -> TranscriptImportOut:
        """Store *upload* as the transcript (``replace``) or after it (``append``); see the module.

        The caller ran the owner's first access check (``transcript_access.authorize``); the whole
        check runs again here under the owner's and the conversation's row locks, after the parse,
        before any write.
        """
        policy = policy_for(conversation.kind)
        await release_connection(session)
        result = await _parse(upload)
        _check_offset(result.passages, upload.offset_ms)
        owner = await policy.begin_import(session, conversation, actor, request)
        replaces = upload.mode == MODE_REPLACE
        await retention.check_import(session, conversation, policy.base_time(owner), replaces, actor)
        await _check_not_purged(session, policy, owner, actor, conversation, upload)
        consequences = await self._consequences(session, conversation, upload)
        refusal = _needs_confirmation(consequences, upload)
        if refusal is not None:
            raise refusal
        await _check_may_restore(session, policy, owner, actor, consequences, upload)
        async with session.begin_nested():
            replaced = await self._clear(session, conversation, consequences, actor)
            await self._check_room(session, conversation, policy, upload, len(result.passages))
            verified = owner.transcript_status == passage_revisions.STATUS_VERIFIED
            first_number, written = await self._store(session, conversation, policy, owner, result, upload)
            auto_mapped = await _speakers.auto_match(session, conversation, actor, owner)
            await self._record(session, conversation, policy, owner, actor, result, upload, replaced, first_number)
            if upload.mode == MODE_REPLACE and first_number > 1 and not conversation.legal_hold:
                await purge.forget_replaced(session, conversation, (), ERASED_PLACEHOLDER, actor.id, by_import=True)
            if verified:
                await passage_revisions.set_unverified(
                    session, conversation, owner, actor, passage_revisions.REASON_EDITED, after=ACTION_IMPORT
                )
            await passage_hooks.imported(session, conversation.id, actor, written)
        await policy.confirm_after_write(session, owner, actor)
        details = {**_import_details(result, upload, replaced), "auto_mapped": auto_mapped}
        await policy.audit(session, owner, actor, EVENT_TRANSCRIPT_IMPORTED, details)
        await policy.announce_import(session, owner, actor)
        return TranscriptImportOut(
            mode=upload.mode,
            format=result.format,
            imported=len(result.passages),
            replaced=replaced,
            first_number=first_number,
            last_number=first_number + len(result.passages) - 1,
            passage_count=await self.count(session, conversation),
            speakers=await self.speaker_counts(session, conversation),
            warnings=[_issue_out(w) for w in result.warnings],
            warning_counts=dict(result.warning_counts),
            transcript_status=owner.transcript_status,
            meeting_lock_version=owner.lock_version,
        )

    async def _consequences(
        self, session: AsyncSession, conversation: Conversation, upload: TranscriptUpload
    ) -> _Consequences:
        """What the import would remove (a replace) and whether it needs a confirmation; read under the locks."""
        redactions = await transcript_redaction.has_redactions(session, conversation.id)
        if upload.mode != MODE_REPLACE:
            return _Consequences(redactions=redactions)
        existing = await self.count(session, conversation)
        links = existing > 0 and await transcript_has_links(session, conversation.id)
        return _Consequences(existing=existing, links=links, redactions=redactions)

    async def _clear(
        self, session: AsyncSession, conversation: Conversation, consequences: _Consequences, actor: User
    ) -> int:
        """For a replace: delete the passages and their links (the caller checked ``force_links``).

        A replace that removes links first runs the registered forced-clear
        checks, which refuse it when a link it would remove is one the actor
        may not remove.
        """
        existing = consequences.existing
        if existing == 0:
            return 0
        if consequences.links:
            for check in _forced_clear_checks:
                await check(session, conversation.id, actor)
        await passage_hooks.on_clear(session, conversation.id, actor)
        await index.clear(session, conversation)
        await session.execute(
            delete(Passage).where(Passage.kind == conversation.kind, Passage.conversation_id == conversation.id)
        )
        return existing

    async def _store(
        self,
        session: AsyncSession,
        conversation: Conversation,
        policy: ConversationPolicy,
        owner: TranscriptOwner,
        result: ParseResult,
        upload: TranscriptUpload,
    ) -> tuple[int, list[tuple[uuid.UUID, str, str]]]:
        """Insert the speakers and passages and move the owner on.

        The first new passage number, and the new passages as ``passage_hooks.Written`` (no old text).
        """
        speakers = await self._speaker_ids(session, conversation, (s.label for s in result.speakers))
        start_position = 0 if upload.mode == MODE_REPLACE else await self._last_position(session, conversation)
        first_number = await take_numbers(session, conversation, len(result.passages))
        rows = []
        for place, p in enumerate(result.passages):
            start_ms = _shift(p.start_ms, upload.offset_ms)
            occurred_at = policy.passage_time(owner, start_ms)
            rows.append(
                {
                    "kind": conversation.kind,
                    "id": uuid7_at(occurred_at),
                    "conversation_id": conversation.id,
                    "project_id": conversation.project_id,
                    "number": first_number + place,
                    "position": start_position + place + 1,
                    "speaker_id": speakers.get(p.speaker) if p.speaker is not None else None,
                    "occurred_at": occurred_at,
                    "start_ms": start_ms,
                    "end_ms": _shift(p.end_ms, upload.offset_ms),
                    "text_origin": policy.import_text_origin,
                    "text": p.text,
                    "lock_version": 1,
                }
            )
        for begin in range(0, len(rows), TRANSCRIPT_INSERT_BATCH):
            await session.execute(insert(Passage).values(rows[begin : begin + TRANSCRIPT_INSERT_BATCH]))
        if upload.mode == MODE_REPLACE:
            await self._drop_unused_speakers(session, conversation, policy, owner)
        owner.transcript_status = passage_revisions.STATUS_IMPORTED
        owner.status = OWNER_STATUS_HELD
        owner.verified_by_id = None
        owner.verified_at = None
        counts = dict(result.warning_counts)
        owner.transcript_warning_counts = (
            counts if upload.mode == MODE_REPLACE else _merged_counts(owner.transcript_warning_counts, counts)
        )
        await session.flush()
        return first_number, [(cast("uuid.UUID", row["id"]), "", cast("str", row["text"])) for row in rows]

    async def _speaker_ids(
        self, session: AsyncSession, conversation: Conversation, labels: Iterable[str]
    ) -> dict[str, int]:
        """The speaker id of every label, creating unmapped rows for the labels the conversation does not have."""
        known = await self._speakers_by_label(session, conversation)
        new = [label for label in dict.fromkeys(labels) if label not in known]
        rows = [
            {"conversation_id": conversation.id, "label": label, "label_normalized": normalize_label(label)}
            for label in new
        ]
        for begin in range(0, len(rows), TRANSCRIPT_INSERT_BATCH):
            await session.execute(insert(Speaker).values(rows[begin : begin + TRANSCRIPT_INSERT_BATCH]))
        return await self._speakers_by_label(session, conversation) if new else known

    async def _speakers_by_label(self, session: AsyncSession, conversation: Conversation) -> dict[str, int]:
        rows = await session.execute(
            select(Speaker.label, Speaker.id).where(Speaker.conversation_id == conversation.id)
        )
        return {label: speaker_id for label, speaker_id in rows.all()}

    async def _drop_unused_speakers(
        self, session: AsyncSession, conversation: Conversation, policy: ConversationPolicy, owner: TranscriptOwner
    ) -> None:
        """Delete the speakers no passage uses; external people only they named in a restricted owner go too."""
        used = (
            select(Passage.id)
            .where(Passage.kind == conversation.kind, Passage.conversation_id == conversation.id)
            .where(Passage.speaker_id == Speaker.id)
            .exists()
        )
        dropped = await session.execute(
            delete(Speaker)
            .where(Speaker.conversation_id == conversation.id, ~used)
            .returning(Speaker.external_participant_id)
        )
        externals = [eid for eid in dropped.scalars() if eid is not None]
        await policy.prune_external_people(session, owner, externals)

    async def _last_position(self, session: AsyncSession, conversation: Conversation) -> int:
        last = await session.scalar(select(func.max(Passage.position)).where(*_of(conversation)))
        return int(last or 0)

    async def _record(
        self,
        session: AsyncSession,
        conversation: Conversation,
        policy: ConversationPolicy,
        owner: TranscriptOwner,
        actor: User,
        result: ParseResult,
        upload: TranscriptUpload,
        replaced: int,
        first_number: int,
    ) -> None:
        """The ``passage_revisions`` row of the import, with the acting principal."""
        passage_revisions.record(
            session,
            conversation,
            actor,
            ACTION_IMPORT,
            at=policy.base_time(owner),
            details={
                **_import_details(result, upload, replaced),
                "first_number": first_number,
                "last_number": first_number + len(result.passages) - 1,
                "warning_counts": dict(result.warning_counts),
            },
        )
        await session.flush()

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def count(self, session: AsyncSession, conversation: Conversation) -> int:
        """How many passages the conversation has."""
        return int(await session.scalar(select(func.count()).select_from(Passage).where(*_of(conversation))) or 0)

    async def speaker_counts(self, session: AsyncSession, conversation: Conversation) -> list[SpeakerCountOut]:
        """The speaker labels with their passage counts, in order of first appearance."""
        stmt = (
            select(Speaker.label, func.count(Passage.id))
            .join(Passage, (Passage.speaker_id == Speaker.id) & (Passage.kind == conversation.kind))
            .where(Speaker.conversation_id == conversation.id)
            .group_by(Speaker.id, Speaker.label)
            .order_by(func.min(Passage.position), Speaker.id)
        )
        return [SpeakerCountOut(label=label, count=int(count)) for label, count in (await session.execute(stmt)).all()]

    async def list_passages(
        self,
        session: AsyncSession,
        conversation: Conversation,
        reader: User,
        filters: PassageFilters,
        offset: int,
        limit: int,
    ) -> tuple[list[PassageOut], int]:
        """A page of the passages in reading order, and how many match. The caller checked visibility.

        ``speaker`` is the label as written; ``speaker_name`` the name *reader*
        sees for it through the mapping (``speaker_names.speaker_names``).
        """
        stmt = await self._filtered(session, conversation, filters)
        total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = (
            await session.execute(stmt.order_by(*reading_order(conversation.kind)).offset(offset).limit(limit))
        ).all()
        names = await speaker_names(
            session,
            reader,
            {(p.speaker_id, label, uid, ext) for p, label, uid, ext in rows if p.speaker_id and label is not None},
        )
        return [
            _passage_out(passage, label, names.get(passage.speaker_id) if passage.speaker_id else None)
            for passage, label, _uid, _ext in rows
        ], total

    async def _filtered(
        self, session: AsyncSession, conversation: Conversation, filters: PassageFilters
    ) -> Select[Passage, str | None, int | None, int | None]:
        stmt = (
            select(Passage, Speaker.label, Speaker.user_id, Speaker.external_participant_id)
            .outerjoin(Speaker, Speaker.id == Passage.speaker_id)
            .where(*_of(conversation))
        )
        if filters.numbers is not None:
            stmt = stmt.where(Passage.number.in_(filters.numbers))
        if filters.speaker is not None:
            stmt = stmt.where(Speaker.label == filters.speaker)
        if filters.q:
            stmt = stmt.where(Passage.text.ilike(f"%{escape_like(filters.q)}%", escape="\\"))
        if filters.from_number is not None:
            start = await session.scalar(
                select(Passage.position).where(*_of(conversation), Passage.number == filters.from_number)
            )
            if start is None:
                raise ValidationError(_("The meeting has no passage with this number"), field="from_number")
            stmt = stmt.where(Passage.position >= start)
        return stmt


def _of(conversation: Conversation) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """The passages of *conversation* (the kind prunes to its partitions)."""
    return Passage.kind == conversation.kind, Passage.conversation_id == conversation.id


def too_long(cap: int) -> AppError:
    """422 ``transcript_too_long``: a conversation holds at most *cap* passages."""
    return AppError(
        code=CODE_TOO_LONG,
        message=_("A meeting holds at most %(count)d passages.") % {"count": cap},
        status_code=422,
    )


def _import_details(result: ParseResult, upload: TranscriptUpload, replaced: int) -> dict[str, Any]:
    """Mode, format, counts and flags of an import: what the revision row and the audit row both record."""
    return {
        "mode": upload.mode,
        "format": result.format,
        "imported": len(result.passages),
        "replaced": replaced,
        "offset_ms": upload.offset_ms,
        "force_links": upload.force_links,
        "force_redactions": upload.force_redactions,
    }
