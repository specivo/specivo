"""The issue-key rule and keys of other projects: linked on the rights of whoever changed the transcript.

A key of an issue in the meeting's own project links for nobody in
particular. A key of another project links only when the person or agent
whose import or edit queued the run (and an agent's person) may see that
issue and hold ``edit_issues`` on it, within their key's project limit. A
refused key leaves no trace; a made link records its maker and is audited.
Driven over REST with API keys (``meeting_world``); the rule runs in-process
(``RuleRuns``), as the task does.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.issue import IssueFactory
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting, join
from tests.integration.passage_link_helpers import RuleRuns, import_transcript, passages

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

ADDED = "meeting_passage_rule_links_added"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PLR")


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> RuleRuns:
    return RuleRuns(monkeypatch)


async def _foreign(db: AsyncSession, w: World, number: int, subject: str = "Foreign") -> Issue:
    """An issue of the world's other project, ``<P>B-<number>``."""
    issue = IssueFactory.build(
        project_id=w.other.id,
        project_key=w.other.key,
        sequence_number=number,
        tracker_id=w.tracker_id,
        status_id=w.status_id,
        priority_id=w.priority_id,
        author_id=w.user("manager").id,
        subject=subject,
    )
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    w.other.issue_sequence = number
    await db.commit()
    return issue


async def _grant(db: AsyncSession, w: World, who: str, role: str = "Editor") -> None:
    """Make *who* a member of the other project with the world's role *role*."""
    found = (await db.execute(select(Role).where(Role.name == f"{w.prefix} {role}"))).scalar_one()
    await join(db, w.user(who), w.other, found)
    await db.commit()
    clear_role_cache(db)


async def _meeting(client: AsyncClient, w: World, text: str, who: str = "author") -> int:
    number = int((await create_meeting(client, w))["number"])
    resp = await import_transcript(client, w, number, ("Alex Kim", text), ("Nok Sriwan", "Agreed."), who=who)
    assert resp.status_code == 201, resp.text
    return number


async def _rule_links(db: AsyncSession) -> dict[int, PassageLink]:
    """The rule's links by target issue."""
    stmt = select(PassageLink).where(PassageLink.origin == "rule").execution_options(populate_existing=True)
    rows = (await db.execute(stmt)).scalars()
    return {int(row.target_issue_id or 0): row for row in rows}


async def _audit_rows(db: AsyncSession, event: str = ADDED) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    return list((await db.execute(only_own_audit_rows(stmt))).scalars())


async def _audit_count(db: AsyncSession) -> int:
    return int(await db.scalar(only_own_audit_rows(select(func.count()).select_from(SecurityAuditLog))) or 0)


async def _edit(client: AsyncClient, w: World, who: str, number: int, text: str) -> None:
    lock = (await passages(client, w, number))[1]["lock_version"]
    body = {"lock_version": lock, "text": text}
    resp = await call(client, w, who, "PATCH", f"{w.base}{number}/passages/1/", json=body)
    assert resp.status_code == 200, resp.text


