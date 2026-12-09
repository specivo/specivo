"""MCP tools of the ``meetings`` toolset for passages: correct them (``specivo_edit_passage``).

``specivo_edit_passage`` edits, splits, merges and deletes a passage through
the transcript review service (``conversations.TranscriptReviewService``).
It finds the meeting as every meetings route does
(``meeting_common.open_meeting``): "not found" for a meeting the caller, or
the person an agent acts for, may not open, and a held
``on_behalf_of_refused`` row when only that person hid it; then the service
checks everything again under the meeting's lock. Connecting passages to the
tracker is ``meeting_passage_links``.

**Stale state.** An edit needs the passage's ``lock_version``. When the
caller gives none, the tool reads the current one just before the change
(as ``specivo_update_issue`` does), so the last writer wins, except that a
change landing between that read and the write is still refused as a
conflict. When the caller gives one and the passage changed since, nothing
changes and the tool reports the conflict. Split, merge and delete pass a
given ``lock_version`` on the same way. An edit that would change nothing
writes nothing and says so.

**Redaction.** Every passage printed here is read through the reader path
(``TranscriptService.list_passages``), so text a redaction hid shows as the
placeholder; no tool here returns revision text.

Marking a transcript verified is a person's act and has no tool; any change
to a verified transcript makes it unverified, and the answer says so.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.transcript import PassageOut
from specivo.conversations.schemas.transcript_review import (
    PassageEditIn,
    PassageMergeIn,
    PassageSplitIn,
    TranscriptChangeOut,
)
from specivo.core.exceptions import AppError, ConflictError, NotFoundError, ValidationError
from specivo.mcp.tools._common import MeetingRef, _log_tool
from specivo.mcp.tools.meeting_common import open_meeting, passage_line, validated
from specivo.mcp.untrusted import content_block, one_line
from specivo.models.meeting import TRANSCRIPT_VERIFIED, Meeting
from specivo.models.user import User
from specivo.schemas.excerpt import parts_text
from specivo.services import passage_link_guards, passage_link_reads
from specivo.services.meeting_service import principal_details
from specivo.services.passage_link_service import PassageLinkService
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent

_review = conversations.TranscriptReviewService()
_transcripts = conversations.TranscriptService()
_links = PassageLinkService()

EDIT_OPS: tuple[str, ...] = ("edit", "split", "merge", "delete")
#: How many of the links blocking a delete the refusal names.
BLOCKING_LINKS_SHOWN = 10


@dataclass(frozen=True, slots=True)
class PassageEdit:
    """What ``specivo_edit_passage`` changes: new text or speaker (edit), a cut point (split), force (merge).

    ``lock_version``: the passage's version as the caller read it; a stale one refuses the change.
    """

    text: str | None = None
    speaker_label: str | None = None
    at: int | None = None
    force: bool = False
    lock_version: int | None = None


@dataclass(frozen=True, slots=True)
class _Target:
    """The meeting an op works on, as found for the caller."""

    ref: MeetingRef
    project_id: int
    meeting: Meeting
    number: int


def _check_op(op: str, ops: tuple[str, ...]) -> None:
    if op not in ops:
        raise ValidationError(message=f"Invalid op '{one_line(op)[:40]}'. Must be one of: {', '.join(ops)}", field="op")


async def _audit(session: AsyncSession, user: User, tool: str, target: _Target, op: str, **extra: Any) -> None:
    details = {"ref": target.ref.text, "op": op, "number": target.number, **extra, **principal_details(user)}
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, tool, details, project_id=target.project_id)


# ---------------------------------------------------------------------------
# Edit, split, merge, delete
# ---------------------------------------------------------------------------


def _passage_missing(target: _Target) -> NotFoundError:
    return NotFoundError(f"{target.ref.text} has no passage p{target.number}")


def _status_line(was_verified: bool, status: str) -> str:
    if was_verified and status != TRANSCRIPT_VERIFIED:
        return f"The transcript is no longer verified (status {status}): a person has to verify it again."
    return f"Transcript status: {status}."


def _change_text(head: str, out: TranscriptChangeOut, was_verified: bool) -> str:
    versions = ", ".join(f"p{p.number}={p.lock_version}" for p in out.passages)
    return "\n".join(
        [
            head,
            *content_block((passage_line(p) for p in out.passages), "passages"),
            *([f"lock_version: {versions}"] if versions else []),
            _status_line(was_verified, out.transcript_status),
        ]
    )


async def _current(
    session: AsyncSession, conversation: conversations.Conversation, user: User, target: _Target
) -> PassageOut:
    """The passage as the caller reads it now (placeholder for redacted words)."""
    rows, _total = await _transcripts.list_passages(
        session, conversation, user, conversations.PassageFilters(numbers=(target.number,)), 0, 1
    )
    if not rows:
        raise _passage_missing(target)
    return rows[0]


@dataclass(frozen=True, slots=True)
class _Edit:
    """One edit op's inputs: who, the passage, its conversation, the arguments, and the status before."""

    user: User
    target: _Target
    conversation: conversations.Conversation
    args: PassageEdit
    was_verified: bool


