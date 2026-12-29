"""Erasing a person from chats, meetings and the issues their words were copied into, as administrators do it.

What happens inside the conversations is the conversations package's
(``conversations.api.erasure``). Here:

- :func:`preview` stores the request and shows what it would change,
  :func:`confirm` starts it with a typed phrase, :func:`report` tells how far
  it is and what a person still has to look at;
- :func:`run`, the job: one conversation after the other, in batches, each in
  its own transaction. The copies in issues and decisions are replaced
  (:mod:`~specivo.services.erased_copies`) in the same transaction as the
  words they came from, while both are still known. A run that is stopped
  leaves whole batches behind, and the next one goes on;
- the audit rows ``conversation_erasure_previewed``, ``conversation_erasure_requested``
  and ``conversation_erasure_completed``: ids and counts, never a name or a word.

A preview has a fingerprint of everything it found, and the confirmation names
it: when it would erase something else, or another warning came up, nothing
starts and they get a new preview. Only what the person wrote meanwhile in the
chats of the preview goes without one.

A legal hold on any of the conversations refuses the whole erasure. Whoever
may manage the project is told which conversation it is, anybody else only
that there is one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import exists, func, select

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting import (
    STATUS_SCHEDULED,
    TRANSCRIPT_NONE,
    ExternalParticipant,
    Meeting,
    MeetingParticipant,
)
from specivo.models.project import Project
from specivo.models.speech_job import SpeechJob
from specivo.models.user import User
from specivo.schemas.conversation_erasure import (
    ErasureAccountIn,
    ErasureAccountOut,
    ErasureConfirmIn,
    ErasureCopyOut,
    ErasureParticipantOut,
    ErasurePreviewConversation,
    ErasurePreviewOut,
    ErasureReportConversation,
    ErasureReportOut,
    ErasureRequestCreate,
)
from specivo.services import acting_principal, audit_throttle, erased_copies, erased_people
from specivo.services.erased_words import ErasedWords
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = logging.getLogger(__name__)

#: A preview older than this shows too little of what is there now.
PREVIEW_LIFETIME = timedelta(hours=24)
#: Conversations listed in a preview; the counts cover all of them.
LISTED = 500
#: Failed tries in a row before the job gives up.
MAX_ATTEMPTS = 5
MANAGE_PROJECT = "manage_project"
#: The states a request can be confirmed in.
_CONFIRMABLE = ("preview", "failed")
#: The database compares with no larger message number.
_LAST_NUMBER = 2**31 - 1
#: A digest, then the last message seen of each chat, by the chat's id.
_FINGERPRINT = re.compile(r"[0-9a-f]{64}\.(?:[0-9]{1,18}:[0-9]{1,10}(?:,[0-9]{1,18}:[0-9]{1,10})*)?")

_erasure = conversations.erasure
_subjects = conversations.erasure_subject
_audit = SecurityAuditService()
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="erasure-dispatch")


def confirm_phrase(request_id: int) -> str:
    """What has to be typed; not translated, so that it can be written down in a procedure."""
    return f"ERASE {request_id}"


# ---------------------------------------------------------------------------
# Preview and confirmation
# ---------------------------------------------------------------------------


async def preview(
    session: AsyncSession, data: ErasureRequestCreate, admin: User, http_request: Any = None
) -> ErasurePreviewOut:
    """Store the request, and say whom it means and what it would change."""
    return await _preview(session, await store(session, data, admin, http_request))


async def store(
    session: AsyncSession, data: ErasureRequestCreate, admin: User, http_request: Any = None
) -> conversations.ErasureRequest:
    """Store the request as a preview; refused when it names nobody there is, or an account of a user."""
    accounts = await _picked_accounts(session, data.accounts)
    participants = await participants_by_ids(session, set(data.external_participant_ids))
    if len(participants) != len(set(data.external_participant_ids)):
        raise NotFoundError(_("External participant not found"))
    request = await _erasure.open_request(
        session, {a.id for a in accounts}, {p.id for p in participants}, keep_block=data.block, actor=admin
    )
    _erasure.refuse_linked(await _erasure.subject_of(session, request))
    await _log(session, AuditEvent.CONVERSATION_ERASURE_PREVIEWED, request, admin.id, http_request)
    return request


async def shown(session: AsyncSession, request_id: int) -> ErasurePreviewOut:
    """The preview of a request that can be confirmed, made again from what is there now.

    Of one that failed: whom and what it still has to erase.
    """
    request = await _erasure.find_request(session, request_id)
    if request is None or request.status not in _CONFIRMABLE:
        raise _not_found()
    return await _preview(session, request)


async def _look(
    session: AsyncSession, request: conversations.ErasureRequest, seen: Mapping[int, int] | None = None
) -> tuple[Any, Any, list[Any], str]:
    """Whom the request means, what belongs with them and is not picked, what it would touch, and its fingerprint.

    The one place both the preview and the confirmation ask. *seen*: the messages the preview knew of
    (:mod:`specivo.conversations.services.erasure_findings`), to get the fingerprint it would have now.
    """
    subject = await _erasure.subject_of(session, request)
    connected = await _subjects.connected(session, subject)
    listed = await _listed_in(session, subject.participants)
    findings = await conversations.erasure_findings.look(session, subject, listed, seen)
    facts = [
        sorted(account.id for account in subject.accounts),
        sorted(subject.participants),
        sorted(account.id for account in connected.accounts),
        sorted(connected.participants),
        sorted(connected.kept_speakers),
        [one.facts for one in findings],
    ]
    digest = hashlib.sha256(json.dumps(facts).encode()).hexdigest()
    last = ",".join(f"{one.conversation.id}:{one.seen}" for one in findings if one.seen is not None)
    return subject, connected, findings, f"{digest}.{last}"


def _seen_by(fingerprint: str) -> dict[int, int] | None:
    """The last message of each chat the preview with this *fingerprint* saw; None when it is none."""
    if not _FINGERPRINT.fullmatch(fingerprint):
        return None
    pairs = (pair.split(":") for pair in fingerprint.partition(".")[2].split(",") if pair)
    return {int(chat): min(int(number), _LAST_NUMBER) for chat, number in pairs}


async def _is_what_was_shown(session: AsyncSession, request: conversations.ErasureRequest, fingerprint: str) -> bool:
    """Whether the erasure is the one the preview showed, but for what the person wrote in its chats since."""
    seen = _seen_by(fingerprint)
    if seen is None:
        return False
    *_found, now = await _look(session, request, seen)
    return now.partition(".")[0] == fingerprint.partition(".")[0]


async def _preview(session: AsyncSession, request: conversations.ErasureRequest) -> ErasurePreviewOut:
    participants = await participants_by_ids(session, request.subject["external_participants"])
    subject, connected, findings, fingerprint = await _look(session, request)
    _erasure.refuse_linked(subject)
    keys = await _project_keys(session, {one.conversation.project_id for one in findings})
    rows = [
        ErasurePreviewConversation(
            project_key=keys.get(one.conversation.project_id),
            kind=one.conversation.kind,
            number=one.conversation.number,
            passages=one.passages,
            unmapped_speakers=one.unmapped_speakers,
            merged_in=one.merged_in,
            given_away=one.given_away,
            replaced_history=one.replaced_history,
            legal_hold=one.conversation.legal_hold,
        )
        for one in findings
    ]
    return ErasurePreviewOut(
        id=request.id,
        status=cast("Any", request.status),
        fingerprint=fingerprint,
        expires_at=request.created_at + PREVIEW_LIFETIME,
        confirm_phrase=confirm_phrase(request.id),
        block=request.keep_block,
        accounts=[_account_out(account) for account in subject.accounts],
        external_participants=participants,
        conversation_count=len(rows),
        passage_count=sum(row.passages for row in rows),
        conversations=rows[:LISTED],
        connected_accounts=[_account_out(account) for account in connected.accounts],
        connected_participants=await participants_by_ids(session, connected.participants),
        kept_speakers=len(connected.kept_speakers),
    )


async def _picked_accounts(
    session: AsyncSession, picked: Iterable[ErasureAccountIn]
) -> list[conversations.ChatIdentity]:
    keys = list(dict.fromkeys((one.source_id, one.external_user_id) for one in picked))
    found = [account for account in await _erasure.find_accounts(session, keys) if account is not None]
    if len(found) != len(keys):
        raise NotFoundError(_("Account not found"))
    return found


def _account_out(account: conversations.ChatIdentity) -> ErasureAccountOut:
    return ErasureAccountOut(
        source_id=account.source_id,
        external_user_id=account.external_user_id,
        display_name=account.display_name,
        username=account.username,
        do_not_record=account.do_not_record,
    )


async def participants_by_ids(session: AsyncSession, ids: Collection[int]) -> list[ErasureParticipantOut]:
    """The external participants with these ids, each with its project. For administrators: not a read check."""
    if not ids:
        return []
    rows = await session.execute(
        select(ExternalParticipant.id, Project.key, ExternalParticipant.name)
        .join(Project, Project.id == ExternalParticipant.project_id)
        .where(id_in(ExternalParticipant.id, ids))
        .order_by(ExternalParticipant.id)
    )
    return [ErasureParticipantOut(id=pid, project_key=key, name=name) for pid, key, name in rows.tuples()]


async def _listed_in(session: AsyncSession, participants: Collection[int]) -> set[int]:
    """The conversations of the meetings that name one of *participants* as an attendee, speaking or not."""
    found = await session.scalars(
        select(Meeting.conversation_id)
        .join(MeetingParticipant, MeetingParticipant.meeting_id == Meeting.id)
        .where(id_in(MeetingParticipant.external_participant_id, participants))
    )
    return set(found)


async def _project_keys(session: AsyncSession, ids: Collection[int]) -> dict[int, str]:
    rows = await session.execute(select(Project.id, Project.key).where(id_in(Project.id, ids)))
    return dict(rows.tuples().all())


async def confirm(
    session: AsyncSession, request_id: int, answer: ErasureConfirmIn, admin: User, http_request: Any = None
) -> ErasureReportOut:
    """Start the erasure; also one that failed. It cannot be undone or stopped.

    409 ``preview_changed`` with a new preview in the details when it would erase something else than the
    preview named by *answer* showed.
    """
    request = await _erasure.locked_request(session, request_id)
    if request is None:
        raise _not_found()
    if request.status not in _CONFIRMABLE:
        raise AppError(code="erasure_started", message=_("This erasure was confirmed already"), status_code=409)
    if answer.phrase.strip() != confirm_phrase(request_id):
        raise AppError(
            code="wrong_phrase",
            message=_("Type the phrase of the preview exactly as shown"),
            status_code=422,
            field="phrase",
        )
    if request.status == "preview" and request.created_at + PREVIEW_LIFETIME < datetime.now(UTC):
        raise AppError(code="preview_expired", message=_("Ask for a new preview first"), status_code=409)
    listed = await _listed_in(session, request.subject["external_participants"])
    try:
        held = await _start(session, request, answer.fingerprint, admin, listed)
    except NotFoundError, PermissionDeniedError:
        await audit_throttle.write(
            session,
            f"{AuditEvent.ACCESS_DENIED}:erasure_confirm:{admin.id}:{request_id}",
            AuditEvent.ACCESS_DENIED,
            user_id=admin.id,
            permission=acting_principal.ADMIN_PERMISSION,
            resource_type="erasure_request",
            resource_id=request_id,
            details={"action": "confirm"},
        )
        raise
    if held:
        raise await _on_hold(session, held, admin)
    await _log(session, AuditEvent.CONVERSATION_ERASURE_REQUESTED, request, admin.id, http_request)
    _pending.append(session, request.id)
    return await _report(session, request)


class _PreviewChangedError(Exception):
    """Undoes the start of an erasure that is not the one that was shown."""


async def _start(
    session: AsyncSession,
    request: conversations.ErasureRequest,
    fingerprint: str,
    admin: User,
    listed: Collection[int],
) -> list[conversations.Conversation]:
    """Start it if it is what the preview showed (409 with a new one); returns the holds that keep it from starting.

    Compared once the conversations are locked: nothing comes in between.
    """
    try:
        async with session.begin_nested():
            held = await _erasure.confirm(session, request, admin, listed)
            if not held and not await _is_what_was_shown(session, request, fingerprint):
                raise _PreviewChangedError
            return held
    except _PreviewChangedError:
        await session.refresh(request)
    fresh = await _preview(session, request)
    raise AppError(
        code="preview_changed",
        message=_("What would be erased has changed since you looked. Read it again, then confirm."),
        status_code=409,
        details={"preview": fresh.model_dump(mode="json")},
    )


async def _on_hold(session: AsyncSession, held: Collection[conversations.Conversation], admin: User) -> AppError:
    keys = await _project_keys(session, {chat.project_id for chat in held})
    allowed = {pid for pid in keys if await conversations.may_write(session, admin, pid, MANAGE_PROJECT)}
    named = [
        {"project_key": keys[chat.project_id], "kind": chat.kind, "number": chat.number}
        for chat in held
        if chat.project_id in allowed
    ]
    return AppError(
        code="conversation_on_hold",
        message=_("A legal hold keeps data of this person. Nothing was erased; clear the hold first."),
        status_code=409,
        details={"held": named[:LISTED], "total": len(held)},
    )


def _not_found() -> NotFoundError:
    return NotFoundError(_("Erasure request not found"))


async def _log(
    session: AsyncSession,
    event: AuditEvent,
    request: conversations.ErasureRequest,
    user_id: int | None,
    http_request: Any = None,
) -> None:
    details: dict[str, Any] = {
        "accounts": len(request.subject["accounts"]),
        "external_participant_ids": request.subject["external_participants"],
        "block": request.keep_block,
        "status": request.status,
        "counts": request.counts,
    }
    if user_id is None:
        details |= {"error": request.error, "confirmed_by_id": request.confirmed_by_id, "autonomous": True}
    await _audit.log_event(
        session,
        event,
        user_id=user_id,
        resource_type="erasure_request",
        resource_id=request.id,
        details=details,
        request=http_request,
    )


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


async def report(session: AsyncSession, request_id: int) -> ErasureReportOut:
    request = await _erasure.find_request(session, request_id)
    if request is None:
        raise _not_found()
    return await _report(session, request)


async def _report(session: AsyncSession, request: conversations.ErasureRequest) -> ErasureReportOut:
    parts = await _erasure.parts_of(session, request.id)
    keys = await _project_keys(session, {chat.project_id for _part, chat in parts})
    refs = await _refs(session, {item for part, _chat in parts for item in part.items})
    recorded = await _with_recording(session, {chat.id for _part, chat in parts})
    return ErasureReportOut(
        id=request.id,
        status=cast("Any", request.status),
        error=request.error,
        block=request.keep_block,
        created_at=request.created_at,
        confirmed_at=request.confirmed_at,
        finished_at=request.finished_at,
        counts=request.counts,
        conversations=[
            ErasureReportConversation(
                project_key=keys.get(chat.project_id),
                kind=chat.kind,
                number=chat.number,
                finished=part.finished_at is not None,
                counts=part.counts,
                copies=[_copy_out(item, outcome, refs) for item, outcome in sorted(part.items.items())],
                merged_into=part.merged_numbers,
                given_away=part.given_away,
                has_recording=chat.id in recorded,
            )
            for part, chat in parts
        ],
    )


def _copy_out(item: str, outcome: str, refs: dict[str, str]) -> ErasureCopyOut:
    kind, _colon, item_id = item.partition(":")
    return ErasureCopyOut(kind=cast("Any", kind), id=int(item_id), ref=refs.get(item), outcome=cast("Any", outcome))


async def _refs(session: AsyncSession, items: Collection[str]) -> dict[str, str]:
    """The refs of the items that still exist; no titles, which may hold the words."""
    ids: dict[str, list[int]] = {}
    for item in items:
        kind, _colon, item_id = item.partition(":")
        ids.setdefault(kind, []).append(int(item_id))
    issues = await session.execute(
        select(Issue.id, Issue.project_key, Issue.sequence_number).where(id_in(Issue.id, ids.get("issue", [])))
    )
    refs = {f"issue:{iid}": f"{key}-{number}" for iid, key, number in issues.tuples()}
    for kind, model in (("decision", Decision), ("meeting", Meeting)):
        rows = await session.execute(
            select(model.id, Project.key, model.number)
            .join(Project, Project.id == model.project_id)
            .where(id_in(model.id, ids.get(kind, [])))
        )
        refs |= {f"{kind}:{iid}": f"{kind}:{key}/{number}" for iid, key, number in rows.tuples()}
    return refs


async def _with_recording(session: AsyncSession, conversation_ids: Collection[int]) -> set[int]:
    found = await session.scalars(
        select(Meeting.conversation_id).where(
            id_in(Meeting.conversation_id, conversation_ids),
            Meeting.media_attachment_id.is_not(None)
            | Meeting.media_original_attachment_id.is_not(None)
            | Meeting.media_url.is_not(None),
        )
    )
    return set(found)


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


async def run(session: AsyncSession, should_stop: Callable[[], bool] = lambda: False) -> int:
    """Work on the confirmed requests until they are done or *should_stop*; how many ended."""
    waiting = await _erasure.running(session)
    await session.commit()
    ended = 0
    for request_id in waiting:
        try:
            while not should_stop() and await _begin(session, request_id) and await _step(session, request_id):
                await session.commit()
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - one request must not keep the others from running
            await session.rollback()
            error = type(getattr(exc, "orig", None) or exc).__name__
            logger.warning("Erasure request %d could not go on: %s", request_id, error)
            await _note_failure(session, request_id, error)
            await session.commit()
        request = await _erasure.find_request(session, request_id)
        ended += request is not None and request.status != "running"
        await session.commit()
    return ended


async def _begin(session: AsyncSession, request_id: int) -> bool:
    """Count the try before it is made: a worker that is killed in the middle cannot count it afterwards."""
    request = await _erasure.locked_request(session, request_id)
    if request is None or request.status != "running":
        return False
    if request.attempts >= MAX_ATTEMPTS:
        await _give_up(session, request, "interrupted")
        return False
    request.attempts += 1
    await session.commit()
    return True


async def _step(session: AsyncSession, request_id: int) -> bool:
    """One transaction's work; False when the request needs no more. The caller commits."""
    request = await _erasure.locked_request(session, request_id)
    if request is None or request.status != "running":
        return False
    request.attempts = 0  # rolled back with the step when it fails
    actor = await session.get(User, request.confirmed_by_id) if request.confirmed_by_id is not None else None
    if actor is None:
        await _give_up(session, request, "confirmed_by_deleted_user")
        return False
    conversation_id = await _erasure.next_part(session, request_id)
    if conversation_id is None:
        return await _finish(session, request)
    part = await _erasure.lock_part(session, request, conversation_id)
    if part is None:  # deleted meanwhile, and its row with it
        return True
    numbers = await _erasure.next_numbers(session, part)
    if numbers:
        words = ErasedWords(await _erasure.words(session, part, numbers))
        items = await erased_copies.replace(session, part.conversation, numbers, words)
        purged = await _erasure.purged_before(session, part, numbers)
        _note(part.row, {**items, **await erased_copies.left_over(session, part.conversation, purged, ())})
        await _erasure.erase(session, part, numbers, actor)
    else:
        await _note_left_over(session, part)
        await _erasure.close_part(session, part, actor)
    return True


