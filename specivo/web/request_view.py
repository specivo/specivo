"""How the pages show client requests: labels, addresses and what the reader may do. Formatting only, no reads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from specivo.core.i18n import gettext as _
from specivo.services.conversation_urls import chat_url

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from specivo.conversations.schemas.request import RequestOut, SuggestionOut
    from specivo.services.request_pages import RequestRow
    from specivo.web.conversation_pages_base import ChatRights

#: How much of a request's first message its row shows.
EXCERPT_CHARS = 280
#: What the dialogs do; reopening asks nothing.
DIALOGS = ("issue", "link", "assign", "dismiss")


def excerpt(text: str, most: int = EXCERPT_CHARS) -> str:
    words = " ".join(text.split())
    return words if len(words) <= most else words[: most - 1].rstrip() + "…"


def hours_label(hours: float | None) -> str:
    """``35 min``, ``4 h`` or ``4 h 20 min``; "" for None."""
    if hours is None:
        return ""
    whole, minutes = divmod(round(hours * 60), 60)
    parts = []
    if whole:
        parts.append(_("%(count)s h") % {"count": whole})
    if minutes or not whole:
        parts.append(_("%(count)s min") % {"count": minutes})
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class RequestView:
    """A request as the inbox and the chat show it; ``actions``: those of the reader, in order."""

    request: RequestOut
    words: str
    from_file: bool
    actions: tuple[str, ...]

    @property
    def project_key(self) -> str:
        return self.request.conversation.project_key

    @property
    def url(self) -> str:
        """The first message in its chat."""
        return chat_url(self.project_key, self.request.conversation.number, self.request.first_number)

    @property
    def base(self) -> str:
        """The address the request's dialogs and, under ``/api/v1``, its REST routes start with."""
        return f"/projects/{self.project_key}/conversation-requests/{self.request.id}/"

    @property
    def waited(self) -> str:
        return hours_label(self.request.waited_hours)

    @property
    def messages_gone(self) -> bool:
        return self.request.dismiss_reason == "message_removed"


def _actions(view_of: RequestOut, rights: ChatRights) -> tuple[str, ...]:
    actions: list[str] = []
    if view_of.waited_hours is not None:
        actions += ["issue"] if rights.add_issues else []
        actions += ["link", "assign", "dismiss"] if rights.manage else []
    reopens = view_of.status in ("answered", "dismissed") and view_of.dismiss_reason != "message_removed"
    if reopens and rights.manage:
        actions.append("reopen")
    return tuple(actions)


def request_views(rows: Iterable[RequestRow], rights: Mapping[str, ChatRights]) -> list[RequestView]:
    """*rights*: the reader's in each project, by its key."""
    return [
        RequestView(
            row.request,
            excerpt(row.words),
            row.from_file,
            _actions(row.request, rights[row.request.conversation.project_key]),
        )
        for row in rows
    ]


def suggested_by(suggestion: SuggestionOut) -> str:
    """Who or what suggested it, in words."""
    if suggestion.origin == "llm":
        return _("Suggested by the project's AI model")
    agent = suggestion.proposed_by.name if suggestion.proposed_by is not None else _("an agent")
    if suggestion.on_behalf_of is not None:
        names = {"agent": agent, "person": suggestion.on_behalf_of.name}
        return _("Suggested by %(agent)s on behalf of %(person)s") % names
    return _("Suggested by %(agent)s") % {"agent": agent}
