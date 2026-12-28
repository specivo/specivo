"""Comment edits, thread resolution, reactions and watchers by an agent acting for a person.

World: ``on_behalf_writes_world``. Each write is refused with 403
``on_behalf_of_not_permitted`` (audited, nothing stored) when the person the
agent works for could not make it: no permission under the write's own rule.
An issue (or a private note) out of the person's sight is hidden from the
agent like a missing one (404, nothing stored): reads bind an agent to its
person. The rule is the one the agent itself is held to, for the person:
"own" counts what the person wrote and what the agent wrote. An agent for a
member and an autonomous agent work as before; people signed in are not
affected.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.journal import Journal
from specivo.models.reaction import Reaction
from specivo.models.watcher import Watcher
from specivo.services.journal_service import JournalService
from tests.integration.on_behalf_rest import denied_by_own_rules, hidden, refused, send, stopped
from tests.integration.on_behalf_writes_world import World, build_world, grant, refusals, stored_issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Agents whose person may not make the write: no access to ``home``, a reader, cannot see ``seed``.
BARRED = ("for_priya", "for_dana", "for_omar")
#: Agents whose person may only look: refused where looking is not enough.
UNSEEING = ("for_priya", "for_omar")
#: Agents that keep working: one for a member, one for nobody.
ALLOWED = ("for_alex", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBC")


async def _comment(
    db: AsyncSession, w: World, who: str, notes: str, *, private: bool = False, written_for: str | None = None
) -> int:
    """A comment by *who* on ``seed``, written directly (no principal): its id.

    An agent's comment records the person it worked for (*written_for*, by
    default its current one), as one written through its key would.
    """
    seed = await stored_issue(db, w.seed_id)
    assert seed is not None
    journal = await JournalService().add_comment(db, seed, w.user(who), notes)
    journal.is_private = private
    journal.on_behalf_of_id = w.user(written_for).id if written_for else w.user(who).works_for_id
    await db.commit()
    return journal.id


async def _stored_journal(db: AsyncSession, journal_id: int) -> Journal:
    journal = await db.scalar(select(Journal).where(Journal.id == journal_id).execution_options(populate_existing=True))
    assert journal is not None
    return journal


def _journal_url(w: World, journal_id: int, tail: str = "") -> str:
    return f"/issues/{w.seed_key}/journals/{journal_id}/{tail}"


# ---------------------------------------------------------------------------
# Comment edit
# ---------------------------------------------------------------------------


async def _edit(client: AsyncClient, w: World, who: str, journal_id: int, notes: str):
    return await send(client, w, who, "PATCH", _journal_url(w, journal_id), data={"notes": notes})


@pytest.mark.parametrize("who", BARRED)
async def test_editing_its_own_comment_is_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await grant(db_session, w, who, "home", ["edit_own_notes"])  # the agent may, by its own rights
    if who == "for_omar":
        await grant(db_session, w, "omar", "home", ["edit_own_notes"])  # omar may edit, but cannot see seed
    journal_id = await _comment(db_session, w, who, "Agent text")
    refused_now = stopped(await _edit(client, w, who, journal_id, "Changed"), who, w.seed_key, "Seed")
    journal = await _stored_journal(db_session, journal_id)
    assert journal.notes == "Agent text" and journal.edited_at is None
    if refused_now:
        rows = await refusals(db_session, w.user(who))
        assert rows and rows[0].details["reason"] == "on_behalf_of_not_permitted"


@pytest.mark.parametrize("who", ALLOWED)
async def test_editing_its_own_comment_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await grant(db_session, w, who, "home", ["edit_own_notes"])
    await grant(db_session, w, "alex", "home", ["edit_own_notes"])
    journal_id = await _comment(db_session, w, who, "Agent text")
    resp = await _edit(client, w, who, journal_id, "Changed")
    assert resp.status_code == 200, resp.text
    assert (await _stored_journal(db_session, journal_id)).notes == "Changed"


async def test_the_persons_own_comment_counts_as_own_for_their_agent(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent edits by ``edit_notes``; its person by ``edit_own_notes`` on their own comment."""
    w = world
    await grant(db_session, w, "for_alex", "home", ["edit_notes"])
    await grant(db_session, w, "alex", "home", ["edit_own_notes"])
    journal_id = await _comment(db_session, w, "alex", "Alex text")
    resp = await _edit(client, w, "for_alex", journal_id, "Changed for alex")
    assert resp.status_code == 200, resp.text
    assert (await _stored_journal(db_session, journal_id)).notes == "Changed for alex"


