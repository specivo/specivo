"""MCP tool of the ``meetings`` toolset that connects a meeting's passages to the tracker (``specivo_link_passage``).

Every op but ``unlink`` names a **selection** of the meeting's passages:
``parts`` (``[{"from": 12, "to": 15}, {"from": 31, "end_offset": 40}]``,
sorted by time and merged where they overlap or touch), an ``excerpt_id`` of
the meeting, or ``number`` as a shorthand for that one passage. ``unlink``
names a passage ``number`` and removes the links to the target whose
excerpts take it in.

- ``link`` links the selection to an issue or a page; ``create_issue`` makes
  an issue from it (``PassageLinkService``).
- ``decision`` records a decision of the meeting's project decided there
  (``PassageLinkService.mark_decision``).
- ``action_item`` records an action item of the meeting, from the
  selection, or of the whole meeting without one
  (``MeetingActionItemService``).

The tool finds the meeting as every meetings route does
(``meeting_common.open_meeting``); the services check the permissions, the
"on behalf of" guard and the meeting's lock again. Every write stamps who
made it and for whom.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, PermissionDeniedError, ValidationError
from specivo.mcp.tools.meeting_common import open_meeting, validated
from specivo.mcp.tools.meeting_passages import _audit, _check_op, _passage_missing, _Target
from specivo.mcp.untrusted import one_line
from specivo.models.lookups import Tracker
from specivo.models.passage_link import LINK_TYPES
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.decision import PassageDecisionCreate
from specivo.schemas.excerpt import parts_text
from specivo.schemas.meeting_action_item import ActionItemCreate
from specivo.schemas.passage_link import PassageIssueCreate, PassageLinkCreate, PassageLinkOut
from specivo.services import meeting_participants, nameable_users, passage_link_reads
from specivo.services.entity_link_types import decision_ref
from specivo.services.meeting_action_item_reads import items_out
from specivo.services.meeting_action_item_service import MeetingActionItemService
from specivo.services.passage_link_service import (
    CODE_LINK_EXISTS,
    MEETING_HAS_REDACTIONS,
    NOT_REQUESTED,
    CreatedIssue,
    PassageLinkService,
)
from specivo.services.permission_service import Permission

_links = PassageLinkService()
_items = MeetingActionItemService()

LINK_OPS: tuple[str, ...] = ("link", "unlink", "create_issue", "decision", "action_item")


@dataclass(frozen=True, slots=True)
class PassageLinkIn:
    """The arguments of ``specivo_link_passage`` past the ref, op and selection."""

    other_ref: str | None = None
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
    text: str | None = None


@dataclass(frozen=True, slots=True)
class Selection:
    """Which passages an op names: ``number`` (one passage), ``parts``, or ``excerpt_id``."""

    number: int | None = None
    parts: list[dict[str, Any]] | None = None
    excerpt_id: int | None = None

    def given(self) -> int:
        return (self.number is not None) + (self.parts is not None) + (self.excerpt_id is not None)

    def body(self) -> dict[str, Any]:
        """The selection as the schemas take it (``excerpt_id`` or ``parts``), {} for none."""
        if self.excerpt_id is not None:
            return {"excerpt_id": self.excerpt_id}
        if self.parts is not None:
            return {"parts": self.parts}
        if self.number is not None:
            return {"parts": [{"from": self.number}]}
        return {}


def _selection_of(op: str, sel: Selection) -> None:
    """Refuse a selection the op cannot take: one of number, parts, excerpt_id (unlink: number only)."""
    if op == "unlink":
        if sel.number is None or sel.parts is not None or sel.excerpt_id is not None:
            raise ValidationError(
                message="op='unlink' takes number (a passage), not parts or excerpt_id", field="number"
            )
        return
    if sel.given() > 1:
        raise ValidationError(message="Give one of number, parts or excerpt_id", field="parts")
    if sel.given() == 0 and op != "action_item":
        raise ValidationError(message=f"op='{op}' needs number, parts or excerpt_id", field="parts")


def _selection_text(target: _Target, sel: Selection) -> str:
    """How the answer names the selection as given: ``p1 of meeting:ACME/4``, its parts, or its excerpt."""
    if sel.excerpt_id is not None:
        return f"Excerpt {sel.excerpt_id} of {target.ref.text}"
    parts = sel.body().get("parts") or []
    named = ", ".join(f"p{p['from']}" + (f"-p{p['to']}" if p.get("to") else "") for p in parts)
    return f"{named} of {target.ref.text}"


def _where(target: _Target, out_parts: str | None) -> str:
    return f"{out_parts} of {target.ref.text}" if out_parts else target.ref.text


def _link_line(out: PassageLinkOut) -> str:
    """``Link #12 (excerpt 7): p3-p5, p9 -> ACME-41 "Subject" (discussed)``."""
    return (
        f"Link #{out.id} (excerpt {out.excerpt_id}): {parts_text(out.parts)} -> {out.target_ref} "
        f'"{one_line(out.target_title)}" ({out.link_type})'
    )


