"""The canary world of the conversations leak suite: two restricted chats whose every text carries a marker.

Not a test module. ``build_chat_leak_world`` makes, with a bot that sends over REST and people who act over REST:

- chat 1 (``access=members``), held with the project's own client: its title, a message, what the message said
  before an edit, a topic's title, the text and the name of an attachment, the name and the account of who wrote,
  the external participant that account is mapped to and the reason of a dismissed request each carry a unique
  ``CHATMARK-...`` string (:data:`MARKERS`); one message holds words that were hidden (:data:`REDACTED`);
- chat 2 (``access=members``), held with another client of the project (:data:`CLIENT_MARKERS`);
- chat 3, open to the project (:data:`OPEN_MARKER`): the difference between the counts of two readers is exactly
  the restricted chats;
- an issue and a wiki page everybody in the project may open, linked to the marked message;
- one open request of chat 1 for every reader, assigned to them, and the same reminder in every reader's inbox, as
  if each had been in the chat when it was sent; a calendar feed for each.

The readers are :data:`READERS`. Those outside are no administrators, and most are on the chat's own member list, so
that what keeps them out is the rule the reader stands for and not the missing row.

Times are relative to now (``conversation_search_world.NOW``): a search looks back twelve months, a report a few weeks
and a feed thirty days, so written dates would leave these windows one day.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import UpdateBase

from specivo.conversations.models.conversation import Conversation, ConversationMember, Thread
from specivo.conversations.models.passage import Passage, Speaker
from specivo.conversations.models.request import Request
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.models.client import Client, ClientProject
from specivo.models.meeting import ExternalParticipant
from specivo.models.notification import Notification
from specivo.models.passage_link import PassageLink
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services import chat_request_reminders
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from specivo.testing.factories.worker import WORKER_SUFFIX
from specivo.web.request_view import DIALOGS
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.chat_people_world import STAFF, map_to
from tests.integration.conversation_search_world import NOW, redact, said
from tests.integration.feed_helpers import make_feed
from tests.integration.ingest_world import CHAT_ID, chat_url, connect, conversation_of, stored
from tests.integration.leak_world import OPEN_MARKER, Reader
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle, join
from tests.integration.request_world import act, build_request_world, in_chat, link_to, listed, with_staff

#: Every text of the restricted chats that must reach nobody outside them. No marker is part of another.
MARKERS: dict[str, str] = {
    "title": "CHATMARK-TITLE-5d1e",
    "second": "CHATMARK-SECOND-5d1e",
    "message": "CHATMARK-MESSAGE-5d1e",
    "revision": "CHATMARK-REVISION-5d1e",
    "topic": "CHATMARK-TOPIC-5d1e",
    "transcript": "CHATMARK-TRANSCRIPT-5d1e",
    "filename": "CHATMARK-FILENAME-5d1e",
    "speaker": "CHATMARK-SPEAKER-5d1e",
    "username": "chatmark_username_5d1e",
    "account": "90417755501",
    "participant": "CHATMARK-PARTICIPANT-5d1e",
    "reason": "CHATMARK-REASON-5d1e",
}
#: The client of chat 2. Whoever reads the project's issues sees its clients too, so these are no secret of the chat;
#: for anybody else only a chat they may open tells them (``test_who_sees_no_clients_learns_none_from_a_chat``).
CLIENT_MARKERS: dict[str, str] = {
    "client": "CHATMARK-CLIENT-5d1e",
    "client_key": "chatmark-key-5d1e",
    "client_notes": "CHATMARK-NOTES-5d1e",
}
#: Hidden in the chat by a redaction: in no answer, but for the history an administrator reads in a browser.
REDACTED = "CHATMARK-REDACTED-5d1e"
#: The key of the project's own client, with which chat 1 is held.
CLIENT_KEY = "acme-retail"
SECOND_CHAT, OPEN_CHAT = "-1002003005", "-1002003006"

#: The members of the restricted chats, by their names in the world.
ROSTER = (
    "participant", "agent_for_participant", "autonomous", "agent", "agent_for_manager", "issues_only",
    "agent_for_issues_only", "outsider", "scoped", "deactivated", "agent_for_deactivated",
)  # fmt: skip

#: Not people of their own: another key of somebody who is a reader already.
SECOND_KEYS = frozenset({"participant_scoped", "admin_scoped"})

READERS: tuple[Reader, ...] = (
    Reader("author", "author", True, note="connected the chat: its author and first owner"),
    Reader("member", "participant", True, note="a member of the chat"),
    Reader("agent_for_member", "agent_for_participant", True, web=False, note="in the chat, works for a member"),
    Reader("autonomous", "autonomous", True, web=False, note="in the chat, works for nobody"),
    Reader("manager", "manager", False, note="project manager with every permission, not in the chat"),
    Reader("project_member", "member", False, note="may view conversations, not in the chat"),
    Reader("chats_only", "chats_only", False, note="may view conversations and nothing else, not in the chat"),
    Reader("no_view", "issues_only", False, note="in the chat, without view_conversations"),
    Reader("other_project", "other_member", False, note="member of another project only"),
    Reader("former", "outsider", False, note="in the chat, not a member of the project"),
    Reader("agent_for_manager", "agent_for_manager", False, web=False, note="in the chat, works for the manager"),
    Reader("agent_for_project_member", "agent", False, web=False, note="in the chat, works for one who is not"),
    Reader("agent_for_no_view", "agent_for_issues_only", False, web=False, note="in the chat, works for no_view"),
    Reader("agent_outside", "agent_for_author", False, web=False, note="works for the author, not in the chat itself"),
    Reader("scoped_key", "scoped", False, web=False, note="in the chat, key limited to another project"),
    Reader("member_scoped_key", "participant_scoped", False, web=False, note="the member, key limited elsewhere"),
    Reader("deactivated", "deactivated", False, note="in the chat, deactivated"),
    Reader("agent_for_deactivated", "agent_for_deactivated", False, web=False, note="works for somebody deactivated"),
    Reader("autonomous_outside", "autonomous_outside", False, web=False, note="works for nobody, not in the chat"),
    Reader("admin_for_manager", "admin_for_manager", False, web=False, note="an administrator, works for the manager"),
    Reader("admin_scoped_key", "admin_scoped", False, web=False, note="an administrator, key limited elsewhere"),
    Reader("anonymous", None, False, note="no credentials"),
    Reader("admin", "admin", True, controls=False, note="an administrator: only the hidden words are checked"),
)


@dataclass
class ChatLeakWorld:
    """The built fixture: what a surface may name, and what the runner of the sweep asks for."""

    world: World
    source: dict
    ids: dict[str, Any]
    #: The database ids of the two restricted chats.
    chat_ids: tuple[int, ...]
    feeds: dict[str, str] = field(default_factory=dict)
    notifications: dict[str, int] = field(default_factory=dict)
    db: AsyncSession | None = None
    #: The number of the restricted chat the surfaces read.
    number: int = 1

    @property
    def key(self) -> str:
        return str(self.world.project.key)

    @property
    def users(self) -> dict[str, User]:
        return self.world.users

    @property
    def markers(self) -> Mapping[str, str]:
        return {**MARKERS, **CLIENT_MARKERS}

    @property
    def item_ref(self) -> str:
        return f"chat:{self.key}/{self.number}"

    @property
    def second_ref(self) -> str:
        return f"chat:{self.key}/2"

    @property
    def forbidden(self) -> tuple[str, ...]:
        """Strings no answer to somebody outside may hold: the markers, the refs and the pages of the chats."""
        pages = (f"/conversations/chat/{n}/" for n in (1, 2))
        return (*MARKERS.values(), self.item_ref, self.second_ref, *pages)

    def fields(self) -> dict[str, Any]:
        """The values a surface's path or params may name."""
        day = NOW.date()
        return {
            "key": self.key,
            "other": self.world.other.key,
            "n": self.number,
            "source": self.source["id"],
            "external_chat": CHAT_ID,
            "client_key": CLIENT_KEY,
            "since": (day - timedelta(days=7)).isoformat(),
            "until": (day + timedelta(days=7)).isoformat(),
            "day": day.isoformat(),
            "now": (NOW + timedelta(hours=1)).isoformat(),
            "assignee": self.world.user("participant").id,
            # The kinds of a request's dialog: values, so that the paths are those of the one route.
            **{f"to_{kind}": kind for kind in DIALOGS},
            **self.ids,
        }

    def removal(self) -> tuple[UpdateBase, ...]:
        """What deletes the restricted chats, with what core keeps about them."""
        return (
            delete(PassageLink).where(PassageLink.conversation_id.in_(self.chat_ids)),
            delete(Notification).where(Notification.conversation_id.in_(self.chat_ids)),
            delete(Conversation).where(Conversation.id.in_(self.chat_ids)),
        )

    def opening(self) -> tuple[UpdateBase, ...]:
        """What opens the restricted chats to the project."""
        return (update(Conversation).where(Conversation.id.in_(self.chat_ids)).values(access="project"),)


