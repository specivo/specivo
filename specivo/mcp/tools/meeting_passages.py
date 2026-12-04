"""MCP tools of the ``meetings`` toolset for passages: correct them, and connect them to the tracker.

``specivo_edit_passage`` edits, splits, merges and deletes a passage through
the transcript review service (``conversations.TranscriptReviewService``);
``specivo_link_passage`` links a passage to an issue or a page, removes such
links, and creates an issue from a passage (``PassageLinkService``). Both find
the meeting as every meetings route does (``meeting_common.open_meeting``):
"not found" for a meeting the caller, or the person an agent acts for, may
not open, and a held ``on_behalf_of_refused`` row when only that person hid
it; then the services check everything again under the meeting's lock
(the not-yet-recorded outcome ops run the agent guard here, see below).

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

Decisions and action items (``op="decision"``, ``op="action_item"``) are not
recorded by meetings yet: those ops check access, then answer that they are
not available. Since no service runs for them yet, the agent guard
(``meeting_access.guard``) and the passage check run in the tool. The part
that adds them registers a handler with :func:`register_outcome`, which
gets the same checks first.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.transcript import PassageOut
from specivo.conversations.schemas.transcript_review import (
    PassageEditIn,
    PassageMergeIn,
    PassageSplitIn,
    TranscriptChangeOut,
)
from specivo.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.mcp.tools._common import MeetingRef, _log_tool, _one_line
from specivo.mcp.tools.meeting_common import content_block, open_meeting, passage_line, validated
from specivo.models.lookups import Tracker
from specivo.models.meeting import TRANSCRIPT_VERIFIED, Meeting
from specivo.models.passage_link import LINK_TYPES
from specivo.models.user import User
from specivo.schemas.passage_link import PassageIssueCreate, PassageLinkCreate, PassageLinkOut
from specivo.services import meeting_participants, passage_link_guards, passage_link_reads
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.meeting_service import principal_details
from specivo.services.passage_link_service import CODE_LINK_EXISTS, PassageLinkService
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent

_review = conversations.TranscriptReviewService()
_transcripts = conversations.TranscriptService()
_links = PassageLinkService()

EDIT_OPS: tuple[str, ...] = ("edit", "split", "merge", "delete")
LINK_OPS: tuple[str, ...] = ("link", "unlink", "create_issue", "decision", "action_item")
#: The ops whose records meetings do not keep yet; a handler registered for one takes over.
OUTCOME_OPS: tuple[str, ...] = ("decision", "action_item")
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
class PassageLinkIn:
    """The arguments of ``specivo_link_passage`` past the ref, number and op."""

    end_number: int | None = None
    target_ref: str | None = None
    link_type: str | None = None
    subject: str | None = None
    tracker: str | None = None
    assignee: str | None = None
    description: str | None = None
    project_key: str | None = None
    copy_quote: bool | None = None
    due_date: str | None = None
    title: str | None = None
    statement: str | None = None
    span_start: int | None = None
    span_end: int | None = None


@dataclass(frozen=True, slots=True)
class _Target:
    """The meeting an op works on, as found for the caller."""

    ref: MeetingRef
    project_id: int
    meeting: Meeting
    number: int


#: Records a decision or an action item from a passage and returns the tool's answer (``register_outcome``).
#: It runs after the agent guard, the passage check and ``recheck_under_lock``; it validates its own
#: fields and stamps its rows' provenance (``provenance.stamp(actor)``), as every passage write does.
OutcomeHandler = Callable[[AsyncSession, User, Meeting, int, PassageLinkIn], Awaitable[str]]
_outcomes: dict[str, OutcomeHandler] = {}


def register_outcome(op: str, handler: OutcomeHandler) -> None:
    """Let *handler* record ``op`` (``decision`` or ``action_item``) once meetings keep such records."""
    if op not in OUTCOME_OPS:
        raise ValueError(f"Unknown outcome op {op!r}")
    _outcomes[op] = handler


def unregister_outcome(op: str) -> None:
    """Remove the handler of *op* (tests)."""
    _outcomes.pop(op, None)


def _check_op(op: str, ops: tuple[str, ...]) -> None:
    if op not in ops:
        raise ValidationError(
            message=f"Invalid op '{_one_line(op)[:40]}'. Must be one of: {', '.join(ops)}", field="op"
        )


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
            *content_block(passage_line(p) for p in out.passages),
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
    links, _total = await passage_link_reads.links_for_reader(session, target.meeting, user)
    held = [link for link in links if link.id in blocking]
    shown = [
        f"{link.target_ref} (p{link.passage_number}" + (f"-p{link.end_number})" if link.end_number else ")")
        for link in held[:BLOCKING_LINKS_SHOWN]
    ]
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


# ---------------------------------------------------------------------------
# Link, unlink, create an issue, outcomes
# ---------------------------------------------------------------------------


def _link_line(out: PassageLinkOut) -> str:
    """``Link #12: p3-p5 -> ACME-41 "Subject" (discussed)``."""
    passages = f"p{out.passage_number}" + (f"-p{out.end_number}" if out.end_number else "")
    return f'Link #{out.id}: {passages} -> {out.target_ref} "{_one_line(out.target_title)}" ({out.link_type})'


