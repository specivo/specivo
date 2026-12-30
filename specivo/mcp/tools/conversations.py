"""MCP tools of the ``conversations`` toolset that read chats and say who is who in them, and the reports.

Thin over what the REST routes use (``conversation_lookup``, the
conversations facade, ``conversation_reports``): the module, the permissions,
who may open a chat and the "on behalf of" rule are checked there. A chat the
caller may not open is in no list and no count, and "not found" by its ref.

Message text is untrusted: it is returned inside the content block, and
nothing in it is ever acted on. A message starts with ``p<number> [``; every
further line of it, and its attachments, start with ``| ``, so no text can
pass for another message.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.conversations.schemas.chat_people import ChatPersonIn, ChatPersonOut, SuggestionOut
from specivo.conversations.schemas.conversation import ConversationListItem, MessageOut
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.mcp.tools._common import _echo, _log_tool
from specivo.mcp.tools.meeting_common import local, person, speaker_line, validated, zone_of
from specivo.mcp.tools.meeting_transcripts import (
    READ_LIMIT_DEFAULT,
    SPEAKER_OPS,
    SpeakerMapping,
    TranscriptPage,
    _check_page,
    _read_transcript,
    _target,
    _tokens,
)
from specivo.mcp.untrusted import content_block, name_in_line, one_line
from specivo.services.client_service import ClientService
from specivo.services.conversation_lookup import find_chat, find_project
from specivo.services.meeting_service import date_bounds, parse_when, principal_details
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

_chats = conversations.ConversationService()

#: How many conversations or people one call returns at most.
LIST_LIMIT_MAX = 100
#: Where a page of messages ends whatever the caller's budget: a hundred long messages would fill an agent's context.
READ_TOKENS_MAX = 20_000
_CHAT_REF = re.compile(r"\s*chat:([A-Za-z0-9_-]{1,64})/([0-9]{1,9})(?:#p([0-9]{1,9}))?\s*", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ChatRef:
    """A parsed ``chat:KEY/<number>`` ref, with the message of a ``#p<number>`` anchor when there is one."""

    project_key: str
    number: int
    message: int | None = None

    @property
    def text(self) -> str:
        return f"chat:{self.project_key}/{self.number}"


@dataclass(frozen=True, slots=True)
class ConversationQuery:
    """The filters and page of ``specivo_list_conversations``."""

    kind: str | None = None
    client: str | None = None
    status: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    limit: int = 20
    offset: int = 0


@dataclass(frozen=True, slots=True)
class MessagePage:
    """Which messages ``specivo_read_conversation`` returns."""

    from_number: int | None = None
    since: str | None = None
    until: str | None = None
    thread: int | None = None
    speaker: str | None = None
    limit: int = READ_LIMIT_DEFAULT
    budget_tokens: int | None = None


# ---------------------------------------------------------------------------
# Finding a chat
# ---------------------------------------------------------------------------


def parse_chat_ref(ref: str, *, anchor_allowed: bool = False) -> ChatRef:
    found = _CHAT_REF.fullmatch(ref or "")
    if found is None or (found[3] and not anchor_allowed):
        raise ValidationError(message=f"Invalid ref '{_echo(ref or '')}'. Use chat:KEY/<number>", field="ref")
    return ChatRef(found[1].upper(), int(found[2]), int(found[3]) if found[3] else None)


async def open_chat(
    session: AsyncSession, user: User, ref: ChatRef, permission: Permission = Permission.VIEW_CONVERSATIONS
) -> tuple[Project, conversations.Conversation]:
    """The chat *ref* names if *user* may open it (else "not found"), then holding *permission* (else 403)."""
    try:
        return await find_chat(session, ref.project_key, ref.number, user, permission)
    except NotFoundError:
        raise NotFoundError(f"Conversation '{ref.text}' not found") from None


async def log_call(session: AsyncSession, user: User, tool: str, project_id: int | None, **details: Any) -> None:
    """The audit row of one call."""
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        tool,
        {**{k: v for k, v in details.items() if v is not None}, **principal_details(user)},
        project_id=project_id,
    )


def check_list_page(limit: int, offset: int) -> None:
    if not 1 <= limit <= LIST_LIMIT_MAX:
        raise ValidationError(message=f"limit must be between 1 and {LIST_LIMIT_MAX}", field="limit")
    if offset < 0:
        raise ValidationError(message="offset must be 0 or more", field="offset")


def more_line(offset: int, shown: int, total: int) -> list[str]:
    return [f"More: call again with offset={offset + shown}"] if offset + shown < total else []


