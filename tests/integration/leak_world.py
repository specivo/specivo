"""The canary world of the meetings leak suite: one restricted meeting whose every field carries a canary string.

Not a test module. ``build_canary_world`` makes, over REST as non-admin users
(the same entry points a client reaches), a project with a restricted
meeting (``visibility=participants``) that holds:

- a title, a location, an agenda, notes, a guest, a speaker label, a passage
  (with a glossary term and an issue key in its text), a passage that was
  edited (so a revision keeps the old words), a passage that is the source of
  a decision, an action item, a recording and an excerpt, each with a unique
  ``CANARY-...`` string (see :data:`CANARIES`);
- links to an issue and a wiki page that every member of the project may open,
  a passage link to each, a decision sourced from a passage, an action item;
- a place in a meeting series, a notification for each participant and a
  calendar feed for the readers who have one.

The readers (:data:`READERS`) are the cast of the leak test plan: a
participant, a project manager with every permission who is not a participant,
a member without ``view_meetings``, a member of another project only, an
anonymous visitor, a project-limited key (of a non-participant and of a
participant), and agents: a participant service account working for a
non-participant (``S``), one working for a participant (``T``), a
non-participant account working for a participant, and an autonomous
participant account.

A *source registration* (:class:`LeakSource`) is what a new source of
restricted content (chats, mail, external items) adds to run the same sweep:
a fixture builder, the canary strings it plants and the readers who may and
may not see them. Meetings is the first one (:data:`MEETINGS_SOURCE`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.api import TranscriptReviewService
from specivo.conversations.schemas.transcript_review import PassageRedactIn
from specivo.core.config import get_settings
from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.notification import Notification
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services import acting_principal, attachment_service, meeting_media_probe
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.fixtures import meeting_media as samples
from tests.integration.feed_helpers import make_feed
from tests.integration.meeting_outcomes_world import (
    add_item,
    build_outcomes_world,
    curated_concept,
    mark_decision,
)
from tests.integration.meeting_world import World, add_issue, call, create_meeting, join
from tests.integration.passage_link_helpers import RuleRuns, link, vtt

#: Every canary string planted in the restricted meeting; none may reach a reader who may not open it.
CANARIES: dict[str, str] = {
    "title": "CANARY-TITLE-7f3a",
    "location": "CANARY-LOCATION-7f3a",
    "agenda": "CANARY-AGENDA-7f3a",
    "notes": "CANARY-NOTES-7f3a",
    "guest": "CANARY-GUEST-7f3a",
    "speaker": "CANARY-SPEAKER-7f3a",
    "passage": "CANARY-PASSAGE-7f3a",
    "revision": "CANARY-REVISION-7f3a",
    "decision": "CANARY-DECISION-7f3a",
    "action": "CANARY-ACTION-7f3a",
    "media": "CANARY-MEDIA-7f3a",
    "excerpt": "CANARY-EXCERPT-7f3a",
}
#: Words redacted from the transcript: in no response at all, for a participant and an administrator alike.
REDACTED = "CANARY-REDACTED-7f3a"
#: The words of the open (visible) issue, wiki page and decision: what every reader may still see.
OPEN_MARKER = "OPENMARK-91c2"

PARTICIPANTS = ("author", "participant", "deleter", "agent", "agent_for_deleter", "autonomous", "agent_for_admin")


@dataclass(frozen=True)
class Reader:
    """One kind of reader.

    ``who`` names the person in the world (and its key). ``web`` readers sign in with a session cookie
    (service accounts cannot: web pages do not accept API keys). ``may_open`` is the whole point:
    the sweep expects the canaries for these and nothing for the others.
    """

    name: str
    who: str | None
    may_open: bool
    web: bool = True
    api: bool = True
    note: str = ""
    #: False: only the strings that must be in no response at all are checked (an administrator).
    controls: bool = True


READERS: tuple[Reader, ...] = (
    Reader("participant", "participant", True, note="a participant"),
    Reader("author", "author", True, note="the author, a participant"),
    Reader("agent_T", "agent_for_deleter", True, web=False, note="T: participant account working for a participant"),
    Reader("autonomous", "autonomous", True, web=False, note="participant account working for nobody"),
    Reader("agent_admin", "agent_for_admin", True, web=False, note="participant account working for an administrator"),
    Reader("manager", "manager", False, note="every permission, not a participant"),
    Reader("member", "member", False, note="may view meetings, not a participant"),
    Reader("issues_only", "issues_only", False, note="no view_meetings"),
    Reader("outsider", "outsider", False, note="member of no project"),
    Reader("neighbour", "neighbour", False, note="member of another project only"),
    Reader("scoped_key", "scoped", False, web=False, note="editor whose key is limited to the other project"),
    Reader(
        "participant_scoped_key", "participant_scoped", False, web=False, note="a participant, key limited elsewhere"
    ),
    Reader("agent_S", "agent", False, web=False, note="S: participant account working for a non-participant"),
    Reader("agent_for_author", "agent_for_author", False, web=False, note="non-participant account for a participant"),
    Reader("anonymous", None, False, note="no credentials"),
    Reader("admin", "admin", True, controls=False, note="an administrator: only the redacted words are checked"),
)


@dataclass
class CanaryWorld:
    """The built fixture: the world, the meeting and handles to every object a surface names."""

    world: World
    number: int
    media_number: int
    issue_ref: str
    issue2_ref: str
    wiki_slug: str
    decision_number: int
    series_id: int
    concept_id: int
    excerpt_id: int
    guest_id: int
    attachment_id: int
    action_item_id: int
    series_occurrence: str
    passages: dict[str, int]
    feeds: dict[str, str] = field(default_factory=dict)
    #: The id of each reader's own notification about the meeting (by ``who``).
    notifications: dict[str, int] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return str(self.world.project.key)

    @property
    def meeting_ref(self) -> str:
        return f"meeting:{self.key}/{self.number}"

    @property
    def forbidden(self) -> tuple[str, ...]:
        """Strings no non-reader's response may contain."""
        return (*CANARIES.values(), self.meeting_ref, f"meeting:{self.key}/{self.media_number}")

    def fields(self) -> dict[str, Any]:
        """The values a surface's path or params may name."""
        return {
            "key": self.key,
            "n": self.number,
            "mn": self.media_number,
            "issue": self.issue_ref,
            "wiki": self.wiki_slug,
            "decision": self.decision_number,
            "series": self.series_id,
            "concept": self.concept_id,
            "excerpt": self.excerpt_id,
            "guest": self.guest_id,
            "attachment": self.attachment_id,
            "item": self.action_item_id,
            "occurrence": self.series_occurrence,
            "other": self.world.other.key,
            "participant_id": self.world.user("participant").id,
        }