async def _link_out(session: AsyncSession, link: Any, user: User) -> PassageLinkOut:
    out = await passage_link_reads.link_out(session, link, user)
    if out is None:
        # Only for an issue created by someone who may add issues but not see it: refused, rolled back.
        raise PermissionDeniedError("You could not see the item this link would point at")
    return out


def _target_ref(data: PassageLinkIn, op: str) -> str:
    value = (data.target_ref or "").strip()
    if not value:
        raise ValidationError(
            message=f"op='{op}' needs target_ref: an issue key (ACME-41) or a page (wiki:ACME/slug)", field="target_ref"
        )
    return value


async def _tracker_id(session: AsyncSession, tracker: str | None) -> int:
    """The tracker *tracker* names, by id or by name (ignoring case)."""
    value = (tracker or "").strip()
    if not value:
        raise ValidationError(
            message="op='create_issue' needs tracker: a name or id from specivo_list_lookups", field="tracker"
        )
    if value.isascii() and value.isdecimal():
        return int(value)
    ids = list(await session.scalars(select(Tracker.id).where(func.lower(Tracker.name) == value.lower())))
    if len(ids) != 1:
        raise ValidationError(
            message=f"Unknown tracker '{_one_line(value)[:40]}'; see specivo_list_lookups", field="tracker"
        )
    return int(ids[0])


async def _assignee_id(session: AsyncSession, user: User, assignee: str | None) -> int | None:
    """The user *assignee* names, by login (one the caller may name) or by id; None for none."""
    value = (assignee or "").strip()
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            # An id is held to the rule of a login: an active user the caller, and an agent's person, may list.
            found = {int(value)}
            for viewer in await meeting_participants.viewers(session, user):
                found = await meeting_participants.usable_users(session, viewer, found)
            if not found:
                raise ValidationError(message="unknown", field="assignee")
            return found.pop()
        return (await meeting_participants.user_ids_by_login(session, user, [value]))[0]
    except ValidationError:
        raise ValidationError(
            message=f"Unknown user '{_one_line(value)[:40]}' for assignee", field="assignee"
        ) from None


async def _link(session: AsyncSession, user: User, target: _Target, data: PassageLinkIn) -> tuple[str, str]:
    to = _target_ref(data, "link")
    body = validated(
        PassageLinkCreate,
        {
            "target": to,
            "link_type": data.link_type or "discussed",
            "end_number": data.end_number,
            "span_start": data.span_start,
            "span_end": data.span_end,
        },
    )
    try:
        link = await _links.link(session, target.meeting, target.number, body, user)
    except AppError as exc:
        if exc.code != CODE_LINK_EXISTS:
            raise
        already = f"p{target.number} of {target.ref.text} is already linked to {_one_line(to)[:80]} ({body.link_type})"
        return "already_linked", f"{already}; nothing was changed."
    out = await _link_out(session, link, user)
    return "linked", f"Linked p{target.number} of {target.ref.text}.\n{_link_line(out)}"


async def _unlink(session: AsyncSession, user: User, target: _Target, data: PassageLinkIn) -> tuple[str, str]:
    to = _target_ref(data, "unlink")
    if data.link_type is not None and data.link_type not in LINK_TYPES:
        raise ValidationError(message=f"link_type must be one of: {', '.join(LINK_TYPES)}", field="link_type")
    removed = await _links.unlink_target(session, target.meeting, target.number, to, user, data.link_type)
    where = f"p{target.number} of {target.ref.text}"
    if not removed:
        return "not_linked", f"{where} was not linked to {_one_line(to)[:80]}; nothing was changed."
    return "unlinked", f"Removed {removed} link{'s' if removed != 1 else ''} of {where} to {_one_line(to)[:80]}."


