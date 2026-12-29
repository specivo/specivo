"""Every write on a restricted chat, as data, and why each other write about chats needs no entry.

Not a test module. ``test_conversation_leaks.py`` sends each :data:`WRITES` entry as people outside, with their key and
(where they can sign in) from a browser session, for the chat and for a chat that does not exist: the two refusals are
the same, hold no marker, and change no table (:func:`fingerprint`). The same request of an owner succeeds.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.chat_leak_world import ChatLeakWorld

CHAT = "/api/v1/projects/{key}/conversations/chat/{n}"
REQUEST = "/api/v1/projects/{key}/conversation-requests/{request}"
REOPEN = "/api/v1/projects/{key}/conversation-requests/{dismissed}/reopen/"
#: A version nothing is at: what somebody read before a change.
STALE = 9_999


@dataclass(frozen=True)
class ChatWrite:
    """One write route; ``body`` makes a valid request, so that a refusal is about the reader and not the body."""

    id: str
    method: str
    route: str
    body: Callable[[ChatLeakWorld], Any] | None = None
    #: Who does it in the positive control, and whether from a browser session.
    by: str = "author"
    browser: bool = False
    #: What an answer to somebody inside is.
    ok: tuple[int, ...] = (200, 201, 202, 204)


def _suggestion(_cw: ChatLeakWorld) -> dict:
    return {"items": [{"kind": "no_reply_needed", "passage_numbers": [6], "quote": "Can you look at it"}]}


def _export(_cw: ChatLeakWorld) -> dict:
    return {"name": "Group", "type": "private_supergroup", "id": 2003004, "messages": []}


def _lock(cw: ChatLeakWorld) -> dict:
    return {"lock_version": cw.ids["lock_version"]}


def _lock_of_request(cw: ChatLeakWorld) -> dict:
    return {"lock_version": cw.ids["request_lock"]}


def _issue(cw: ChatLeakWorld, **more: Any) -> dict:
    return {"subject": "Look at the export", "tracker_id": cw.ids["tracker"], **more}


#: Each names an old version: 409 for somebody inside, without a word of the chat; 404 outside, like a missing one.
STALE_WRITES: tuple[ChatWrite, ...] = (
    ChatWrite(
        "message.mark.stale",
        "POST",
        CHAT + "/passages/{message}/request/",
        lambda _cw: {"lock_version": STALE},
        ok=(409,),
    ),
    ChatWrite("request.reopen.stale", "POST", REOPEN, lambda _cw: {"lock_version": STALE}, ok=(409,)),
    ChatWrite(
        "request.link.stale",
        "POST",
        REQUEST + "/link/",
        lambda cw: {"lock_version": STALE, "target": cw.ids["issue"]},
        ok=(409,),
    ),
    ChatWrite(
        "request.assign.stale",
        "PATCH",
        REQUEST + "/",
        lambda cw: {"lock_version": STALE, "assignee_id": cw.users["author"].id},
        ok=(409,),
    ),
    ChatWrite("request.dismiss.stale", "POST", REQUEST + "/dismiss/", lambda _cw: {"lock_version": STALE}, ok=(409,)),
    ChatWrite("request.issue.stale", "POST", REQUEST + "/issue/", lambda cw: _issue(cw, lock_version=STALE), ok=(409,)),
    ChatWrite(
        "request.issue.stale_message",
        "POST",
        REQUEST + "/issue/",
        lambda cw: _issue(cw, numbers=[5], versions=[STALE]),
        ok=(409,),
    ),
)

WRITES: tuple[ChatWrite, ...] = (
    *STALE_WRITES,
    ChatWrite("chat.update", "PATCH", CHAT + "/", lambda cw: {**_lock(cw), "title": "Another title"}),
    ChatWrite("chat.delete", "DELETE", CHAT + "/", by="admin", browser=True),
    ChatWrite("chat.hold", "PUT", CHAT + "/legal-hold/", by="admin"),
    ChatWrite("chat.hold.clear", "DELETE", CHAT + "/legal-hold/", by="admin"),
    ChatWrite(
        "chat.members",
        "PUT",
        CHAT + "/members/",
        lambda cw: {**_lock(cw), "members": [{"user_id": cw.users["author"].id, "role": "owner"}]},
    ),
    ChatWrite("chat.person", "PATCH", CHAT + "/people/{speaker}/", lambda _cw: {}),
    ChatWrite("message.delete", "DELETE", CHAT + "/passages/{message}/"),
    ChatWrite("message.redact", "POST", CHAT + "/passages/{message}/redact/", lambda _cw: {}, browser=True),
    ChatWrite("message.link", "POST", CHAT + "/passages/{edited}/links/", lambda cw: {"target": cw.ids["issue"]}),
    ChatWrite("message.unlink", "DELETE", CHAT + "/links/{link}/"),
    ChatWrite(
        "message.mark",
        "POST",
        CHAT + "/passages/{answer}/request/",
        lambda cw: {"lock_version": cw.ids["answer_lock"]},
    ),
    ChatWrite("history.preview", "POST", CHAT + "/history/preview/", _export),
    # The empty file is of another chat: that it is read at all shows that the chat was found.
    ChatWrite("history.import", "POST", CHAT + "/history/", _export, ok=(422,)),
    ChatWrite("suggestions.propose", "POST", CHAT + "/request-suggestions/", _suggestion, by="autonomous"),
    # No AI is configured: 409 no_ai_provider.
    ChatWrite("suggestions.run", "POST", CHAT + "/request-suggestions/run/", ok=(409,)),
    ChatWrite("suggestions.accept", "POST", CHAT + "/request-suggestions/{suggestion}/accept/", browser=True),
    ChatWrite("suggestions.reject", "POST", CHAT + "/request-suggestions/{suggestion}/reject/", browser=True),
    ChatWrite(
        "request.assign",
        "PATCH",
        REQUEST + "/",
        lambda cw: {**_lock_of_request(cw), "assignee_id": cw.users["author"].id},
    ),
    ChatWrite("request.dismiss", "POST", REQUEST + "/dismiss/", _lock_of_request),
    ChatWrite("request.reopen", "POST", REOPEN, lambda cw: {"lock_version": cw.ids["dismissed_lock"]}),
    ChatWrite(
        "request.link",
        "POST",
        REQUEST + "/link/",
        lambda cw: {**_lock_of_request(cw), "target": cw.ids["issue"]},
    ),
    ChatWrite(
        "request.issue",
        "POST",
        REQUEST + "/issue/",
        _issue,
    ),
)

_BOT = "a bot service's own call: another account gets the same 404 as for no source (test_chat_sources.py)"
_ADMIN = "administrators only: everybody else gets 403 whatever is named (their own tests)"
_FORM = "a browser form that calls the service of its REST route; read as people outside in test_chat_pages_privacy.py"
_CLIENT = "clients are no part of a chat: manage_clients is checked in test_clients_api.py and test_clients_pages.py"
_OWN = "the caller's own chat accounts, found by the caller (test_chat_accounts.py)"
_NEW = "makes something new: no chat is named"

EXEMPT_WRITES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/projects/{}/conversations/"): _NEW,
    ("POST", "/api/v1/projects/{}/conversations/connect-codes/"): _NEW,
    ("POST", "/projects/{}/conversations/connect/"): _NEW,
    ("POST", "/api/v1/conversation-sources/"): _BOT,
    ("PATCH", "/api/v1/conversation-sources/{}/"): _BOT,
    ("PUT", "/api/v1/conversation-sources/{}/chats/{}/"): _BOT,
    ("PUT", "/api/v1/conversation-sources/{}/chats/{}/cursor/"): _BOT,
    ("POST", "/api/v1/conversation-sources/{}/chats/{}/events/"): _BOT,
    ("POST", "/api/v1/conversation-sources/{}/identities/{}/preferences/"): _BOT,
    ("PUT", "/api/v1/conversation-sources/{}/identities/{}/preferences/"): _BOT,
    ("POST", "/api/v1/conversation-sources/{}/links/"): _BOT,
    ("POST", "/api/v1/conversation-sources/{}/links/check/"): _BOT,
    ("PUT", "/api/v1/conversation-sources/{}/links/{}/"): _BOT,
    ("DELETE", "/api/v1/conversation-sources/{}/links/{}/"): _BOT,
    ("POST", "/api/v1/admin/conversations/erasure-requests/"): _ADMIN,
    ("POST", "/api/v1/admin/conversations/erasure-requests/{}/confirm/"): _ADMIN,
    ("PUT", "/api/v1/admin/conversations/notice-settings/"): _ADMIN,
    ("POST", "/api/v1/admin/conversations/notice-texts/"): _ADMIN,
    ("POST", "/admin/conversations/erasure/"): _ADMIN,
    ("POST", "/admin/conversations/erasure/{}/confirm/"): _ADMIN,
    ("POST", "/admin/conversations/notice/details/"): _ADMIN,
    ("POST", "/admin/conversations/notice/{}/"): _ADMIN,
    ("POST", "/admin/conversations/sources/"): _ADMIN,
    ("POST", "/admin/conversations/sources/{}/"): _ADMIN,
    ("POST", "/admin/conversations/sources/{}/key/"): _ADMIN,
    ("POST", "/admin/conversations/sources/{}/status/"): _ADMIN,
    ("POST", "/projects/{}/conversations/chat/{}/legal-hold/"): _FORM,
    ("POST", "/projects/{}/conversations/chat/{}/members/"): _FORM,
    ("POST", "/projects/{}/conversations/chat/{}/people/{}/"): _FORM,
    ("POST", "/projects/{}/conversations/chat/{}/settings/"): _FORM,
    ("POST", "/api/v1/clients/"): _CLIENT,
    ("PATCH", "/api/v1/clients/{}/"): _CLIENT,
    ("PUT", "/api/v1/clients/{}/projects/"): _CLIENT,
    ("POST", "/clients/"): _CLIENT,
    ("POST", "/clients/{}/archive/"): _CLIENT,
    ("POST", "/clients/{}/edit/"): _CLIENT,
    ("POST", "/clients/{}/projects/"): _CLIENT,
    ("POST", "/api/v1/users/me/chat-accounts/"): _OWN,
    ("DELETE", "/api/v1/users/me/chat-accounts/{}/"): _OWN,
    ("POST", "/my/chat-accounts/"): _OWN,
    ("POST", "/my/chat-accounts/{}/unlink/"): _OWN,
}

#: Core tables a write on a chat adds to or changes.
_CORE = ("issues", "journals", "passage_links", "notifications", "external_participants", "clients", "entity_links")


async def fingerprint(db: AsyncSession) -> dict[str, str]:
    """A digest of every row of the conversations' tables and of the core tables a write on a chat touches."""
    names = await db.scalars(
        text(
            "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables t"
            " JOIN pg_class c ON c.oid = format('%I.%I', schemaname, tablename)::regclass"
            " WHERE NOT c.relispartition"
            " AND (schemaname = 'conv' OR (schemaname = 'public' AND tablename = ANY(:core)))"
        ),
        {"core": list(_CORE)},
    )
    digest = "SELECT coalesce(md5(string_agg(t::text, '|' ORDER BY t::text)), '') FROM {} t"
    return {name: str(await db.scalar(text(digest.format(name)))) for name in names.all()}


def send_kwargs(write: ChatWrite, cw: ChatLeakWorld) -> dict[str, Any]:
    """The body of the request, as raw JSON: a history file is read as sent."""
    if write.body is None:
        return {}
    return {"content": json.dumps(write.body(cw)), "headers": {"Content-Type": "application/json"}}
