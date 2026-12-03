"""Redaction of transcript text: hide a secret said in a meeting from everyone but administrators.

The operation itself is :meth:`TranscriptReviewService.redact
<specivo.services.transcript_review.TranscriptReviewService.redact>`; this
module stores what it hides and decides who sees it again.

Who may redact
    Whoever may review the transcript (``manage_meetings``), as a person
    signed in: like verify, any API key, and so every agent, gets 403
    ``api_key_not_allowed``.

Who sees redacted text (:func:`can_see_redacted`)
    Only a person **signed in** (browser session or login token) who is a
    global administrator or holds ``manage_project`` in the meeting's project
    (the project administrator role, or a role with ``*``). Everyone else,
    participants, managers of meetings and every API key (agents, and an
    administrator's own key) included, sees :data:`REDACTED_PLACEHOLDER`.

What a redaction does (:func:`apply`)
    - **The passage.** A span (code points, widened to whole characters by
      :func:`specivo.services.transcript_text.redaction_span`) or the whole
      text is replaced by the placeholder in ``passages.text``. The hidden
      span is kept in ``passage_redactions.text``.
    - **The history.** Every earlier row of the passage's *lineage* that
      holds text (``edit_text``, ``split``, ``merge``, ``delete``) has its
      text fields replaced, whole, by the placeholder (``old_text``,
      ``new_text`` and the text keys of ``details``,
      :data:`REVISION_TEXT_DETAIL_KEYS`); the values it had are kept in
      ``passage_revision_originals``. The lineage is every passage number
      joined to this one by a split or a merge, transitively, so the text of
      a passage that was cut from, or merged into, this one is hidden too.
      Whole fields, not occurrences of the span: an earlier version may hold
      the secret spelled differently (a mis-transcription corrected later),
      which a search for the span would miss. Actions, numbers, times,
      speakers and who made each change stay readable.
    - **A history-only redaction.** A number that is no passage any more
      (deleted, or merged away) can still be redacted: only its lineage's
      history is hidden, and the redaction has no span.
    - One ``redact`` revision row (``details``: ``numbers``,
      ``redaction_id``, ``whole``, ``history_only``, ``hidden_revisions``) and
      one audit event ``meeting_transcript_redacted`` with the same details;
      neither holds any text, offset or length.

Storage rule: **the placeholder is what is stored** in ``passages`` and
``passage_revisions``; the hidden text lives only in ``passage_redactions``
and ``passage_revision_originals``, and only this module reads those two
tables (a test enforces it). So any reader of passages or history, also one
added later (passage search, quotes, MCP, the context pack), is safe by
construction, and the only way back to the text is through
:func:`can_see_redacted`.

Verification: a redaction does **not** unverify the transcript. It hides,
it does not correct: what the verifier checked still stands, and asking for
a new verification after each redaction would only discourage redacting.
The ``redact`` row in the history shows that it happened after.

Search and embeddings: passages are not indexed yet. Passage search must
index ``passages.text`` only (never these tables or revision text), and the
re-index hook it registers (``passage_hooks.register_reindex``) is called
with the redacted passage's id, after which it must replace the passage's
chunks and their embeddings in the same transaction, so no snippet or
vector of the old text survives.

Passage links: a link span overlapping the hidden span is widened or moved
to cover the placeholder (``passage_hooks.on_redact``); a quote is always
re-read from ``passages.text``, never stored with the link.

There is no hard purge: administrators can still read the hidden text.
Deleting the meeting deletes it with everything else (``CASCADE``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.passage import (
    REDACTED_PLACEHOLDER,
    REVISION_TEXT_DETAIL_KEYS,
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
)
from specivo.models.user import User
from specivo.schemas.transcript_review import PassageRedactionOut
from specivo.services import acting_principal, meeting_participants, passage_revisions
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import AuditEvent

#: Revision actions whose rows hold transcript text.
TEXT_ACTIONS: tuple[str, ...] = ("edit_text", "split", "merge", "delete")
#: Revision actions that join passage numbers into one lineage.
LINEAGE_ACTIONS: tuple[str, ...] = ("split", "merge")


async def can_see_redacted(session: AsyncSession, reader: User, project_id: int) -> bool:
    """Whether *reader* may see redacted text of a meeting in *project_id*; see the module docstring.

    Fails closed: anything but a signed-in person (an API key, an agent, a
    task, the anonymous visitor) is refused before any permission is read.
    """
    if reader.is_anonymous or not acting_principal.is_signed_in(reader.id):
        return False
    return await check_permission(reader, project_id, Permission.MANAGE_PROJECT, session)


@dataclass(frozen=True, slots=True)
class RevisionText:
    """The text fields of one revision row as a reader sees them."""

    old_text: str | None
    new_text: str | None
    details: dict[str, Any] | None
    redacted: bool


async def revision_texts(
    session: AsyncSession, meeting: Meeting, reader: User, rows: list[PassageRevision]
) -> dict[int, RevisionText]:
    """The text fields of *rows* for *reader*: as stored, or the originals for a reader allowed to see them.

    Every read of revision text goes through here.
    """
    ids = [r.id for r in rows]
    originals: dict[int, PassageRevisionOriginal] = {}
    if ids:
        found = await session.scalars(
            select(PassageRevisionOriginal).where(PassageRevisionOriginal.revision_id.in_(ids))
        )
        originals = {o.revision_id: o for o in found}
    privileged = bool(originals) and await can_see_redacted(session, reader, meeting.project_id)
    out: dict[int, RevisionText] = {}
    for row in rows:
        original = originals.get(row.id)
        if original is not None and privileged:
            out[row.id] = RevisionText(original.old_text, original.new_text, original.details, True)
        else:
            out[row.id] = RevisionText(row.old_text, row.new_text, row.details, original is not None)
    return out


async def number_in_history(session: AsyncSession, meeting: Meeting, number: int) -> bool:
    """Whether passage *number* ever existed in the meeting: some revision row names it."""
    found = await session.scalar(
        select(PassageRevision.id)
        .where(
            PassageRevision.meeting_id == meeting.id,
            (PassageRevision.passage_number == number) | PassageRevision.details["numbers"].contains([number]),
        )
        .limit(1)
    )
    return found is not None


async def _lineage(session: AsyncSession, meeting: Meeting, number: int) -> set[int]:
    """*number* and every passage number a split or a merge joined to it, transitively."""
    rows = await session.scalars(
        select(PassageRevision.details["numbers"]).where(
            PassageRevision.meeting_id == meeting.id, PassageRevision.action.in_(LINEAGE_ACTIONS)
        )
    )
    groups = [set(numbers or []) for numbers in rows]
    lineage = {number}
    grown = True
    while grown:
        grown = False
        for group in groups:
            if group & lineage and not group <= lineage:
                lineage |= group
                grown = True
    return lineage


def _involves(row: PassageRevision, lineage: set[int]) -> bool:
    numbers = set((row.details or {}).get("numbers") or [])
    return row.passage_number in lineage or bool(numbers & lineage)


def _hide(row: PassageRevision) -> None:
    """Replace the text fields of *row* with the placeholder (whole fields)."""
    if row.old_text is not None:
        row.old_text = REDACTED_PLACEHOLDER
    if row.new_text is not None:
        row.new_text = REDACTED_PLACEHOLDER
    if row.details and any(key in row.details for key in REVISION_TEXT_DETAIL_KEYS):
        row.details = {
            key: REDACTED_PLACEHOLDER if key in REVISION_TEXT_DETAIL_KEYS and value is not None else value
            for key, value in row.details.items()
        }


async def _hide_history(session: AsyncSession, meeting: Meeting, number: int, redaction: PassageRedaction) -> int:
    """Hide the text of every earlier, not yet hidden, revision row of *number*'s lineage; how many."""
    lineage = await _lineage(session, meeting, number)
    rows = await session.scalars(
        select(PassageRevision)
        .outerjoin(PassageRevisionOriginal, PassageRevisionOriginal.revision_id == PassageRevision.id)
        .where(
            PassageRevision.meeting_id == meeting.id,
            PassageRevision.action.in_(TEXT_ACTIONS),
            PassageRevision.id < redaction.revision_id,
            PassageRevisionOriginal.revision_id.is_(None),
        )
        .order_by(PassageRevision.id)
        .with_for_update(of=PassageRevision)
    )
    hidden = 0
    for row in rows:
        if not _involves(row, lineage):
            continue
        session.add(
            PassageRevisionOriginal(
                revision_id=row.id,
                redaction_id=redaction.id,
                old_text=row.old_text,
                new_text=row.new_text,
                details=row.details,
            )
        )
        _hide(row)
        hidden += 1
    return hidden