async def _create_issue(session: AsyncSession, user: User, target: _Target, data: PassageLinkIn) -> tuple[str, str]:
    subject = (data.subject or "").strip()
    if not subject:
        raise ValidationError(message="op='create_issue' needs subject", field="subject")
    fields: dict[str, Any] = {
        "subject": subject,
        "tracker_id": await _tracker_id(session, data.tracker),
        "assigned_to_id": await _assignee_id(session, user, data.assignee),
        "project_key": (data.project_key or "").strip() or None,
        "description": data.description or None,
        "end_number": data.end_number,
        "copy_quote": data.copy_quote,
    }
    body = validated(PassageIssueCreate, fields)
    issue, link, copied = await _links.create_issue(session, target.meeting, target.number, body, user)
    out = await _link_out(session, link, user)
    quote = (
        "the quote was copied into the description"
        if copied
        else "the quote was not copied (copy_quote=true copies it)"
    )
    head = f"Created {issue.display_key} from p{target.number} of {target.ref.text}: {quote}."
    return f"created:{issue.display_key}", f"{head}\n{_link_line(out)}"


async def _outcome(session: AsyncSession, user: User, target: _Target, op: str, data: PassageLinkIn) -> tuple[str, str]:
    # No service runs yet, so the "on behalf of" guard and the passage check run here.
    await guard(session, user, Permission.MANAGE_MEETINGS, target.project_id, meeting=target.meeting)
    found = await conversations.passage_by_number(
        session, target.meeting.conversation_id, conversations.KIND_MEETING, target.number
    )
    if found is None:
        raise _passage_missing(target)
    handler = _outcomes.get(op)
    if handler is not None:
        # A handler writes: the meeting's row lock, and the actor's and the person's sight again under it.
        await recheck_under_lock(session, user, Permission.MANAGE_MEETINGS, target.meeting)
        return "recorded", await handler(session, user, target.meeting, target.number, data)
    kind = "decisions" if op == "decision" else "action items"
    return "not_available", (
        f"Meetings do not record {kind} yet, so nothing was stored. Link the passage to an issue "
        "(op='link') or create one from it (op='create_issue') instead."
    )


def _refuse_offsets_outside_link(op: str, data: PassageLinkIn) -> None:
    """span_start and span_end place a link's words: refused for the other ops rather than ignored."""
    for field in ("span_start", "span_end"):
        if op != "link" and getattr(data, field) is not None:
            raise ValidationError(message=f"{field} applies only to op='link'", field=field)


async def _link_passage(
    session: AsyncSession, user: User, ref: str, number: int, op: str, data: PassageLinkIn | None = None
) -> str:
    """Link, unlink, create an issue, or record an outcome from passage *number*; see ``specivo_link_passage``."""
    _check_op(op, LINK_OPS)
    data = data or PassageLinkIn()
    _refuse_offsets_outside_link(op, data)
    if op == "create_issue":
        # Creating an issue needs only to open the meeting (and add_issues where the issue goes), as on REST.
        parsed, project, meeting = await open_meeting(session, user, ref, audit_reads=True)
    else:
        parsed, project, meeting = await open_meeting(session, user, ref, Permission.MANAGE_MEETINGS)
    target = _Target(parsed, project.id, meeting, number)
    if op == "link":
        outcome, answer = await _link(session, user, target, data)
    elif op == "unlink":
        outcome, answer = await _unlink(session, user, target, data)
    elif op == "create_issue":
        outcome, answer = await _create_issue(session, user, target, data)
    else:
        outcome, answer = await _outcome(session, user, target, op, data)
    outcome, _sep, created = outcome.partition(":")
    extra: dict[str, Any] = {"outcome": outcome, **({"created": created} if created else {})}
    if data.target_ref and op in ("link", "unlink"):
        extra["target_ref"] = _one_line(data.target_ref.strip())[:300]
    await _audit(session, user, "link_passage", target, op, **extra)
    return answer
