"""MCP tool of the ``conversations`` toolset for requests: client messages that wait for staff.

Each op does what its REST route does (``specivo.api.v1.conversation_requests``)
through the same services, which check the permissions, the chat's lock and
the "on behalf of" rule. A request in a chat the caller may not open is "not
found" like a missing one. No answer holds words of the chat but titles and
names: the messages are read with ``specivo_read_conversation``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.conversations.schemas.request import RequestDismiss, RequestOut
from specivo.core.exceptions import AppError, ValidationError
from specivo.mcp.tools.conversation_suggestions import SUGGESTION_OPS, suggestion_op
from specivo.mcp.tools.conversations import (
    check_list_page,
    client_id_of,
    find_readable,
    log_call,
    more_line,
    open_chat,
    parse_chat_ref,
)
from specivo.mcp.tools.meeting_common import local, person, validated, zone_of
from specivo.mcp.tools.meeting_passage_links import _assignee_id, _tracker_id
from specivo.mcp.untrusted import name_in_line, one_line
from specivo.schemas.chat_request import RequestIssueCreate
from specivo.services import chat_links, chat_request_issues
from specivo.services.permission_service import Permission
from specivo.services.provenance import stamp

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

_requests = conversations.chat_requests
_lists = conversations.chat_request_list
_CODE_LINK_EXISTS = "link_exists"
#: Characters of a dismissal's reason in a line.
_REASON_SHOWN = 200


@dataclass(frozen=True, slots=True)
class RequestArgs:
    """The arguments of ``specivo_conversation_requests`` past the op."""

    project_key: str | None = None
    request_id: int | None = None
    ref: str | None = None
    number: int | None = None
    status: str | None = None
    overdue: bool = False
    client: str | None = None
    assignee: str | None = None
    other_ref: str | None = None
    subject: str | None = None
    tracker: str | None = None
    description: str | None = None
    target_project_key: str | None = None
    copy_quote: bool | None = None
    numbers: list[int] | None = None
    versions: list[int] | None = None
    reason: str | None = None
    lock_version: int | None = None
    suggestion_id: int | None = None
    items: list[Any] | None = None
    limit: int = 20
    offset: int = 0


def _line(item: RequestOut, zone: str) -> str:
    """``#12 chat:ACME/7 p3-p5 [open, overdue] from "Dana Wong"; waiting since ...; due ...; lock_version 1``."""
    state = f"{item.status}, overdue" if item.overdue else item.status
    facts = [
        f'from "{name_in_line(item.requester)}"' + (" (from a file)" if item.imported else ""),
        f"waiting since {local(item.waiting_since, zone)}",
        f"due {local(item.due_at, zone)}",
        f"assigned to {person(item.assignee)}",
    ]
    if item.conversation.client is not None:
        facts.append(f"client {name_in_line(item.conversation.client.name)} ({one_line(item.conversation.client.key)})")
    if item.answered_number is not None:
        facts.append(f"answered in p{item.answered_number}")
    if item.issue is not None:
        facts.append(f'issue {item.issue.ref} "{name_in_line(item.issue.title)}"')
    if item.dismiss_reason:
        facts.append(f'reason "{_reason(item.dismiss_reason)}"')
    span = f"p{item.first_number}" + (f"-p{item.last_number}" if item.last_number != item.first_number else "")
    return f"#{item.id} {item.conversation.ref} {span} [{state}] {'; '.join(facts)}; lock_version {item.lock_version}"


def _reason(text: str) -> str:
    shown = name_in_line(text)
    return shown if len(shown) <= _REASON_SHOWN else f"{shown[:_REASON_SHOWN]}..."


def _needs[T](value: T | None, name: str, op: str) -> T:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValidationError(message=f"op='{op}' needs {name}", field=name)
    return value


async def _user_id(session: AsyncSession, user: User, value: str | None) -> int | None:
    """A login, an id, or ``me``."""
    return user.id if (value or "").strip().casefold() == "me" else await _assignee_id(session, user, value)


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


async def _list(session: AsyncSession, user: User, args: RequestArgs) -> str:
    check_list_page(args.limit, args.offset)
    chat = parse_chat_ref(args.ref) if args.ref else None
    if chat is not None:
        project, _chat = await open_chat(session, user, chat)
    elif args.project_key:
        project = await find_readable(session, user, args.project_key)
    else:
        return await _list_own(session, user, args)
    filters = _lists.RequestFilters(
        status=args.status,
        overdue=args.overdue,
        client_id=await client_id_of(session, user, args.client),
        assignee_id=await _user_id(session, user, args.assignee),
        conversation_number=chat.number if chat is not None else None,
    )
    items, total = await _lists.list_for_project(session, project.id, user, filters, args.offset, args.limit)
    await log_call(session, user, "conversation_requests", project.id, project_key=project.key, op="list")
    return _listing(f"Requests in {chat.text if chat else project.key}", items, total, user, args)


async def _list_own(session: AsyncSession, user: User, args: RequestArgs) -> str:
    """The caller's requests in every project."""
    if args.client or args.assignee:
        raise ValidationError(message="client and assignee need project_key", field="project_key")
    filters = _lists.RequestFilters(status=args.status, overdue=args.overdue)
    items, total = await _lists.list_for_assignee(session, user, filters, args.offset, args.limit)
    await log_call(session, user, "conversation_requests", None, op="list")
    return _listing("Requests assigned to you", items, total, user, args)


def _listing(what: str, items: list[RequestOut], total: int, user: User, args: RequestArgs) -> str:
    zone = zone_of(user.timezone)
    return "\n".join(
        [
            f"{what} (times in {zone}): {len(items)} of {total}, due first at the top.",
            *(_line(item, zone) for item in items),
            *more_line(args.offset, len(items), total),
        ]
    )


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------