async def test_an_editor_without_access_to_the_other_project_links_only_the_own_key(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    foreign = await _foreign(db_session, world, 1)
    home = await add_issue(db_session, world, "Home")
    await _meeting(client, world, f"{world.other.key}-1 and {world.project.key}-{home.sequence_number} are done.")
    before = await _audit_count(db_session)
    assert await rules.run(db_session) == [(1, 0)]
    found = await _rule_links(db_session)
    assert set(found) == {home.id}
    # Own-project links stay the rule's own; a refused key leaves no audit row of any kind.
    assert found[home.id].created_autonomous is True and found[home.id].created_by_id is None
    assert await _audit_count(db_session) == before
    assert str(foreign.id) not in str([row.details for row in await _audit_rows(db_session)])


async def test_an_editor_who_may_edit_the_issue_links_it_and_the_link_records_them(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    foreign = await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    await _meeting(client, world, f"Please review {world.other.key}-1 today.")
    assert await rules.run(db_session) == [(1, 0)]
    link = (await _rule_links(db_session))[foreign.id]
    author = world.user("author")
    assert (link.origin, link.origin_detail, link.confirmed_at) == ("rule", "issue_key", None)
    assert link.created_by_id == author.id and link.created_via_api_key_id is not None
    assert link.created_autonomous is False
    [row] = await _audit_rows(db_session)
    assert row.user_id == author.id and row.resource_type == "meeting" and row.project_id == world.project.id
    assert row.details["links"] == [{"id": link.id, "issue_id": foreign.id, "project_id": world.other.id}]
    assert "on_behalf_of" not in row.details  # a person's own key
    # Idempotent: a second run (with no actor) keeps it and adds nothing.
    rules.queue_all(link.conversation_id)
    assert await rules.run(db_session) == [(0, 0)]
    assert len(await _audit_rows(db_session)) == 1


async def test_a_viewer_of_the_other_project_cannot_link_its_issues(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author", "Viewer")  # sees the issue, may not edit it
    await _meeting(client, world, f"{world.other.key}-1 is blocked.")
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_a_private_issue_hidden_from_the_editor_makes_no_link(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    foreign = await _foreign(db_session, world, 1)
    foreign.is_private = True
    await db_session.commit()
    await _grant(db_session, world, "author")
    await _meeting(client, world, f"{world.other.key}-1 is ready.")
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}
    assert await _audit_rows(db_session) == []


async def test_an_agent_links_only_when_its_person_may_edit_the_issue_too(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    foreign = await _foreign(db_session, world, 1)
    await _grant(db_session, world, "agent_for_author")  # the agent may; its person, the author, may not
    await _meeting(client, world, f"{world.other.key}-1 needs a test.", who="agent_for_author")
    before = await _audit_count(db_session)
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}
    assert await _audit_count(db_session) == before  # no refusal row either: it names nothing

    await _grant(db_session, world, "author")
    await _meeting(client, world, f"{world.other.key}-1 needs a test.", who="agent_for_author")
    assert await rules.run(db_session) == [(1, 0)]
    link = (await _rule_links(db_session))[foreign.id]
    assert link.created_by_id == world.user("agent_for_author").id
    assert link.created_on_behalf_of_id == world.user("author").id
    [row] = await _audit_rows(db_session)
    assert row.user_id == world.user("agent_for_author").id
    assert row.details["on_behalf_of"] == world.user("author").id


async def test_an_agent_whose_person_may_but_which_may_not_makes_no_link(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")  # the person may; the agent has no role there
    await _meeting(client, world, f"{world.other.key}-1 needs a test.", who="agent_for_author")
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_a_run_with_no_actor_links_the_own_project_only(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    home = await add_issue(db_session, world, "Home")
    await _grant(db_session, world, "author")
    await _meeting(client, world, f"{world.other.key}-1 and {world.project.key}-{home.sequence_number}.")
    [queued] = rules.runs
    rules.runs.clear()
    rules.queue_all(queued.conversation_id)  # a system import, or a job queued before the actor was carried
    assert await rules.run(db_session) == [(1, 0)]
    assert set(await _rule_links(db_session)) == {home.id}


async def test_a_project_limited_key_links_nothing_outside_its_limit(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    _key, raw = await ApiKeyService().create_key(
        db_session, world.user("author").id, "plr-limited", scopes={"projects": [world.project.id]}
    )
    await db_session.commit()
    world.keys["author"] = raw
    await _meeting(client, world, f"{world.other.key}-1 is next.")
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_an_actor_who_lost_their_account_before_the_run_links_the_own_project_only(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    await _meeting(client, world, f"{world.other.key}-1 is next.")
    world.user("author").status = "locked"
    await db_session.commit()
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_a_second_editor_keeps_the_first_editors_link_and_is_judged_alone_for_new_keys(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    first = await _foreign(db_session, world, 1)
    second = await _foreign(db_session, world, 2, "Second")
    await _grant(db_session, world, "author")
    number = await _meeting(client, world, f"{world.other.key}-1 first.")
    assert await rules.run(db_session) == [(1, 0)]
    kept = (await _rule_links(db_session))[first.id]

    # The deleter edits passages in the meeting's project only: the author's link stays, the new key does not link.
    await _edit(client, world, "deleter", number, f"{world.other.key}-1 first, then {world.other.key}-2.")
    [run] = rules.runs
    assert run.actor is not None and run.actor.user_id == world.user("deleter").id
    assert await rules.run(db_session) == [(0, 0)]
    found = await _rule_links(db_session)
    assert set(found) == {first.id} and found[first.id].id == kept.id
    assert found[first.id].created_by_id == world.user("author").id
    assert second.id not in found

    # The author's edit links the key the author adds, on the author's rights; the deleter's key,
    # which the author only kept, does not link on them.
    third = await _foreign(db_session, world, 3, "Third")
    key = world.other.key
    await _edit(client, world, "author", number, f"{key}-1 first, then {key}-2 and {key}-3.")
    [run] = rules.runs
    assert [keys for _pid, keys in run.grants] == [(f"{key}-3",)]
    assert await rules.run(db_session) == [(1, 0)]
    assert set(await _rule_links(db_session)) == {first.id, third.id}

    # A key removed from the text removes its link, whoever edits.
    await _edit(client, world, "deleter", number, f"Only {key}-2 and {key}-3 now.")
    assert await rules.run(db_session) == [(0, 1)]
    assert set(await _rule_links(db_session)) == {third.id}


# ---------------------------------------------------------------------------
# A key someone else wrote never links on a later actor's rights
# ---------------------------------------------------------------------------


async def _written_by_deleter(client: AsyncClient, w: World, db: AsyncSession, rules: RuleRuns) -> tuple[int, Issue]:
    """A meeting whose first passage holds ``<P>B-1``, imported by the deleter, who may not link it."""
    foreign = await _foreign(db, w, 1)
    await _grant(db, w, "author")
    number = await _meeting(client, w, f"{w.other.key}-1 is the plan.", who="deleter")
    assert await rules.run(db) == [(0, 0)]
    return number, foreign


async def test_another_editors_edit_of_a_different_passage_does_not_link_the_key(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    number, _foreign_issue = await _written_by_deleter(client, world, db_session, rules)
    lock = (await passages(client, world, number))[2]["lock_version"]
    body = {"lock_version": lock, "text": "Agreed, with notes."}
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/passages/2/", json=body)
    assert resp.status_code == 200, resp.text
    rules.queue_all(await _conversation(db_session))  # even a run over the whole meeting
    await rules.run(db_session)
    assert await _rule_links(db_session) == {}


async def test_an_edit_that_keeps_someone_elses_key_does_not_link_it(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    number, _foreign_issue = await _written_by_deleter(client, world, db_session, rules)
    await _edit(client, world, "author", number, f"{world.other.key}-1 is the plan, roughly.")
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_a_speaker_change_does_not_link_the_key(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    number, _foreign_issue = await _written_by_deleter(client, world, db_session, rules)
    lock = (await passages(client, world, number))[1]["lock_version"]
    body = {"lock_version": lock, "speaker": "Priya Nair"}
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/passages/1/", json=body)
    assert resp.status_code == 200, resp.text
    assert rules.runs and all(run.grants == () for run in rules.runs)
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_a_merge_does_not_link_the_key(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    number, _foreign_issue = await _written_by_deleter(client, world, db_session, rules)
    url = f"{world.base}{number}/passages/1/merge/"
    resp = await call(client, world, "author", "POST", url, json={"force": True})
    assert resp.status_code == 200, resp.text
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_an_append_import_links_only_keys_of_its_own_passages(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    number, first = await _written_by_deleter(client, world, db_session, rules)
    second = await _foreign(db_session, world, 2, "Second")
    cues = (("Alex Kim", f"Next is {world.other.key}-2, and {world.other.key}-1 again."),)
    resp = await import_transcript(client, world, number, *cues, mode="append")
    assert resp.status_code == 201, resp.text
    assert await rules.run(db_session) == [(2, 0)]
    found = await _rule_links(db_session)
    assert set(found) == {first.id, second.id}
    # Both links sit on the appended passage (3); the deleter's passage 1 stays unlinked.
    numbers = {issue_id: await _passage_number(db_session, link) for issue_id, link in found.items()}
    assert numbers == {first.id: 3, second.id: 3}


async def _conversation(db: AsyncSession) -> int:
    from specivo.models.meeting import Meeting

    return int(await db.scalar(select(func.max(Meeting.conversation_id))) or 0)


async def _passage_number(db: AsyncSession, link: PassageLink) -> int:
    from specivo.conversations import api as conversations

    excerpt = (await conversations.excerpts_by_ids(db, {link.excerpt_id}))[link.excerpt_id]
    return int(excerpt.parts[0].number)


async def test_a_key_that_moves_into_the_read_window_after_an_edit_is_not_the_editors(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    foreign = await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    # 50 keys of no issue sort before the deleter's key, so the rule's window (50 keys) leaves it out.
    filler = " ".join(f"AAA-{n}" for n in range(1, 51))
    number = await _meeting(client, world, f"{filler} {world.other.key}-1", who="deleter")
    assert await rules.run(db_session) == [(0, 0)]
    # The author's edit drops an early key: the deleter's key comes into the window, written by the deleter.
    await _edit(client, world, "author", number, f"{filler.replace('AAA-1 ', '', 1)} {world.other.key}-1")
    assert await rules.run(db_session) == [(0, 0)]
    assert foreign.id not in await _rule_links(db_session)


async def test_a_key_revoked_before_the_run_links_the_own_project_only(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    from specivo.models.auth import ApiKey

    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    await _meeting(client, world, f"{world.other.key}-1 is next.")
    [run] = rules.runs
    assert run.actor is not None and run.actor.api_key_id is not None
    key = await db_session.get(ApiKey, run.actor.api_key_id)
    assert key is not None
    key.is_active = False
    await db_session.commit()
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_an_agent_reassigned_before_the_run_links_the_own_project_only(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    await _grant(db_session, world, "agent_for_author")
    await _meeting(client, world, f"{world.other.key}-1 is next.", who="agent_for_author")
    world.user("agent_for_author").works_for_id = world.user("deleter").id
    await db_session.commit()
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_an_actor_who_lost_the_meeting_before_the_run_links_no_other_project(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    from sqlalchemy import delete

    from specivo.models.member import Member, MemberRole

    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    await _meeting(client, world, f"{world.other.key}-1 is next.")
    member = await db_session.scalar(
        select(Member).where(Member.user_id == world.user("author").id, Member.project_id == world.project.id)
    )
    assert member is not None
    await db_session.execute(delete(MemberRole).where(MemberRole.member_id == member.id))
    await db_session.delete(member)
    await db_session.commit()
    clear_role_cache(db_session)
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_an_own_project_rule_link_goes_when_its_issue_moves_to_another_project(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    home = await add_issue(db_session, world, "Home")
    key = f"{world.project.key}-{home.sequence_number}"
    await _meeting(client, world, f"{key} is done.", who="deleter")
    assert await rules.run(db_session) == [(1, 0)]
    [link] = (await _rule_links(db_session)).values()
    # Moved, it still answers to its old key; the link was made for nobody, so it goes.
    from specivo.services.entity_link_store import resolve_issue_keys

    home.project_id = world.other.id
    await db_session.commit()
    assert (await resolve_issue_keys(db_session, {key})).get(key) == home.id
    rules.queue_all(link.conversation_id)
    assert await rules.run(db_session) == [(0, 1)]
    assert await _rule_links(db_session) == {}


async def _restricted(client: AsyncClient, w: World, who: str, participants: tuple[str, ...]) -> int:
    """A participants-only meeting (made by the manager) whose transcript *who* imports, with ``<P>B-1``."""
    body = {"visibility": "participants", "participants": [{"user_id": w.user(n).id} for n in participants]}
    number = int((await create_meeting(client, w, who="manager", **body))["number"])
    resp = await import_transcript(client, w, number, ("Alex Kim", f"{w.other.key}-1 is next."), who=who)
    assert resp.status_code == 201, resp.text
    return number


async def _set_participants(client: AsyncClient, w: World, number: int, participants: tuple[str, ...]) -> None:
    body = {"participants": [{"user_id": w.user(n).id} for n in participants]}
    resp = await call(client, w, "manager", "PUT", f"{w.base}{number}/participants/", json=body)
    assert resp.status_code == 200, resp.text


async def test_an_actor_removed_from_a_restricted_meeting_before_the_run_links_no_other_project(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    number = await _restricted(client, world, "author", ("manager", "author"))
    await _set_participants(client, world, number, ("manager",))
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_an_agent_whose_person_left_a_restricted_meeting_before_the_run_links_no_other_project(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    await _grant(db_session, world, "agent_for_author")
    number = await _restricted(client, world, "agent_for_author", ("manager", "author", "agent_for_author"))
    await _set_participants(client, world, number, ("manager", "agent_for_author"))
    assert await rules.run(db_session) == [(0, 0)]
    assert await _rule_links(db_session) == {}


async def test_a_participant_of_a_restricted_meeting_links_on_their_rights(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    foreign = await _foreign(db_session, world, 1)
    await _grant(db_session, world, "author")
    await _grant(db_session, world, "agent_for_author")
    await _restricted(client, world, "agent_for_author", ("manager", "author", "agent_for_author"))
    assert await rules.run(db_session) == [(1, 0)]
    assert set(await _rule_links(db_session)) == {foreign.id}