@dataclass(frozen=True, slots=True)
class Span:
    """The hidden span of a passage's text, already widened to whole characters."""

    start: int
    end: int


async def apply(
    session: AsyncSession,
    meeting: Meeting,
    actor: User,
    number: int,
    passage: Passage | None,
    span: Span | None,
) -> PassageRedaction:
    """Hide *span* of *passage* (all of it when None) and its history; *passage* None: the history only.

    The caller holds the meeting's row lock and has checked who may redact.
    """
    whole = passage is not None and (span is None or (span.start == 0 and span.end == len(passage.text)))
    details: dict[str, Any] = {"whole": whole, "history_only": passage is None}
    row = passage_revisions.record(session, meeting, actor, "redact", passage_number=number, details=details)
    await session.flush()
    redaction = PassageRedaction(meeting_id=meeting.id, passage_number=number, revision_id=row.id)
    if passage is not None:
        start, end = (0, len(passage.text)) if span is None else (span.start, span.end)
        redaction.start, redaction.end, redaction.text = start, end, passage.text[start:end]
        passage.text = passage.text[:start] + REDACTED_PLACEHOLDER + passage.text[end:]
    session.add(redaction)
    await session.flush()
    hidden = await _hide_history(session, meeting, number, redaction)
    details = {**details, "numbers": [number], "redaction_id": redaction.id, "hidden_revisions": hidden}
    row.details = details
    await passage_revisions.log_review_event(
        session,
        meeting,
        actor,
        AuditEvent.MEETING_TRANSCRIPT_REDACTED,
        {"passage_number": number, "revision_id": row.id, **{k: v for k, v in details.items() if k != "numbers"}},
    )
    await session.flush()
    return redaction


