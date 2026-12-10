"""The meetings world (``meeting_world``) with a role that records outcomes, shared by the meeting outcome tests.

On top of ``build_world``: a Recorder role (view issues, wiki and meetings,
manage meetings and decisions, add and edit issues) for ``author``,
``member``, ``agent`` (works for ``member``) and ``agent_for_author``. So:

- ``author`` records outcomes and is a participant of every meeting here;
- ``participant`` (Viewer) is a participant of the restricted meeting and
  may change nothing;
- ``member`` records outcomes but is no participant of the restricted one;
  ``agent`` is made a participant there, so only its person stops it;
- ``meeting_only`` manages meetings but may neither manage decisions nor add issues;
- ``outsider`` belongs to no project.

Meetings are made through REST with a transcript (``import_transcript``);
the glossary rule runs in-process (``RuleRuns``). No AI provider is
configured: nothing here can call a model.
"""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.services.permission_service import clear_role_cache
from tests.integration.meeting_world import World, _role, build_world, call, create_meeting
from tests.integration.passage_link_helpers import import_transcript

RECORDER = [
    "view_issues",
    "edit_issues",
    "add_issues",
    "view_wiki",
    "view_meetings",
    "manage_meetings",
    "manage_decisions",
]
RECORDERS = ("author", "member", "agent", "agent_for_author")

SECRET = "Harbour acquisition briefing"
OPEN_TITLE = "Weekly planning"
CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "We go with the hosted export for the first release."),
    ("Alex Kim", "Send the export sample to the partner by Friday."),
    ("Nok Sriwan", "The SSO rollout slipped by a week."),
)


async def build_outcomes_world(db: AsyncSession, prefix: str) -> World:
    world = await build_world(db, prefix)
    role = await _role(db, f"{prefix} Recorder", RECORDER)
    for name in RECORDERS:
        member = await db.scalar(
            select(Member).where(Member.project_id == world.project.id, Member.user_id == world.user(name).id)
        )
        assert member is not None
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return world


async def meeting(
    client: AsyncClient,
    world: World,
    *,
    restricted: bool,
    cues: tuple[tuple[str, str], ...] = CUES,
    **fields: Any,
) -> int:
    """A meeting with a transcript; a restricted one has ``author``, ``participant`` and ``agent`` as participants."""
    if restricted:
        fields = {
            "title": SECRET,
            "visibility": "participants",
            "participants": [{"user_id": world.user(n).id} for n in ("author", "participant", "agent")],
            **fields,
        }
    else:
        fields = {"title": OPEN_TITLE, **fields}
    number = int((await create_meeting(client, world, **fields))["number"])
    resp = await import_transcript(client, world, number, *cues)
    assert resp.status_code == 201, resp.text
    return number


def items_path(world: World, number: int) -> str:
    return f"{world.base}{number}/action-items/"


def decision_path(world: World, number: int) -> str:
    return f"{world.base}{number}/decisions/"


def _selection(passage: int | None, body: dict[str, Any]) -> dict[str, Any]:
    """*body* with passage *passage* as a one-part selection, unless it names parts or an excerpt itself."""
    if passage is None or "parts" in body or "excerpt_id" in body:
        return body
    return {"parts": [{"from": passage}], **body}


async def mark_decision(
    client: AsyncClient, world: World, who: str, number: int, passage: int | None, **body: Any
) -> Response:
    payload = {
        "title": "Hosted export first",
        "statement": "The first release uses the hosted export.",
        **_selection(passage, body),
    }
    return await call(client, world, who, "POST", decision_path(world, number), json=payload)


async def add_item(
    client: AsyncClient, world: World, who: str, number: int, passage_number: int | None = None, **body: Any
) -> Response:
    payload = {"text": "Send the export sample", **_selection(passage_number, body)}
    return await call(client, world, who, "POST", items_path(world, number), json=payload)


async def curated_concept(client: AsyncClient, world: World, name: str, *aliases: str) -> dict:
    """A curated concept of the world's project, created through REST by ``manager``; its JSON."""
    url = f"/api/v1/projects/{world.project.key}/glossary/"
    resp = await call(client, world, "manager", "POST", url, json={"name": name, "aliases": list(aliases)})
    assert resp.status_code == 201, resp.text
    return dict(resp.json())