async def _note_left_over(session: AsyncSession, part: Any) -> None:
    """List what may repeat words of theirs that were not found, or that nobody knows any more."""
    said = await _erasure.said(session, part)
    named = await erased_copies.named_numbers(session, part.conversation)
    gone = named - await _erasure.existing(session, part, named)
    unknown = await erased_copies.left_over(
        session, part.conversation, await _erasure.deleted_before(session, part), gone
    )
    others = await erased_copies.left_over(session, part.conversation, said, ())
    own = await erased_copies.with_own_text(session, part.conversation)
    part.row.items = {**others, **own, **part.row.items, **unknown}
    if await _still_to_come(session, part.conversation) and await _erasure.is_untouched(session, part):
        part.row.withholds = False


async def _still_to_come(session: AsyncSession, conversation: conversations.Conversation) -> bool:
    """Whether this is a meeting nobody can have spoken in yet, asked under its lock.

    What only lists the person and was held is not enough: its recording or
    transcript may turn up later. This one is recorded and transcribed as any other.
    """
    found = await session.scalar(
        select(Meeting.id).where(
            Meeting.conversation_id == conversation.id,
            Meeting.status == STATUS_SCHEDULED,
            Meeting.starts_at > func.now(),
            Meeting.transcript_status == TRANSCRIPT_NONE,
            Meeting.media_attachment_id.is_(None),
            Meeting.media_original_attachment_id.is_(None),
            Meeting.media_url.is_(None),
            Meeting.media_deleted_at.is_(None),
            ~exists().where(SpeechJob.meeting_id == Meeting.id),
        )
    )
    return found is not None