async def build_chat_leak_world(client: AsyncClient, db: AsyncSession, prefix: str = "CLK") -> ChatLeakWorld:
    """The world of the module docstring; the caller has switched the AI off (``no_ai_instance``)."""
    await forget_audit_throttle()
    world = await build_request_world(db, f"{prefix}{WORKER_SUFFIX.upper()}")
    await _more_readers(db, world)
    source = await with_staff(client, db, world, name="Helper bot")
    chat = await _restricted(db, source, CHAT_ID, MARKERS["title"])
    ids = await _visible_items(db, world)
    ids |= await _messages(client, db, world, source)
    await _links_and_people(client, db, world, source, ids)
    second = await _second_chat(client, db, world, source)
    await _open_chat(client, db, world, source, ids)
    ids |= await _requests(client, db, world, chat)
    chat_ids = (chat.id, second.id)
    notifications = await _reminders(db, world, chat)
    feeds = {}
    for name in {r.who for r in READERS if r.who is not None} - SECOND_KEYS:
        _feed, feeds[name] = await make_feed(db, world.user(name), kinds=["requests"])
    world.user("deactivated").status = "deactivated"
    await db.commit()
    ids |= await _row_ids(db, world, chat, ids["request"])
    return ChatLeakWorld(world, source, ids, chat_ids, feeds, notifications, db)


