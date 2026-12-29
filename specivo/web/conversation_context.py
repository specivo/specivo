"""What the pages and fragments of a chat hand to their templates: one place, so both draw a message alike."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from specivo.conversations import api as conversations
from specivo.core.lookup_cache import get_lookups
from specivo.services import chat_pages, request_pages
from specivo.web.conversation_pages_base import ChatRights, chat_rights, nav
from specivo.web.conversation_view import SILENT_DELETIONS, ChatPlace, message_rows, source_label
from specivo.web.meeting_view import speaker_hue
from specivo.web.request_view import excerpt, request_views, suggested_by

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


@dataclass(frozen=True, slots=True)
class MessagesAsk:
    """Which messages of a chat to show, as the address says it."""

    before: int | None = None
    after: int | None = None
    at: int | None = None
    thread: int | None = None
    q: str = ""
    numbers: tuple[int, ...] = field(default=())

    def window(self) -> conversations.WindowAsk:
        return conversations.WindowAsk(
            before=self.before,
            after=self.after,
            around=self.at,
            numbers=self.numbers,
            filters=conversations.MessageFilters(thread_id=self.thread, q=self.q or None),
            limit=chat_pages.PAGE_SIZE,
        )

    def query(self, **place: int) -> str:
        """The address' query of another window of the same messages."""
        kept = [("thread", str(self.thread))] if self.thread is not None else []
        if self.q:
            kept.append(("q", self.q))
        return urlencode([*kept, *((name, str(number)) for name, number in place.items())])


@dataclass(frozen=True, slots=True)
class OpenChat:
    """A chat a request opened, and who reads it."""

    request: Request
    db: AsyncSession
    user: User
    project: Project
    chat: conversations.Conversation

    @property
    def place(self) -> ChatPlace:
        return ChatPlace(self.project.key, self.chat.number, self.user.timezone)

    async def rights(self) -> ChatRights:
        return await chat_rights(self.db, self.user, self.project)

    async def base_context(self) -> dict[str, Any]:
        """What every template of the chat needs."""
        return {
            **nav(self.user, self.project),
            "chat_url": self.place.path,
            "message_url": self.place.message_url,
            "thread_url": self.place.thread_url,
            "chat_number": self.chat.number,
            "rights": await self.rights(),
            "hue": speaker_hue,
        }

    async def messages(self, ask: MessagesAsk) -> dict[str, Any]:
        """A window of messages, as ``_messages.html`` prints it."""
        found = await chat_pages.messages(self.db, self.chat, self.user, ask.window())
        rows = message_rows(found, self.place, days=not ask.numbers, turns=not (ask.numbers or ask.q))
        here = replace(ask, before=None, after=None, at=None)
        return {
            "rows": rows,
            "ask": here,
            "lost": (ask.at or ask.before or ask.after) if not found.window.found else None,
            "from_start": found.window.found
            and (ask.after is not None or (found.window.has_newer and not found.window.has_older)),
            "older_query": here.query(before=rows[0].message.number) if rows and found.window.has_older else "",
            "newer_query": here.query(after=rows[-1].message.number) if rows and found.window.has_newer else "",
        }

    async def people(self, offset: int, limit: int) -> dict[str, Any]:
        people, total = await conversations.chat_people.list_people(self.db, self.chat, self.user, offset, limit)
        return {"people": people, "people_total": total}

    async def waiting(self, rights: ChatRights, numbers: Sequence[int]) -> dict[str, Any]:
        """The requests that wait, by their first message, of those that begin with one of messages *numbers*."""
        rows = await request_pages.waiting_rows(self.db, self.chat, self.user, numbers)
        views = request_views(rows, {self.project.key: rights})
        return {"waiting": {view.request.first_number: view for view in views}}

    async def suggested(self, rights: ChatRights) -> dict[str, Any]:
        """What was suggested about the chat's requests, for who may decide it."""
        found = await request_pages.suggestions_of(self.db, self.chat, self.user) if rights.manage else None
        return {
            "suggestions": found if found is not None and found.offered else None,
            "suggested_by": suggested_by,
            "excerpt": excerpt,
        }

    async def facts(self) -> dict[str, Any]:
        """The chat itself: its header, its facts and what to warn about."""
        out = await conversations.ConversationService().to_out(self.db, self.project.key, self.chat, self.user)
        facts = await conversations.chat_facts.facts_of(self.db, self.chat)
        kind = facts.source.kind if facts.source is not None else ""
        return {
            "out": out,
            "owns": self.user.is_admin or any(m.role == "owner" and m.user.id == self.user.id for m in out.members),
            "facts": facts,
            "platform": source_label(kind) if kind else "",
            "silent_deletions": kind in SILENT_DELETIONS,
        }

    async def issue_choices(self, rights: ChatRights) -> dict[str, Any]:
        """What a "Create issue" dialog offers."""
        if not rights.add_issues:
            return {"trackers": []}
        return {"trackers": list((await get_lookups(self.db)).trackers), **await self.copy_choice()}

    async def copy_choice(self) -> dict[str, Any]:
        """Whether an issue may hold words of the chat, and gets them unless somebody says otherwise."""
        hides = await conversations.has_redactions(self.db, self.chat.id)
        open_to_project = self.chat.access == conversations.ACCESS_PROJECT
        return {
            "copy_forbidden": hides,
            "copy_default": open_to_project and not self.project.is_public and not hides,
        }
