"""Finding the chat of a request, and making an issue from one.

Whoever may open the chat and holds ``add_issues`` in the issue's project
makes one, for an agent also its person. The issue is linked
``created_from`` the client's messages, and the request is ``linked``.

The messages are copied into the description only with ``copy_quote``, which
defaults to true for a chat open to its project and an issue in that same
project when that is not public: the issue has readers the chat has not. In
a chat with hidden words nothing is copied, whatever was asked. A client may
write on while somebody makes the issue, so only messages the caller named
(``numbers``) are copied, or the one message the request has. They may edit a
message too: nothing is made when one is not at the version the caller read
(``versions``), whether it is copied or not, for the subject may repeat it. The copy is
plain text and is recorded (``quote_copies``); a message hidden or deleted
later stays in it, and whoever hides or deletes it is told (``chat_quote_copies``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.exceptions import ConflictError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.passage_link import LINK_CREATED_FROM
from specivo.schemas.issue import IssueCreate
from specivo.services import chat_links, quote_copies
from specivo.services.conversation_lookup import find_chat
from specivo.services.entity_link_types import ISSUE
from specivo.services.meeting_access import guard
from specivo.services.passage_link_service import COPIED_QUOTE_MAX_CHARS, escape_markdown, issue_project
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService

if TYPE_CHECKING:
    from specivo.models.issue import Issue
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.chat_request import RequestIssueCreate

type Messages = list[conversations.chat_excerpts.ChatMessage]


@dataclass(frozen=True, slots=True)
class CreatedIssue:
    issue: Issue
    copied: bool


async def find_chat_of(
    session: AsyncSession,
    project_key: str,
    request_id: int,
    user: User,
    permission: Permission = Permission.VIEW_CONVERSATIONS,
    *,
    writes: bool = False,
) -> conversations.Conversation:
    """The chat of a request of the project, as every conversations route finds it.

    A request in a chat *user* may not open is 404, like a missing one. *writes*: the 404 of a
    write that needs only to open the chat is recorded when an agent's person caused it (``find_chat``
    does that by itself for a write that needs another *permission*).
    """
    project = await ProjectService().get_readable_by_key(session, project_key.upper(), user)
    number = await conversations.chat_requests.chat_number_of(session, project.id, request_id)
    try:
        # No chat has number 0: a missing request takes the same way as a hidden one.
        _project, chat = await find_chat(session, project_key, number or 0, user, permission)
    except NotFoundError as exc:
        if writes:
            kind = conversations.KIND_CHAT
            await conversations.audit_hidden_write(session, user, permission, project.id, kind, number or 0)
        raise conversations.chat_requests.request_not_found() from exc
    return chat


async def create_issue(
    session: AsyncSession,
    conversation: conversations.Conversation,
    request_id: int,
    data: RequestIssueCreate,
    actor: User,
) -> CreatedIssue:
    """Make an issue from a request of the chat; see the module docstring."""
    from specivo.services.issue_service import IssueService

    project = await _project_of(session, conversation, data, actor)
    chat, request, numbers = await conversations.chat_requests.begin_issue(
        session, conversation, request_id, actor, data.lock_version
    )
    # Again after the wait for the lock: a role or the project's visibility may have changed.
    await session.refresh(project)
    await _project_of(session, conversation, data, actor)
    if data.numbers is not None:
        await conversations.chat_requests.check_messages(session, chat, request, data.numbers)
    messages = await conversations.chat_excerpts.messages_by_number(
        session, chat, data.numbers or numbers[: conversations.EXCERPT_MAX_PARTS]
    )
    _check_as_read(messages, data)
    wanted = data.copy_quote if data.copy_quote is not None else _copies_by_default(chat, project)
    # Read under the chat's lock, which a redaction takes too: none can slip in before the copy.
    copies = wanted and not await conversations.has_redactions(session, chat.id)
    if copies and data.numbers is None and len(numbers) > 1:
        raise _say_which(numbers)
    quote = _quote(messages) if copies else ""
    issue = await IssueService().create(
        session,
        project,
        IssueCreate(
            project_key=project.key,
            tracker_id=data.tracker_id,
            subject=data.subject,
            description="\n\n".join(text for text in (data.description or "", quote) if text) or None,
            assigned_to_id=data.assigned_to_id,
            priority_id=data.priority_id,
        ),
        actor,
    )
    link = await chat_links.add(session, chat, messages, LINK_CREATED_FROM, (ISSUE, issue.id), actor)
    excerpt = (await conversations.excerpts_by_ids(session, [link.excerpt_id]))[link.excerpt_id]
    # Recorded without a quote too: subject and description may repeat the messages.
    await quote_copies.record(session, link, excerpt, _as_quote(messages) if quote else None)
    await conversations.chat_requests.finish_issue(session, chat, request, issue.id, actor)
    return CreatedIssue(issue, copied=bool(quote))


async def _project_of(
    session: AsyncSession, conversation: conversations.Conversation, data: RequestIssueCreate, actor: User
) -> Project:
    project = await issue_project(session, conversation.project_id, data.project_key, actor)
    await guard(session, actor, Permission.ADD_ISSUES, project.id)
    return project


def _check_as_read(messages: Messages, data: RequestIssueCreate) -> None:
    """409 unless each message is at the version the caller read, when they said which."""
    if data.versions is None:
        return
    now = {m.number: m.lock_version for m in messages}
    if any(now.get(number) != version for number, version in zip(data.numbers or (), data.versions, strict=True)):
        raise ConflictError(_("A message was changed since you read it; read it again and try again"))


def _say_which(numbers: list[int]) -> ValidationError:
    shown = ", ".join(str(n) for n in numbers[: conversations.EXCERPT_MAX_PARTS])
    message = _("The request has several messages (%(numbers)s): name in numbers the ones to copy, or copy none")
    return ValidationError(message % {"numbers": shown}, field="numbers")


def _copies_by_default(chat: conversations.Conversation, project: Project) -> bool:
    return chat.access == conversations.ACCESS_PROJECT and project.id == chat.project_id and not project.is_public


def _quote(messages: Messages) -> str:
    """The messages as Markdown block quotes, one after the other, cut to the longest a copy may be."""
    words, cut = conversations.cut_quote("\n\n".join(m.text for m in messages if m.text), COPIED_QUOTE_MAX_CHARS)
    lines = [f"> {escape_markdown(line)}" if line else ">" for line in words.splitlines()]
    quote = "\n".join([*lines, *(["> …"] if cut else [])])
    if quote and any(m.imported for m in messages):  # the copy outlives the mark in the chat
        note = _("From an imported file; the chat itself has not confirmed all of these words:")
        return f"{note}\n\n{quote}"
    return quote


def _said(message: conversations.chat_excerpts.ChatMessage) -> conversations.QuotePassage:
    return conversations.QuotePassage(message.number, None, None, message.text, imported=message.imported)


def _as_quote(messages: Messages) -> conversations.ExcerptQuote:
    parts = [conversations.QuotePart(m.number, None, [_said(m)]) for m in messages]
    return conversations.ExcerptQuote(parts=parts, truncated=False)