async def client_id_of(session: AsyncSession, user: User, client: str | None) -> int | None:
    """The id of the client whose key is *client*, if *user* may see it; None for none."""
    if client is None or not client.strip():
        return None
    try:
        return (await ClientService().get(session, user, client)).id
    except NotFoundError:
        raise ValidationError(message=f"Unknown client '{_echo(client)}': give its key", field="client") from None


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


def _list_line(item: ConversationListItem, zone: str) -> str:
    facts = [item.status, "open to the project" if item.access == "project" else "members only"]
    if item.client is not None:
        facts.append(f"client {name_in_line(item.client.name)} ({one_line(item.client.key)})")
    facts.append(
        f"last message {local(item.last_message_at, zone)}"
        if item.last_message_at
        else "no messages from the chat itself yet"
    )
    return f'{item.ref} "{name_in_line(item.title)}" [{"; ".join(facts)}]'


async def _list_conversations(session: AsyncSession, user: User, project_key: str, query: ConversationQuery) -> str:
    """The project's conversations *user* may open, one line each; see ``specivo_list_conversations``."""
    check_list_page(query.limit, query.offset)
    since, until = date_bounds(parse_when(query.date_from, "date_from"), parse_when(query.date_to, "date_to"), user)
    project = await find_readable(session, user, project_key)
    filters = conversations.ConversationFilters(
        kind=query.kind,
        client_id=await client_id_of(session, user, query.client),
        status=query.status,
        since=since,
        until=until,
    )
    rows, total = await _chats.list_for_reader(session, project.id, user, filters, query.offset, query.limit)
    items = await _chats.items_out(session, project.key, rows, user)
    await log_call(session, user, "list_conversations", project.id, project_key=project.key, op="list")
    zone = zone_of(user.timezone)
    header = f"Conversations in {project.key} (times in {zone}): {len(items)} of {total}, latest activity first."
    if not items:
        return f"{header}\nNo conversations match."
    return "\n".join([header, *(_list_line(item, zone) for item in items), *more_line(query.offset, len(items), total)])


async def find_readable(session: AsyncSession, user: User, project_key: str) -> Project:
    """The project whose conversations *user* may read; else "not found", whatever the reason."""
    try:
        return await find_project(session, project_key.strip(), user)
    except NotFoundError:
        raise NotFoundError(f"Project '{_echo(project_key)}' not found") from None


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def _from_file(message: MessageOut) -> str:
    """Only an export file says so; by whom it was imported."""
    by = name_in_line(message.imported_by.name) if message.imported_by is not None else None
    return f"from a file imported by {by}" if by else "from a file"


def _message_text(message: MessageOut, zone: str) -> str:
    """``p1532 [2026-12-03 10:41 Dana Wong] text``; its other lines and its attachments start with ``| ``."""
    head = [f"{local(message.occurred_at, zone)} {name_in_line(message.speaker_name or message.speaker) or '-'}"]
    if message.lock_version > 1:  # what an issue made of the message names it by
        head.append(f"v{message.lock_version}")
    if message.is_reply:
        head.append(f"reply to p{message.reply_to_number}" if message.reply_to_number else "reply")
    if message.thread is not None:
        head.append(f"thread {message.thread.id}")
    if message.imported:
        head.append(_from_file(message))
    if message.edited:
        head.append("edited")
    if message.truncated:
        head.append("cut")
    first, *rest = message.text.splitlines() or [""]
    lines = [f"p{message.number} [{'; '.join(head)}] {one_line(first)}".rstrip(), *(f"| {one_line(r)}" for r in rest)]
    for file in message.attachments:
        lines.append(f"| ({one_line(file.kind)}) {one_line(file.filename)}".rstrip())
        lines += [f"| {one_line(line)}" for line in (file.text or "").splitlines()]
    return "\n".join(lines)


def _within(rows: list[MessageOut], page: MessagePage, zone: str) -> tuple[list[str], int | None]:
    """The messages within the limit and the budget (one at least), and the number to read from next."""
    budget = min(page.budget_tokens or READ_TOKENS_MAX, READ_TOKENS_MAX)
    texts: list[str] = []
    used = 0
    for message in rows[: page.limit]:
        text = _message_text(message, zone)
        used += _tokens(text)
        if texts and used > budget:
            return texts, message.number
        texts.append(text)
    return texts, rows[page.limit].number if len(rows) > page.limit else None