async def list_for_reader(
    session: AsyncSession, meeting: Meeting, reader: User, *, offset: int = 0, limit: int = 50
) -> tuple[list[PassageRedactionOut], int]:
    """A page of the meeting's redactions, oldest first; the span and its text only for a privileged reader."""
    where = PassageRedaction.meeting_id == meeting.id
    total = int(await session.scalar(select(func.count(PassageRedaction.id)).where(where)) or 0)
    rows = (
        await session.execute(
            select(PassageRedaction, PassageRevision)
            .join(PassageRevision, PassageRevision.id == PassageRedaction.revision_id)
            .where(where)
            .order_by(PassageRedaction.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    privileged = bool(rows) and await can_see_redacted(session, reader, meeting.project_id)
    people = await meeting_participants.people_out(
        session, reader, {rev.user_id for _red, rev in rows if rev.user_id is not None}
    )
    items = []
    for red, rev in rows:
        details = rev.details or {}
        items.append(
            PassageRedactionOut(
                id=red.id,
                passage_number=red.passage_number,
                revision_id=rev.id,
                whole=bool(details.get("whole")),
                history_only=bool(details.get("history_only")),
                hidden_revisions=int(details.get("hidden_revisions") or 0),
                user=people.get(rev.user_id) if rev.user_id is not None else None,
                created_at=red.created_at,
                **({"start": red.start, "end": red.end, "text": red.text} if privileged else {}),
            )
        )
    return items, total