async def _row_ids(db: AsyncSession, world: World, chat: Conversation, request_id: int) -> dict[str, Any]:
    """What a write names: rows of the chat by id, and the versions they are at."""
    await db.refresh(chat)
    of_chat = {
        "speaker": select(func.min(Speaker.id)).where(Speaker.conversation_id == chat.id),
        "link": select(func.min(PassageLink.id)).where(PassageLink.conversation_id == chat.id),
        "suggestion": select(func.min(RequestSuggestion.id)).where(RequestSuggestion.conversation_id == chat.id),
        "topic": select(Thread.id).where(Thread.conversation_id == chat.id, Thread.title == MARKERS["topic"]),
        "dismissed": select(Request.id).where(Request.conversation_id == chat.id, Request.status == "dismissed"),
        "dismissed_lock": select(Request.lock_version).where(
            Request.conversation_id == chat.id, Request.status == "dismissed"
        ),
        "request_lock": select(Request.lock_version).where(Request.id == request_id),
        "answer_lock": select(Passage.lock_version).where(
            Passage.kind == chat.kind, Passage.conversation_id == chat.id, Passage.number == 4
        ),
    }
    found = {name: await db.scalar(stmt) for name, stmt in of_chat.items()}
    assert all(value is not None for value in found.values()), found
    return {**found, "lock_version": chat.lock_version, "tracker": world.issues["Open"].tracker_id}


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