@dataclass(frozen=True)
class LeakSource:
    """A source of restricted content the sweep runs over every read surface.

    A new source (chats, mail, external items) registers one of these and its own surfaces; no new test
    module is needed. ``build`` makes the fixture, ``readers`` are the cast, ``canaries`` the strings that
    must stay hidden from the readers who may not open the restricted item.
    """

    name: str
    build: Callable[..., Awaitable[CanaryWorld]]
    readers: tuple[Reader, ...]
    canaries: dict[str, str]


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> RuleRuns:
    return RuleRuns(monkeypatch)


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    return target


def cookies_of(user: User) -> dict[str, str]:
    """The session cookie of a signed-in person."""
    return {"access_token": _make_access_token(user, get_settings())}


async def _extra_readers(db: AsyncSession, w: World) -> None:
    """The readers :func:`build_outcomes_world` lacks: a neighbour, an autonomous account, a scoped participant."""
    viewer = (await db.execute(select(Role).where(Role.name == f"{w.prefix} Viewer"))).scalar_one()
    editor = (await db.execute(select(Role).where(Role.name == f"{w.prefix} Editor"))).scalar_one()
    low = w.prefix.lower()
    neighbour = UserFactory.build(login=f"{low}_neighbour", display_name=f"{w.prefix} neighbour", status="active")
    autonomous = ServiceAccountFactory.build(
        login=f"{low}_autonomous", display_name=f"{w.prefix} autonomous", status="active"
    )
    for_admin = ServiceAccountFactory.build(
        login=f"{low}_agent_admin", display_name=f"{w.prefix} agent for admin", status="active",
        works_for_id=w.user("admin").id,
    )  # fmt: skip
    db.add_all([neighbour, autonomous, for_admin])
    await db.flush()
    await join(db, neighbour, w.other, viewer)
    await join(db, autonomous, w.project, editor)
    await join(db, for_admin, w.project, editor)
    w.users["neighbour"], w.users["autonomous"], w.users["agent_for_admin"] = neighbour, autonomous, for_admin
    service = ApiKeyService()
    for name in ("neighbour", "autonomous", "agent_for_admin"):
        _key, raw = await service.create_key(
            db, w.user(name).id, f"{low}-{name}", scopes=None, check_scope_access=False
        )
        w.keys[name] = raw
    # A participant's key limited to the other project: it reaches nothing of this one.
    _key, raw = await service.create_key(
        db, w.user("participant").id, f"{low}-participant-scoped", scopes={"projects": [w.other.id]},
        check_scope_access=False,
    )  # fmt: skip
    w.keys["participant_scoped"] = raw
    w.users["participant_scoped"] = w.user("participant")
    await db.commit()
    clear_role_cache(db)