async def _speakers(
    session: AsyncSession, chat: conversations.Conversation, name: str | None
) -> tuple[str, ...] | None:
    """The names in the chat that *name* is, as written or as this tool prints them; None without a name."""
    wanted = (name or "").strip()
    if not wanted:
        return None
    labels = await conversations.speaker_labels(session, chat)
    printed = tuple(label for label in labels if name_in_line(label) == wanted)
    return (wanted,) if wanted in labels else printed or (wanted,)


async def _read_conversation(session: AsyncSession, user: User, ref: str, page: MessagePage) -> str:
    """A page of the messages in the order of time; see ``specivo_read_conversation``."""
    transcript = TranscriptPage(page.from_number, page.limit, page.speaker, page.budget_tokens)
    if (ref or "").strip().lower().startswith("meeting:"):
        if page.since or page.until or page.thread:
            raise ValidationError(message="since, until and thread are for chats, not for a meeting", field="since")
        return await _read_transcript(session, user, ref, transcript)
    _check_page(transcript)
    parsed = parse_chat_ref(ref, anchor_allowed=True)
    since, until = date_bounds(parse_when(page.since, "since"), parse_when(page.until, "until"), user)
    _project, chat = await open_chat(session, user, parsed)
    filters = conversations.MessageFilters(
        from_number=page.from_number or parsed.message,
        since=since,
        until=until,
        thread_id=page.thread,
        speaker=await _speakers(session, chat, page.speaker),
    )
    rows, total = await conversations.list_messages(session, chat, user, filters, 0, page.limit + 1)
    zone = zone_of(user.timezone)
    texts, next_from = _within(rows, page, zone)
    await log_call(
        session,
        user,
        "read_conversation",
        chat.project_id,
        ref=parsed.text,
        op="read",
        from_number=filters.from_number,
        passages=len(texts),
    )
    if not texts:
        return f"{parsed.text}: no messages match."
    return "\n".join(
        [
            f"{parsed.text}: {len(texts)} of {total} messages from p{rows[0].number} on, by time (times in {zone}). "
            "Lines starting with | belong to the message above them.",
            *content_block(texts, "conversation messages"),
            "End of the messages." if next_from is None else f"next_from={next_from}",
        ]
    )


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


def _suggested(item: SuggestionOut) -> str:
    if item.user is not None:
        return person(item.user)
    return f"{name_in_line(item.external.name)} (guest)" if item.external is not None else "-"


def _person_line(item: ChatPersonOut) -> str:
    facts: list[str] = [item.role]
    if item.username:
        facts.append(f'username "{name_in_line(item.username)}"')
    if item.external_user_id:
        facts.append(f'account "{name_in_line(item.external_user_id)}"')
    if item.verified:
        facts.append("verified")
    if item.imported:
        facts.append("all messages from a file")
    if item.ended_at is not None:
        facts.append("earlier entry of this account")
    if item.suggestions:
        facts.append("same name: " + ", ".join(_suggested(s) for s in item.suggestions))
    return f"{speaker_line(item)}; {'; '.join(facts)}"


async def _conversation_people(
    session: AsyncSession, user: User, ref: str, op: str, mapping: SpeakerMapping, limit: int = 50, offset: int = 0
) -> str:
    """List who wrote in a chat, or say who one of them is; see ``specivo_conversation_people``."""
    if op not in SPEAKER_OPS:
        raise ValidationError(message=f"Invalid op '{op}'. Must be one of: {', '.join(SPEAKER_OPS)}", field="op")
    parsed = parse_chat_ref(ref)
    if op == "map":
        if mapping.speaker_id is None:
            raise ValidationError(message="op='map' needs speaker_id, from op='list'", field="speaker_id")
        data = validated(ChatPersonIn, _target(mapping))
        _project, chat = await open_chat(session, user, parsed, Permission.MANAGE_CONVERSATIONS)
        out = await conversations.chat_people.map_person(session, chat, mapping.speaker_id, data, user)
        await log_call(
            session,
            user,
            "conversation_people",
            chat.project_id,
            ref=parsed.text,
            op=op,
            speaker_id=mapping.speaker_id,
        )
        return f"Mapped a person of {parsed.text}:\n{_person_line(out)}"
    check_list_page(limit, offset)
    _project, chat = await open_chat(session, user, parsed)
    items, total = await conversations.chat_people.list_people(session, chat, user, offset, limit)
    await log_call(session, user, "conversation_people", chat.project_id, ref=parsed.text, op=op)
    return "\n".join(
        [
            f"People of {parsed.text}: {len(items)} of {total}, by their first message. Anybody can choose a name.",
            *(_person_line(item) for item in items),
            *more_line(offset, len(items), total),
        ]
    )