async def _role(db: AsyncSession, world: World, name: str) -> Role:
    return (await db.execute(select(Role).where(Role.name == f"{world.prefix} {name}"))).scalar_one()


async def _more_readers(db: AsyncSession, world: World) -> None:
    """The readers the request world lacks; everybody in the project reads its wiki, editors manage its clients."""
    editor, viewer = await _role(db, world, "Editor"), await _role(db, world, "Viewer")
    editor.permissions = [*editor.permissions, "manage_clients"]
    viewer.permissions = [*viewer.permissions, "view_wiki"]
    issues_only = await _role(db, world, "Issues only")
    issues_only.permissions = [*issues_only.permissions, "view_wiki"]
    low = world.prefix.lower()

    async def add(name: str, role: Role, works_for: str | None = None, *, account: bool = True) -> None:
        person = world.user(works_for).id if works_for else None
        made = (
            ServiceAccountFactory.build(login=f"{low}_{name}", display_name=name, works_for_id=person, status="active")
            if account
            else UserFactory.build(login=f"{low}_{name}", display_name=name, status="active")
        )
        db.add(made)
        await db.flush()
        await join(db, made, world.project, role)
        _key, raw = await ApiKeyService().create_key(db, made.id, f"{low}-{name}", check_scope_access=False)
        world.users[name], world.keys[name] = made, raw

    await add("deactivated", viewer, account=False)
    chats_only = Role(name=f"{world.prefix} Chats only", permissions=["view_conversations"], issues_visibility="all")
    db.add(chats_only)
    await db.flush()
    await add("chats_only", chats_only, account=False)
    await add("autonomous", editor)
    for person in ("participant", "manager", "issues_only", "deactivated"):
        await add(f"agent_for_{person}", editor, person)
    await add("autonomous_outside", editor)
    await add("admin_for_manager", editor, "manager")
    world.user("admin_for_manager").is_admin = True
    for name, person in (("participant_scoped", "participant"), ("admin_scoped", "admin")):
        same = world.user(person)
        _key, raw = await ApiKeyService().create_key(
            db, same.id, f"{low}-{name}", scopes={"projects": [world.other.id]}, check_scope_access=False
        )
        world.users[name], world.keys[name] = same, raw
    await db.commit()
    clear_role_cache(db)


async def _restricted(db: AsyncSession, source: dict, chat_id: str, title: str) -> Conversation:
    chat = await conversation_of(db, source, chat_id)
    assert chat is not None and chat.access == "members"
    chat.title = title
    await db.commit()
    return chat


# ---------------------------------------------------------------------------
# What everybody in the project sees
# ---------------------------------------------------------------------------


async def _visible_items(db: AsyncSession, world: World) -> dict[str, Any]:
    issue = await add_issue(db, world, "Open")
    issue.subject = f"Hosted export rollout {OPEN_MARKER}"
    page, _content = await WikiService().create_page(
        db, world.project.id, f"Export notes {OPEN_MARKER}", f"## Overview\nNotes {OPEN_MARKER}", world.user("manager")
    )
    world.project.settings = {**(world.project.settings or {}), "graph_people_edges": ["conversation_speaker"]}
    await db.commit()
    return {"issue": f"{world.project.key}-{issue.sequence_number}", "wiki": str(page.slug)}


async def _client(db: AsyncSession, key: str, name: str, chat: Conversation, project_id: int) -> Client:
    row = Client(key=key, name=name, home_project_id=project_id)
    db.add(row)
    await db.flush()
    db.add(ClientProject(client_id=row.id, project_id=project_id))
    chat.client_id = row.id
    await db.commit()
    return row


# ---------------------------------------------------------------------------
# The chats
# ---------------------------------------------------------------------------


def _customer() -> dict[str, str]:
    return {
        "external_user_id": MARKERS["account"],
        "display_name": MARKERS["speaker"],
        "username": MARKERS["username"],
    }