def _unchanged(data: PassageEditIn, current: PassageOut) -> bool:
    """Whether the edit would leave the passage as it is (the service would write nothing)."""
    same_text = data.text is None or data.text == current.text
    return same_text and (data.speaker is None or data.speaker == current.speaker)


async def _op_edit(session: AsyncSession, e: _Edit) -> str:
    args, n = e.args, e.target.number
    if args.text is None and args.speaker_label is None:
        raise ValidationError(message="op='edit' needs text, speaker_label or both", field="text")
    current = await _current(session, e.conversation, e.user, e.target)
    lock = args.lock_version if args.lock_version is not None else current.lock_version
    fields = {"lock_version": lock, "text": args.text, "speaker": args.speaker_label}
    data = validated(PassageEditIn, {k: v for k, v in fields.items() if v is not None})
    if lock == current.lock_version and _unchanged(data, current):
        return f"p{n} of {e.target.ref.text} already reads like that; nothing was changed."
    what = " and ".join(name for name in ("text", "speaker") if fields[name] is not None)
    out = await _review.edit(session, e.conversation, n, data, e.user)
    return _change_text(f"Edited the {what} of p{n} of {e.target.ref.text}.", out, e.was_verified)


async def _op_split(session: AsyncSession, e: _Edit) -> str:
    args, n = e.args, e.target.number
    if args.at is None:
        raise ValidationError(message="op='split' needs at (a character offset into the text)", field="at")
    split = validated(PassageSplitIn, {"at": args.at, "lock_version": args.lock_version})
    out = await _review.split(session, e.conversation, n, split, e.user)
    new = [f"p{p.number}" for p in out.passages if p.number != n]
    head = f"Split p{n} of {e.target.ref.text} at {args.at}: p{n} and {', '.join(new)} (the second part is new)."
    return _change_text(head, out, e.was_verified)


async def _op_merge(session: AsyncSession, e: _Edit) -> str:
    n = e.target.number
    merge = validated(PassageMergeIn, {"force": e.args.force, "lock_version": e.args.lock_version})
    out = await _review.merge(session, e.conversation, n, merge, e.user)
    gone = ", ".join(f"p{m}" for m in out.removed_numbers)
    return _change_text(
        f"Merged {gone} into p{n} of {e.target.ref.text}; {gone} no longer exists.", out, e.was_verified
    )


async def _op_delete(session: AsyncSession, e: _Edit) -> str:
    n, meeting = e.target.number, e.target.meeting
    await _review.delete(session, e.conversation, n, e.user, e.args.lock_version)
    await session.refresh(meeting, ["transcript_status"])
    status = _status_line(e.was_verified, meeting.transcript_status)
    return f"Deleted p{n} of {e.target.ref.text}. Later passages keep their numbers.\n{status}"