async def build_canary_world(
    client: AsyncClient, db: AsyncSession, rules: RuleRuns, prefix: str = "LKS"
) -> CanaryWorld:
    """The canary world (see the module docstring); needs the ``rules`` and ``upload_dir`` fixtures."""
    w = await build_outcomes_world(db, prefix)
    # Every project member may read the wiki, so the hidden ones can open the page the meeting is linked to;
    # the recorder role also manages the glossary (a surface only its managers may call).
    for role_name, extras in (
        (f"{prefix} Viewer", ["view_wiki"]),
        (f"{prefix} Recorder", ["manage_glossary"]),
        (f"{prefix} Deleter", ["add_issues", "manage_decisions"]),
    ):
        role = (await db.execute(select(Role).where(Role.name == role_name))).scalar_one()
        role.permissions = [*role.permissions, *extras]
    await db.commit()
    clear_role_cache(db)
    await _extra_readers(db, w)
    key = w.project.key
    c = CANARIES

    issue = await add_issue(db, w, "Open")
    issue.subject = f"Hosted export rollout {OPEN_MARKER}"
    await db.commit()
    issue_ref = f"{key}-{issue.sequence_number}"
    issue2 = await add_issue(db, w, "Second")
    issue2.subject = f"Second follow-up {OPEN_MARKER}"
    await db.commit()
    issue2_ref = f"{key}-{issue2.sequence_number}"
    page, _content = await WikiService().create_page(
        db, w.project.id, f"Export notes {OPEN_MARKER}", f"## Overview\nNotes {OPEN_MARKER}", w.user("manager")
    )
    await db.commit()
    wiki_slug = str(page.slug)
    concept = await curated_concept(client, w, "Single sign-on", "SSO")

    # The series first: the restricted meeting is one of its occurrences.
    series_url = f"/api/v1/projects/{key}/meeting-series/"
    series = await call(
        client, w, "author", "POST", series_url,
        json={
            "name": "Platform sync",
            "dtstart": "2026-11-30T10:00:00",
            "timezone": "Asia/Bangkok",
            "recurrence": {"freq": "weekly", "byday": ["MO"]},
            "topics": [],
        },
    )  # fmt: skip
    assert series.status_code == 201, series.text
    series_id = int(series.json()["id"])
    occurrence = "2026-11-30T03:00:00Z"
    made = await call(
        client, w, "author", "POST", f"{series_url}{series_id}/occurrences/", json={"occurrence_at": occurrence}
    )
    assert made.status_code in (200, 201), made.text
    number = int(made.json()["number"])
    detail = await call(client, w, "author", "GET", f"{w.base}{number}/")
    patched = await call(
        client, w, "author", "PATCH", f"{w.base}{number}/",
        json={
            "lock_version": detail.json()["lock_version"],
            "title": f"{c['title']} board review",
            "location": c["location"],
            "agenda": f"{c['agenda']} budget",
            "notes": f"{c['notes']} summary",
            "visibility": "participants",
        },
    )  # fmt: skip
    assert patched.status_code == 200, patched.text
    resp = await call(
        client, w, "author", "PUT", f"{w.base}{number}/participants/",
        json={"participants": [{"user_id": w.user(n).id} for n in PARTICIPANTS] + [{"external_name": c["guest"]}]},
    )  # fmt: skip
    assert resp.status_code == 200, resp.text

    cues = (
        (c["speaker"], f"{c['passage']} we discuss SSO and {issue_ref} before the export."),
        ("Alex Kim", f"{c['decision']} we go with the hosted export."),
        ("Alex Kim", f"{c['action']} send the export sample on Friday."),
        ("Alex Kim", f"{c['revision']} first draft of the plan."),
        ("Alex Kim", f"{c['excerpt']} closing words, see {issue2_ref}."),
        ("Alex Kim", f"Before the break, {REDACTED} was said."),
    )
    files = {"file": ("call.vtt", vtt(*cues), "text/vtt")}
    imported = await call(client, w, "author", "POST", f"{w.base}{number}/transcript/", files=files)
    assert imported.status_code == 201, imported.text
    await rules.run(db)

    # An edited passage keeps its old words in the history.
    current = (await call(client, w, "author", "GET", f"{w.base}{number}/passages/")).json()["items"]
    fourth = next(p for p in current if p["number"] == 4)
    edited = await call(
        client, w, "author", "PATCH", f"{w.base}{number}/passages/4/",
        json={"lock_version": fourth["lock_version"], "text": "The plan was rewritten."},
    )  # fmt: skip
    assert edited.status_code == 200, edited.text

    # Links to things every member may open, and outcomes sourced from passages.
    linked = await call(client, w, "author", "POST", f"{w.base}{number}/links/", json={"target": issue_ref})
    assert linked.status_code == 201, linked.text
    # Passage 1 names the issue key: the rule has linked it. Passage 2 is linked to the page by hand.
    wiki_link = await link(client, w, "author", number, 2, f"wiki:{key}/{wiki_slug}")
    assert wiki_link.status_code == 201, wiki_link.text
    decided = await mark_decision(
        client, w, "author", number, 2,
        title=f"Hosted export first {OPEN_MARKER}", statement=f"Use the export {OPEN_MARKER}",
    )  # fmt: skip
    assert decided.status_code == 201, decided.text
    # The decision is linked to the open issue too: the issue page's "Decisions" block lists it.
    tied = await call(
        client, w, "author", "POST", f"/api/v1/projects/{key}/decisions/{decided.json()['number']}/links/",
        json={"target": issue_ref, "link_type": "relates"},
    )  # fmt: skip
    assert tied.status_code == 201, tied.text
    item = await add_item(client, w, "author", number, 3, text=f"{c['action']} send the sample")
    assert item.status_code == 201, item.text
    excerpt = await call(client, w, "author", "POST", f"{w.base}{number}/excerpts/", json={"parts": [{"from": 5}]})
    assert excerpt.status_code == 201, excerpt.text
    # The knowledge report names an open action item without an issue once it is three days old.
    await db.execute(
        update(MeetingActionItem)
        .where(MeetingActionItem.id == int(item.json()["id"]))
        .values(created_at=datetime.now(UTC) - timedelta(days=4))
    )
    await db.commit()

    speakers = await call(client, w, "author", "GET", f"{w.base}{number}/speakers/")
    speaker = next(s for s in speakers.json()["items"] if s["label"] == c["speaker"])
    mapped = await call(
        client, w, "author", "PATCH", f"{w.base}{number}/speakers/{speaker['id']}/",
        json={"user_id": w.user("participant").id},
    )  # fmt: skip
    assert mapped.status_code == 200, mapped.text
    w.project.settings = {**(w.project.settings or {}), "graph_people_edges": ["meeting_speaker"]}
    await db.commit()

    # A redaction is a signed-in person's act (API keys are refused), so it runs through the service.
    row = await db.scalar(select(Meeting).where(Meeting.project_id == w.project.id, Meeting.number == number))
    assert row is not None
    with acting_principal.signed_in(w.user("author").id):
        await TranscriptReviewService().redact(
            db, await conversations.get(db, row.conversation_id), 6, PassageRedactIn(), w.user("author")
        )
    await db.commit()
    # The recording lives on a second restricted meeting: a redaction makes a recording unplayable for
    # everyone but administrators, so the first meeting cannot carry both.
    second = await create_meeting(
        client, w, "author", title=f"{c['title']} recorded call", visibility="participants",
        participants=[{"user_id": w.user(n).id} for n in PARTICIPANTS],
    )  # fmt: skip
    media_number = int(second["number"])
    files = {"file": (f"{c['media']}.mp3", samples.mp3(), "audio/mpeg")}
    media = await call(client, w, "author", "POST", f"{w.base}{media_number}/media/", files=files)
    assert media.status_code == 201, media.text
    second_row = await db.scalar(
        select(Meeting).where(Meeting.project_id == w.project.id, Meeting.number == media_number)
    )
    assert second_row is not None
    attachment_id = await db.scalar(
        select(Attachment.id).where(Attachment.container_type == "Meeting", Attachment.container_id == second_row.id)
    )
    assert attachment_id, "the recording is stored as an attachment of the meeting"
    # An open meeting next to it, so a list counts one more for who may open the restricted one.
    await create_meeting(client, w, "author", title=f"Weekly planning {OPEN_MARKER}")
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == w.project.id, Meeting.number == number))
    assert meeting is not None
    guest = await call(
        client, w, "participant", "GET", f"/api/v1/projects/{key}/external-participants/", params={"q": "canary"}
    )
    assert guest.status_code == 200 and guest.json()["total_count"] == 1, guest.text
    passage_ids: dict[str, int] = {}
    for n in range(1, 6):
        row = await conversations.passage_by_number(db, meeting.conversation_id, conversations.KIND_MEETING, n)
        assert row is not None
        passage_ids[str(n)] = row.id
    notifications: dict[str, int] = {}
    for name in ("participant", "agent_for_deleter", "autonomous", "agent", "deleter", "agent_for_admin"):
        found = await db.scalar(
            select(Notification.id)
            .where(Notification.user_id == w.user(name).id, Notification.kind == "meeting")
            .order_by(Notification.id)
        )
        if found is not None:
            notifications[name] = int(found)
    assert {"participant", "agent"} <= notifications.keys(), notifications
    feeds = {}
    for name in ("participant", "member", "manager", "issues_only"):
        _feed, token = await make_feed(db, w.user(name), kinds=["meetings"])
        feeds[name] = token
    return CanaryWorld(
        world=w,
        number=number,
        media_number=media_number,
        issue_ref=issue_ref,
        issue2_ref=issue2_ref,
        wiki_slug=wiki_slug,
        decision_number=int(decided.json()["number"]),
        series_id=series_id,
        concept_id=int(concept["id"]),
        excerpt_id=int(excerpt.json()["id"]),
        guest_id=int(guest.json()["items"][0]["id"]),
        attachment_id=int(attachment_id),
        action_item_id=int(item.json()["id"]),
        series_occurrence=occurrence,
        passages=passage_ids,
        feeds=feeds,
        notifications=notifications,
        users=w.users,
    )


MEETINGS_SOURCE = LeakSource("meetings", build_canary_world, READERS, CANARIES)

__all__ = [
    "CANARIES",
    "MEETINGS_SOURCE",
    "OPEN_MARKER",
    "REDACTED",
    "READERS",
    "CanaryWorld",
    "LeakSource",
    "Reader",
    "create_meeting",
]