async def _send(client: AsyncClient, world: World, source: dict, *events: dict, chat_id: str = CHAT_ID) -> None:
    resp = await call(client, world, "bot", "POST", chat_url(source, "events/", chat_id), json={"events": list(events)})
    assert resp.status_code == 200, resp.text
    assert {row["result"] for row in resp.json()["results"]} <= {"stored", "updated"}, resp.text


async def _messages(client: AsyncClient, db: AsyncSession, world: World, source: dict) -> dict[str, Any]:
    """Messages 1 to 4: linked and with a file, edited, hidden in part, answered by staff; then one a reader."""
    who = _customer()
    voice = {
        "kind": "voice",
        "filename": f"{MARKERS['filename']}.ogg",
        "text": f"{MARKERS['transcript']} and the night crew",
    }
    topic = {"external_id": "deliveries"}
    hidden = f"The gate code is {REDACTED} for the night crew."
    staff = {"external_user_id": STAFF, "display_name": "Alex Rivera"}
    await _send(
        client,
        world,
        source,
        said("1", f"{MARKERS['message']} the export fails since Monday.", minute=1, sender=who, attachments=[voice]),
        said("2", f"{MARKERS['revision']} is what we want.", minute=2, sender=who, thread=topic),
        said("3", hidden, minute=3, sender=who, thread={"external_id": "gate"}),
        said("4", "Noted, thank you.", minute=4, sender=staff, thread={"external_id": "gate"}),
        *(
            said(f"for-{name}", "Can you look at it today?", minute=10 + n, sender=who, thread={"external_id": name})
            for n, name in enumerate(_ASSIGNEES)
        ),
    )
    await _send(client, world, source, said("2", "Never mind.", minute=2, sender=who, thread=topic, version=1))
    # A source's titles of topics are not taken today; the column and the answers have them.
    await db.execute(update(Thread).where(Thread.external_thread_id == "deliveries").values(title=MARKERS["topic"]))
    await db.commit()
    [row] = [p for p in await stored(db, source) if p.number == 3]
    await redact(client, world, await in_chat(db, world, source, "passages/3/redact/"), row, REDACTED)
    return {"message": 1, "edited": 2, "answer": 4}


async def _links_and_people(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, ids: dict[str, Any]
) -> None:
    for target in (ids["issue"], f"wiki:{world.project.key}/{ids['wiki']}"):
        linked = await link_to(client, db, world, source, 1, target)
        assert linked.status_code == 201, linked.text
    mapped = await map_to(client, db, world, source, MARKERS["account"], external_name=MARKERS["participant"])
    assert mapped.status_code == 200, mapped.text
    participant = await db.scalar(
        select(ExternalParticipant.id).where(ExternalParticipant.name == MARKERS["participant"])
    )
    assert participant is not None
    ids["participant"] = int(participant)


async def _join_roster(db: AsyncSession, world: World, chat: Conversation) -> None:
    db.add_all(
        ConversationMember(conversation_id=chat.id, user_id=world.user(name).id, role="member", origin="person")
        for name in ROSTER
    )
    await db.commit()


async def _second_chat(client: AsyncClient, db: AsyncSession, world: World, source: dict) -> Conversation:
    await connect(client, world, source, chat_id=SECOND_CHAT)
    chat = await _restricted(db, source, SECOND_CHAT, MARKERS["second"])
    row = await _client(db, CLIENT_MARKERS["client_key"], CLIENT_MARKERS["client"], chat, world.project.id)
    row.notes = CLIENT_MARKERS["client_notes"]
    await db.commit()
    await _join_roster(db, world, chat)
    await _send(client, world, source, said("s1", "Any news?", minute=5, sender=_customer()), chat_id=SECOND_CHAT)
    return chat