async def test_somebody_elses_comment_needs_edit_notes_for_the_person_too(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await grant(db_session, w, "for_alex", "home", ["edit_notes"])
    await grant(db_session, w, "alex", "home", ["edit_own_notes"])
    journal_id = await _comment(db_session, w, "loner", "Loner text")
    refused(await _edit(client, w, "for_alex", journal_id, "Changed"))
    assert (await _stored_journal(db_session, journal_id)).notes == "Loner text"


async def test_a_comment_the_agent_wrote_for_somebody_else_is_not_its_new_persons_own(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``for_alex`` once worked for ``dana``: what it wrote then is not alex's to edit, read or react to."""
    w = world
    await grant(db_session, w, "for_alex", "home", ["edit_own_notes"])
    await grant(db_session, w, "alex", "home", ["edit_own_notes"])
    journal_id = await _comment(db_session, w, "for_alex", "Written for dana", written_for="dana")
    refused(await _edit(client, w, "for_alex", journal_id, "Changed"))
    assert (await _stored_journal(db_session, journal_id)).notes == "Written for dana"

    private_id = await _comment(db_session, w, "for_alex", "Private for dana", private=True, written_for="dana")
    hidden(await send(client, w, "for_alex", "POST", _journal_url(w, private_id, "reactions/heart/")))
    assert await _reactions(db_session, private_id) == []
    own_private = await _comment(db_session, w, "for_alex", "Private for alex", private=True)
    reaction_url = _journal_url(w, own_private, "reactions/heart/")
    hidden(await send(client, w, "for_alex", "POST", reaction_url))
    await grant(db_session, w, "alex", "home", ["view_private_notes"])
    resp = await send(client, w, "for_alex", "POST", reaction_url)
    assert resp.status_code == 200, resp.text


async def test_people_editing_comments_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await grant(db_session, w, "alex", "home", ["edit_own_notes"])
    journal_id = await _comment(db_session, w, "alex", "Alex text")
    resp = await _edit(client, w, "alex", journal_id, "Edited by alex")
    assert resp.status_code == 200, resp.text
    denied_by_own_rules(await _edit(client, w, "dana", journal_id, "Edited by dana"))
    assert (await _stored_journal(db_session, journal_id)).notes == "Edited by alex"


# ---------------------------------------------------------------------------
# Resolve and unresolve a thread
# ---------------------------------------------------------------------------


async def _resolve(client: AsyncClient, w: World, who: str, journal_id: int):
    return await send(client, w, who, "POST", _journal_url(w, journal_id, "resolve/"), json={"summary": "Done"})


async def _unresolve(client: AsyncClient, w: World, who: str, journal_id: int):
    return await send(client, w, who, "POST", _journal_url(w, journal_id, "unresolve/"))


async def _resolved_thread(db: AsyncSession, w: World) -> int:
    journal_id = await _comment(db, w, "alex", "A question")
    journal = await _stored_journal(db, journal_id)
    await JournalService().resolve_thread(db, journal_id, w.seed_id, w.user("alex"), "Answered")
    await db.commit()
    assert journal.is_resolved
    return journal_id


@pytest.mark.parametrize("who", BARRED)
async def test_resolving_a_thread_is_refused_when_the_person_may_not(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    journal_id = await _comment(db_session, w, "alex", "A question")
    stopped(await _resolve(client, w, who, journal_id), who, w.seed_key)
    assert not (await _stored_journal(db_session, journal_id)).is_resolved
    resolved_id = await _resolved_thread(db_session, w)
    stopped(await _unresolve(client, w, who, resolved_id), who, w.seed_key)
    assert (await _stored_journal(db_session, resolved_id)).is_resolved


@pytest.mark.parametrize("who", ALLOWED)
async def test_resolving_a_thread_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    journal_id = await _comment(db_session, w, "alex", "A question")
    resp = await _resolve(client, w, who, journal_id)
    assert resp.status_code == 200, resp.text
    journal = await _stored_journal(db_session, journal_id)
    assert journal.is_resolved and journal.resolved_by_id == w.user(who).id
    resp = await _unresolve(client, w, who, journal_id)
    assert resp.status_code == 204, resp.text
    assert not (await _stored_journal(db_session, journal_id)).is_resolved


async def test_the_person_resolves_as_the_issues_assignee(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``dana`` may not edit issues, but the assignee may resolve: so may her agent."""
    w = world
    seed = await stored_issue(db_session, w.seed_id)
    assert seed is not None
    seed.assigned_to_id = w.user("dana").id
    await db_session.commit()
    journal_id = await _comment(db_session, w, "alex", "A question")
    resp = await _resolve(client, w, "for_dana", journal_id)
    assert resp.status_code == 200, resp.text
    assert (await _stored_journal(db_session, journal_id)).is_resolved


async def test_people_resolving_threads_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    journal_id = await _comment(db_session, w, "alex", "A question")
    denied_by_own_rules(await _resolve(client, w, "dana", journal_id))
    resp = await _resolve(client, w, "alex", journal_id)
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Reactions
# ---------------------------------------------------------------------------


async def _reactions(db: AsyncSession, journal_id: int) -> list[tuple[int, str]]:
    rows = await db.execute(select(Reaction.user_id, Reaction.emoji).where(Reaction.journal_id == journal_id))
    return sorted((r.user_id, r.emoji) for r in rows)


@pytest.mark.parametrize("who", UNSEEING)
async def test_reactions_are_hidden_when_the_person_cannot_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    journal_id = await _comment(db_session, w, "alex", "Nice")
    hidden(await send(client, w, who, "POST", _journal_url(w, journal_id, "reactions/"), json={"emoji": "heart"}))
    hidden(await send(client, w, who, "POST", _journal_url(w, journal_id, "reactions/rocket/")))
    assert await _reactions(db_session, journal_id) == []

    db_session.add(Reaction(journal_id=journal_id, user_id=w.user(who).id, emoji="heart"))
    await db_session.commit()
    hidden(await send(client, w, who, "DELETE", _journal_url(w, journal_id, "reactions/heart/")))
    hidden(await send(client, w, who, "POST", _journal_url(w, journal_id, "reactions/heart/")))
    assert await _reactions(db_session, journal_id) == [(w.user(who).id, "heart")]


@pytest.mark.parametrize("who", [*ALLOWED, "for_dana"])
async def test_reactions_work_when_the_person_sees_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    """A reaction takes seeing the issue, for the agent and for its person: a reader's agent may react."""
    w = world
    journal_id = await _comment(db_session, w, "alex", "Nice")
    me = w.user(who).id
    resp = await send(client, w, who, "POST", _journal_url(w, journal_id, "reactions/"), json={"emoji": "heart"})
    assert resp.status_code == 201, resp.text
    resp = await send(client, w, who, "POST", _journal_url(w, journal_id, "reactions/rocket/"))
    assert resp.status_code == 200 and resp.json()["added"] is True, resp.text
    assert await _reactions(db_session, journal_id) == sorted([(me, "heart"), (me, "rocket")])
    resp = await send(client, w, who, "DELETE", _journal_url(w, journal_id, "reactions/heart/"))
    assert resp.status_code == 204, resp.text
    assert await _reactions(db_session, journal_id) == [(me, "rocket")]


async def test_a_reaction_on_a_private_note_the_person_may_not_read_is_hidden(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await grant(db_session, w, "for_alex", "home", ["view_private_notes"])
    journal_id = await _comment(db_session, w, "loner", "Private", private=True)
    hidden(await send(client, w, "for_alex", "POST", _journal_url(w, journal_id, "reactions/heart/")))
    assert await _reactions(db_session, journal_id) == []


async def test_people_reacting_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    journal_id = await _comment(db_session, w, "alex", "Nice")
    resp = await send(client, w, "dana", "POST", _journal_url(w, journal_id, "reactions/heart/"))
    assert resp.status_code == 200, resp.text
    denied_by_own_rules(await send(client, w, "priya", "POST", _journal_url(w, journal_id, "reactions/rocket/")))
    assert await _reactions(db_session, journal_id) == [(w.user("dana").id, "heart")]


# ---------------------------------------------------------------------------
# Watchers
# ---------------------------------------------------------------------------


async def _watches(db: AsyncSession, w: World, who: str) -> bool:
    row = await db.scalar(select(Watcher.id).where(Watcher.issue_id == w.seed_id, Watcher.user_id == w.user(who).id))
    return row is not None


@pytest.mark.parametrize("who", UNSEEING)
async def test_watching_is_hidden_when_the_person_cannot_see_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    hidden(await send(client, w, who, "POST", f"/issues/{w.seed_key}/watchers/"), "Seed")
    assert not await _watches(db_session, w, who)
    db_session.add(Watcher(issue_id=w.seed_id, wiki_page_id=None, user_id=w.user(who).id))
    await db_session.commit()
    hidden(await send(client, w, who, "DELETE", f"/issues/{w.seed_key}/watchers/"), "Seed")
    assert await _watches(db_session, w, who)


@pytest.mark.parametrize("who", [*ALLOWED, "for_dana"])
async def test_watching_works_when_the_person_sees_the_issue(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await send(client, w, who, "POST", f"/issues/{w.seed_key}/watchers/")
    assert resp.status_code == 201, resp.text
    assert await _watches(db_session, w, who)
    resp = await send(client, w, who, "DELETE", f"/issues/{w.seed_key}/watchers/")
    assert resp.status_code == 204, resp.text
    assert not await _watches(db_session, w, who)


async def test_people_watching_keep_their_own_rules(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    resp = await send(client, w, "dana", "POST", f"/issues/{w.seed_key}/watchers/")
    assert resp.status_code == 201, resp.text
    denied_by_own_rules(await send(client, w, "priya", "POST", f"/issues/{w.seed_key}/watchers/"))
    assert await _watches(db_session, w, "dana") and not await _watches(db_session, w, "priya")


async def test_an_agent_for_a_person_who_sees_only_own_issues_still_watches_the_issue_it_creates(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Creating an issue subscribes its author; that is part of the create, not a watcher write."""
    w = world
    body = {"project_key": w.home.key, "tracker_id": w.tracker.id, "subject": "Own"}
    resp = await send(client, w, "for_omar", "POST", f"/projects/{w.home.key}/issues/", json=body)
    assert resp.status_code == 201, resp.text
    watcher = await db_session.scalar(
        select(Watcher.id).where(Watcher.issue_id == resp.json()["id"], Watcher.user_id == w.user("for_omar").id)
    )
    assert watcher is not None