async def _link_out(session: AsyncSession, link: Any, user: User) -> PassageLinkOut:
    out = await passage_link_reads.link_out(session, link, user)
    if out is None:
        # Only for an issue created by someone who may add issues but not see it: refused, rolled back.
        raise PermissionDeniedError("You could not see the item this link would point at")
    return out


def _other_ref(data: PassageLinkIn, op: str) -> str:
    value = (data.other_ref or "").strip()
    if not value:
        raise ValidationError(
            message=f"op='{op}' needs other_ref: an issue key (ACME-41) or a page (wiki:ACME/slug)", field="other_ref"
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
            message=f"Unknown tracker '{one_line(value)[:40]}'; see specivo_list_lookups", field="tracker"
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
            found = await nameable_users.usable_by_viewers(session, user, {int(value)})
            if not found:
                raise ValidationError(message="unknown", field="assignee")
            return found.pop()
        return (await meeting_participants.user_ids_by_login(session, user, [value]))[0]
    except ValidationError:
        raise ValidationError(message=f"Unknown user '{one_line(value)[:40]}' for assignee", field="assignee") from None


async def _link(
    session: AsyncSession, user: User, target: _Target, sel: Selection, data: PassageLinkIn
) -> tuple[str, str]:
    to = _other_ref(data, "link")
    body = validated(PassageLinkCreate, {"target": to, "link_type": data.link_type or "discussed", **sel.body()})
    try:
        link = await _links.link(session, target.meeting, body, user)
    except AppError as exc:
        if exc.code != CODE_LINK_EXISTS:
            raise
        already = f"{_selection_text(target, sel)} is already linked to {one_line(to)[:80]} ({body.link_type})"
        return "already_linked", f"{already}; nothing was changed."
    out = await _link_out(session, link, user)
    return "linked", f"Linked {_where(target, parts_text(out.parts))}.\n{_link_line(out)}"


async def _unlink(
    session: AsyncSession, user: User, target: _Target, sel: Selection, data: PassageLinkIn
) -> tuple[str, str]:
    to = _other_ref(data, "unlink")
    if data.link_type is not None and data.link_type not in LINK_TYPES:
        raise ValidationError(message=f"link_type must be one of: {', '.join(LINK_TYPES)}", field="link_type")
    number = int(sel.number or 0)
    removed = await _links.unlink_target(session, target.meeting, number, to, user, data.link_type)
    where = f"p{number} of {target.ref.text}"
    if not removed:
        return "not_linked", f"{where} was not linked to {one_line(to)[:80]}; nothing was changed."
    return "unlinked", f"Removed {removed} link{'s' if removed != 1 else ''} of {where} to {one_line(to)[:80]}."


async def _create_issue(
    session: AsyncSession, user: User, target: _Target, sel: Selection, data: PassageLinkIn
) -> tuple[str, str]:
    subject = (data.subject or "").strip()
    if not subject:
        raise ValidationError(message="op='create_issue' needs subject", field="subject")
    fields: dict[str, Any] = {
        "subject": subject,
        "tracker_id": await _tracker_id(session, data.tracker),
        "assigned_to_id": await _assignee_id(session, user, data.assignee),
        "project_key": (data.project_key or "").strip() or None,
        "description": data.description or None,
        "copy_quote": data.copy_quote,
        **sel.body(),
    }
    body = validated(PassageIssueCreate, fields)
    made = await _links.create_issue(session, target.meeting, body, user)
    issue = made.issue
    out = await _link_out(session, made.link, user)
    head = f"Created {issue.display_key} from {_where(target, parts_text(out.parts))}: {_copy_text(made)}."
    return f"created:{issue.display_key}", f"{head}\n{_link_line(out)}"


def _copy_text(made: CreatedIssue) -> str:
    """What the answer says of the quote: copied, or not and why."""
    if made.copied:
        return "the quote was copied into the description"
    if made.not_copied_reason == MEETING_HAS_REDACTIONS:
        return (
            "the quote was not copied, only the link to the passages: the meeting has redactions, "
            "so its words are never copied into issues"
        )
    if made.not_copied_reason == NOT_REQUESTED:
        return "the quote was not copied (copy_quote=true copies it)"
    return "the quote was not copied: the selection has no words left to copy"


async def _decision(
    session: AsyncSession, user: User, target: _Target, sel: Selection, data: PassageLinkIn
) -> tuple[str, str]:
    title, statement = (data.title or "").strip(), (data.statement or "").strip()
    if not title or not statement:
        raise ValidationError(
            message="op='decision' needs title and statement", field="title" if not title else "statement"
        )
    body = validated(PassageDecisionCreate, {"title": title, "statement": statement, **sel.body()})
    decision = await _links.mark_decision(session, target.meeting, body, user)
    key = await session.scalar(select(Project.key).where(Project.id == decision.project_id))
    ref = decision_ref(str(key), decision.number)
    return (
        f"created:{ref}",
        f'Recorded {ref} "{one_line(decision.title)}", decided in {target.ref.text} '
        f"(excerpt {decision.source_excerpt_id}).",
    )


async def _action_item(
    session: AsyncSession, user: User, target: _Target, sel: Selection, data: PassageLinkIn
) -> tuple[str, str]:
    text = (data.text or "").strip()
    if not text:
        raise ValidationError(message="op='action_item' needs text", field="text")
    fields: dict[str, Any] = {
        "text": text,
        "assignee_id": await _assignee_id(session, user, data.assignee),
        "due_date": (data.due_date or "").strip() or None,
        **sel.body(),
    }
    item = await _items.create(session, target.meeting, validated(ActionItemCreate, fields), user)
    out = (await items_out(session, user, [item]))[0]
    source = f"from {parts_text(out.parts)}" if out.parts else "for the whole meeting"
    return "recorded", f"Added action item #{out.id} of {target.ref.text}, {source}: {one_line(out.text)}"


async def _require_passage(session: AsyncSession, target: _Target, sel: Selection) -> None:
    """A ``number`` names a passage of the meeting, or the call is refused naming it."""
    if sel.number is None:
        return
    found = await conversations.passage_by_number(
        session, target.meeting.conversation_id, conversations.KIND_MEETING, sel.number
    )
    if found is None:
        raise _passage_missing(target)


_OPS = {
    "link": _link,
    "unlink": _unlink,
    "create_issue": _create_issue,
    "decision": _decision,
    "action_item": _action_item,
}


async def _link_passage(
    session: AsyncSession, user: User, ref: str, op: str, sel: Selection, data: PassageLinkIn | None = None
) -> str:
    """Run *op* on the selection *sel* of meeting *ref*; see ``specivo_link_passage``."""
    _check_op(op, LINK_OPS)
    _selection_of(op, sel)
    data = data or PassageLinkIn()
    if op in ("create_issue", "decision"):
        # The service checks add_issues / manage_decisions; opening the meeting is enough here, as on REST.
        parsed, project, meeting = await open_meeting(session, user, ref, audit_reads=True)
    else:
        parsed, project, meeting = await open_meeting(session, user, ref, Permission.MANAGE_MEETINGS)
    target = _Target(parsed, project.id, meeting, int(sel.number or 0))
    await _require_passage(session, target, sel)
    outcome, answer = await _OPS[op](session, user, target, sel, data)
    await _audit(session, user, "link_passage", target, op, **_audit_details(op, outcome, sel, data))
    return answer


def _audit_details(op: str, outcome: str, sel: Selection, data: PassageLinkIn) -> dict[str, Any]:
    """What the audit row of one call records past the ref and op: the outcome, what was made, the selection."""
    outcome, _sep, created = outcome.partition(":")
    extra: dict[str, Any] = {"outcome": outcome, **({"created": created} if created else {})}
    if sel.excerpt_id is not None:
        extra["excerpt_id"] = sel.excerpt_id
    if sel.parts is not None:
        extra["parts"] = len(sel.parts)
    if data.other_ref and op in ("link", "unlink"):
        extra["target_ref"] = one_line(data.other_ref.strip())[:300]
    return extra