_EDIT_OPS: dict[str, Callable[[AsyncSession, _Edit], Awaitable[str]]] = {
    "edit": _op_edit,
    "split": _op_split,
    "merge": _op_merge,
    "delete": _op_delete,
}


async def _do_edit(session: AsyncSession, user: User, target: _Target, op: str, edit: PassageEdit) -> str:
    """Run *op* on the passage; the answer's text."""
    conversation = await conversations.get(session, target.meeting.conversation_id)
    # The meeting's row lock first (the service takes it again), so the status read is the one the change meets.
    await session.refresh(target.meeting, with_for_update=True)
    was_verified = target.meeting.transcript_status == TRANSCRIPT_VERIFIED
    found = await conversations.passage_by_number(session, conversation.id, conversation.kind, target.number)
    if found is None:
        raise _passage_missing(target)
    return await _EDIT_OPS[op](session, _Edit(user, target, conversation, edit, was_verified))


async def _blocked_by_hidden(session: AsyncSession, user: User, target: _Target) -> bool:
    """Whether a held link of the passage points at an item *user* may not see."""
    found = await conversations.passage_by_number(
        session, target.meeting.conversation_id, conversations.KIND_MEETING, target.number
    )
    if found is None:
        return False
    return (await passage_link_guards.blockers_for(session, user, target.meeting.conversation_id, found.id)).hidden


async def _blocking_links(session: AsyncSession, user: User, target: _Target) -> str:
    """The links blocking the delete (held, to a live target) whose targets *user* sees, for the delete refusal."""
    found = await conversations.passage_by_number(
        session, target.meeting.conversation_id, conversations.KIND_MEETING, target.number
    )
    if found is None:
        return ""
    blocking = await passage_link_guards.live_held_link_ids(session, found.id)
    links, _total = await passage_link_reads.links_for_reader(session, target.meeting, user, target.number)
    held = [link for link in links if link.id in blocking]
    shown = [f"{link.target_ref} ({parts_text(link.parts)})" for link in held[:BLOCKING_LINKS_SHOWN]]
    return ", ".join(shown)


async def _edit_passage(
    session: AsyncSession, user: User, ref: str, number: int, op: str, edit: PassageEdit | None = None
) -> str:
    """Edit, split, merge or delete passage *number*; see ``specivo_edit_passage``."""
    _check_op(op, EDIT_OPS)
    edit = edit or PassageEdit()
    parsed, project, meeting = await open_meeting(session, user, ref, Permission.MANAGE_MEETINGS)
    target = _Target(parsed, project.id, meeting, number)
    try:
        answer = await _do_edit(session, user, target, op, edit)
    except ConflictError:
        given = f" since lock_version {edit.lock_version}" if edit.lock_version is not None else ""
        raise ConflictError(
            f"p{number} of {parsed.text} was changed{given}; nothing was changed. "
            "Read it again (specivo_read_transcript) and retry."
        ) from None
    except AppError as exc:
        if exc.code != conversations.PASSAGE_HAS_LINKS:
            raise
        # The refusal came before any write, so the session still reads.
        blocking = await _blocking_links(session, user, target)
        named = f" Linked to: {blocking}." if blocking else ""
        if await _blocked_by_hidden(session, user, target):
            # Never which, nor how many: only that someone who sees them must remove those links.
            also = "Also linked" if blocking else "Linked"
            named += f" {also} to items you may not see: someone who can see them must remove those links."
        raise AppError(
            code=conversations.PASSAGE_HAS_LINKS,
            message=(
                f"p{number} of {parsed.text} is linked, so it was not deleted: remove its links first "
                f"(specivo_link_passage op='unlink' with this number and the target).{named} Nothing was changed."
            ),
            status_code=409,
        ) from None
    await _audit(session, user, "edit_passage", target, op)
    return answer