def _note(row: conversations.ErasureConversation, items: erased_copies.Items) -> None:
    """An item stays ``check`` once a batch was not sure of it, whatever another one found."""
    doubtful = {item for item, outcome in row.items.items() if outcome == erased_copies.CHECK}
    row.items = {**row.items, **{item: outcome for item, outcome in items.items() if item not in doubtful}}


async def _finish(session: AsyncSession, request: conversations.ErasureRequest) -> bool:
    """The person themselves, once nothing they said is left; whether there is more to do."""
    participants = request.subject["external_participants"]
    held = await _erasure.finish(session, request, await _listed_in(session, participants))
    if held:
        await _give_up(session, request, "conversation_on_hold")
        return False
    if request.status == "running":  # the person turned up in another conversation meanwhile
        return True
    people = await erased_people.forget(session, participants)
    request.counts = {**request.counts, "external_participants": people}
    await _log(session, AuditEvent.CONVERSATION_ERASURE_COMPLETED, request, None)
    return False


async def _give_up(session: AsyncSession, request: conversations.ErasureRequest, error: str) -> None:
    await _erasure.fail(session, request, error)
    await _log(session, AuditEvent.CONVERSATION_ERASURE_COMPLETED, request, None)


async def _note_failure(session: AsyncSession, request_id: int, error: str) -> None:
    request = await _erasure.locked_request(session, request_id)
    if request is None or request.status != "running":
        return
    request.error = error[:100]
    if request.attempts >= MAX_ATTEMPTS:
        await _give_up(session, request, error)


def _dispatch() -> None:
    from specivo.tasks.conversations import run_conversation_erasures

    try:
        run_conversation_erasures.apply_async(retry=False)
    except Exception as exc:  # noqa: BLE001 - the periodic run takes it up within minutes
        logger.warning("Could not queue the erasure job: %s", type(exc).__name__)


def _queue_committed(_request_ids: list[int]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(_dispatch)


_pending: AfterCommitQueue[int] = AfterCommitQueue("conversation_erasures", _queue_committed)