async def _open_chat(client: AsyncClient, db: AsyncSession, world: World, source: dict, ids: dict[str, Any]) -> None:
    await connect(client, world, source, chat_id=OPEN_CHAT, access="project")
    chat = await conversation_of(db, source, OPEN_CHAT)
    assert chat is not None and chat.access == "project"
    chat.title = f"Open chat {OPEN_MARKER}"
    first = await conversation_of(db, source, CHAT_ID)
    assert first is not None
    client_row = await _client(db, CLIENT_KEY, "ACME Retail", first, world.project.id)
    chat.client_id = client_row.id
    ids["client"] = client_row.id
    ids["second_client"] = await db.scalar(select(Client.id).where(Client.key == CLIENT_MARKERS["client_key"]))
    await db.commit()
    sam = {"external_user_id": "777", "display_name": "Sam Lee"}
    words = f"{OPEN_MARKER} is what the open chat says."
    # Hours after the restricted chats: were their requests in "Oldest waits", it would be hours longer, which no
    # tolerance for the time between two answers hides (leak_harness.alike).
    await _send(client, world, source, said("o1", words, minute=240, sender=sam), chat_id=OPEN_CHAT)


# ---------------------------------------------------------------------------
# Requests and what people were told of them
# ---------------------------------------------------------------------------

#: Whose request each further message of the chat becomes: every reader's own list has something to lose.
_ASSIGNEES = tuple(sorted({str(r.who) for r in READERS if r.who is not None} - {*SECOND_KEYS, "admin"}))
#: Open requests of the restricted chats: one for each assignee, and the message of chat 2.
RESTRICTED_OPEN = len(_ASSIGNEES) + 1


async def _requests(client: AsyncClient, db: AsyncSession, world: World, chat: Conversation) -> dict[str, Any]:
    """The roster joins the chat, one request is dismissed with a reason, each other is somebody's."""
    await _join_roster(db, world, chat)
    rows = {r["first_number"]: r for r in await listed(client, world, query="?conversation=1&limit=100")}
    dismissed = await act(client, world, "author", rows[2], "dismiss", reason=MARKERS["reason"])
    assert dismissed.status_code == 200, dismissed.text
    # Not over REST: it lets nobody be the assignee who may not open the chat, and these were once able to.
    for number, name in enumerate(_ASSIGNEES, start=5):
        await db.execute(
            update(Request).where(Request.id == rows[number]["id"]).values(assignee_id=world.user(name).id)
        )
    await db.commit()
    suggested = {"items": [{"kind": "no_reply_needed", "passage_numbers": [5], "quote": "Can you look at it"}]}
    url = f"/api/v1/projects/{world.project.key}/conversations/chat/1/request-suggestions/"
    made = await call(client, world, "autonomous", "POST", url, json=suggested)
    assert made.status_code == 200 and made.json()["items"][0]["status"] == "proposed", made.text
    return {"request": rows[5]["id"], "thread": rows[5]["thread_id"]}


async def _reminders(db: AsyncSession, world: World, chat: Conversation) -> dict[str, int]:
    """Remind the readers inside, then give everybody else the row they would have got while they were inside."""
    await chat_request_reminders.sweep(db, datetime.now(UTC))
    # The sweep empties its session after each chat: the rows this fixture holds go back into it.
    db.add_all({world.project, world.other, *world.users.values(), *world.issues.values(), chat})
    await db.commit()
    [original] = await db.scalars(
        select(Notification).where(
            Notification.conversation_id == chat.id, Notification.user_id == world.user("author").id
        )
    )
    columns = {c.key: getattr(original, c.key) for c in Notification.__table__.columns if c.key != "id"}
    held = {
        row.user_id for row in await db.scalars(select(Notification).where(Notification.conversation_id == chat.id))
    }
    for name in _ASSIGNEES:
        if world.user(name).id not in held:
            db.add(Notification(**{**columns, "user_id": world.user(name).id}))
    await db.commit()
    rows = await db.scalars(select(Notification).where(Notification.conversation_id == chat.id))
    of_user = {row.user_id: row.id for row in rows}
    return {name: of_user[world.user(name).id] for name in _ASSIGNEES}