#: The chat and the request an op worked on, and what the answer says first.
type _Done = tuple[conversations.Conversation, int, str]


async def _managed(session: AsyncSession, user: User, op: str, args: RequestArgs) -> conversations.Conversation:
    """The chat of the request the call names, if *user* may open and manage it."""
    key, request_id = _needs(args.project_key, "project_key", op), _needs(args.request_id, "request_id", op)
    return await chat_request_issues.find_chat_of(
        session, key.strip(), request_id, user, Permission.MANAGE_CONVERSATIONS
    )


async def _version(session: AsyncSession, chat: conversations.Conversation, args: RequestArgs) -> int:
    """The lock_version given, else the current one."""
    if args.lock_version is not None:
        return args.lock_version
    return (await _requests.get(session, chat, args.request_id or 0)).lock_version


async def _mark(session: AsyncSession, user: User, args: RequestArgs) -> _Done:
    ref, number = parse_chat_ref(_needs(args.ref, "ref", "mark")), _needs(args.number, "number", "mark")
    _project, chat = await open_chat(session, user, ref, Permission.MANAGE_CONVERSATIONS)
    marked = await _requests.mark(session, chat, number, stamp(user).columns(), user)
    await chat_links.settle(session, chat, [number], user)
    return chat, marked.id, f"p{number} of {ref.text} is a request."


async def _link(session: AsyncSession, user: User, args: RequestArgs) -> _Done:
    target = _needs(args.other_ref, "other_ref", "link").strip()
    chat = await _managed(session, user, "link", args)
    request_id, version = args.request_id or 0, await _version(session, chat, args)
    done = f"Linked to {one_line(target)[:80]}."
    try:
        await chat_links.link_request(session, chat, request_id, version, target, user)
    except AppError as exc:
        if exc.code != _CODE_LINK_EXISTS:
            raise
        done = f"Already linked to {one_line(target)[:80]}; nothing was changed."
    return chat, request_id, done


async def _create_issue(session: AsyncSession, user: User, args: RequestArgs) -> _Done:
    key, request_id = (
        _needs(args.project_key, "project_key", "create_issue"),
        _needs(args.request_id, "request_id", "create_issue"),
    )
    data = validated(
        RequestIssueCreate,
        {
            "subject": _needs(args.subject, "subject", "create_issue"),
            "tracker_id": await _tracker_id(session, args.tracker),
            "project_key": (args.target_project_key or "").strip() or None,
            "description": args.description or None,
            "assigned_to_id": await _user_id(session, user, args.assignee),
            "copy_quote": args.copy_quote,
            "numbers": args.numbers,
            "versions": args.versions,
            "lock_version": args.lock_version,
        },
    )
    chat = await chat_request_issues.find_chat_of(session, key.strip(), request_id, user, writes=True)
    made = await chat_request_issues.create_issue(session, chat, request_id, data, user)
    quote = "copied into the description" if made.copied else "not copied"
    return chat, request_id, f"Created {made.issue.display_key}; the client's words were {quote}."


async def _assign(session: AsyncSession, user: User, args: RequestArgs) -> _Done:
    wanted = _needs(args.assignee, "assignee", "assign").strip()
    chat = await _managed(session, user, "assign", args)
    who = None if wanted.casefold() == "none" else await _user_id(session, user, wanted)
    changed = await _requests.assign(
        session, chat, args.request_id or 0, who, await _version(session, chat, args), user
    )
    return chat, changed.id, "Assigned." if who is not None else "Nobody is assigned."


async def _dismiss(session: AsyncSession, user: User, args: RequestArgs) -> _Done:
    chat = await _managed(session, user, "dismiss", args)
    data = validated(
        RequestDismiss, {"lock_version": await _version(session, chat, args), "reason": args.reason or None}
    )
    changed = await _requests.dismiss(session, chat, args.request_id or 0, data.reason, data.lock_version, user)
    return chat, changed.id, "Dismissed: it needs no answer."


async def _reopen(session: AsyncSession, user: User, args: RequestArgs) -> _Done:
    chat = await _managed(session, user, "reopen", args)
    changed = await _requests.reopen(session, chat, args.request_id or 0, await _version(session, chat, args), user)
    await chat_links.settle(session, chat, [changed.first_number], user)
    return chat, changed.id, "Reopened: it waits from now on."


_CHANGES: dict[str, Callable[[AsyncSession, User, RequestArgs], Awaitable[_Done]]] = {
    "mark": _mark,
    "link": _link,
    "create_issue": _create_issue,
    "assign": _assign,
    "dismiss": _dismiss,
    "reopen": _reopen,
}
REQUEST_OPS: tuple[str, ...] = ("list", *_CHANGES, *SUGGESTION_OPS)


async def _conversation_requests(session: AsyncSession, user: User, op: str, args: RequestArgs) -> str:
    """List requests or work on one; see ``specivo_conversation_requests``."""
    if op == "list":
        return await _list(session, user, args)
    if op in SUGGESTION_OPS:
        return await suggestion_op(session, user, op, args.ref, args.suggestion_id, args.items)
    if op not in _CHANGES:
        raise ValidationError(message=f"Invalid op '{op}'. Must be one of: {', '.join(REQUEST_OPS)}", field="op")
    chat, request_id, done = await _CHANGES[op](session, user, args)
    request = await _requests.get(session, chat, request_id)
    item = await _lists.item_out(session, user, request, chat)
    await log_call(
        session, user, "conversation_requests", chat.project_id, ref=item.conversation.ref, op=op, request_id=request_id
    )
    return f"{done}\n{_line(item, zone_of(user.timezone))}"
