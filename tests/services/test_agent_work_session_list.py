"""A project's agent session list from the read model: parents with their subagents, filters and visibility.

- a client session with 30 subagents on 15 issues is one parent with every issue and 30 children;
- the issue filter finds the tree under each issue and marks the matching rows;
- issues the reader cannot see are left out of chips, children, step counts and times, with nothing
  that says they exist; a tree whose every link is hidden, or in another project, is absent and uncounted;
- paging is by roots; the account, active and client session filters;
- an API key limited to other projects sees nothing;
- the number of queries does not grow with parents or children.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_work_session import AgentWorkSessionIssue
from specivo.services import agent_work_session_reads as reads
from specivo.services.api_key_scope import ProjectScope, _current_scope
from specivo.services.permission_service import clear_role_cache
from tests.integration.agent_tree_world import TreeWorld, add_issue, build_tree_world, client_session, thread_id

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> Iterator[TreeWorld]:
    clear_role_cache(db_session)
    yield await build_tree_world(db_session, "AWL", issues=16)
    clear_role_cache(db_session)


@contextmanager
def _queries(db: AsyncSession) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if not statement.lstrip().upper().startswith(("SAVEPOINT", "RELEASE")):
            seen.append(statement)

    engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _thirty_on_fifteen(db: AsyncSession, w: TreeWorld, external: str = "awl-big"):
    """30 subagents, two per issue of the 15 public issues; the main thread on the first issue."""
    subagents = [(thread_id(n), w.issues[n % 15]) for n in range(30)]
    return await client_session(db, w, external, main_issues=[w.issues[0]], subagents=subagents)


async def test_thirty_subagents_on_fifteen_issues_are_one_parent(db_session: AsyncSession, w: TreeWorld) -> None:
    built = await _thirty_on_fifteen(db_session, w)
    page = await reads.list_for_project(db_session, w.p, w.manager)
    assert (page.total, page.subagent_total) == (1, 30)
    [tree] = page.trees
    assert tree.root.id == built.main.id
    assert tree.child_total == 30 and len(tree.children) == 30
    assert {link.issue_key for link in tree.issue_links()} == {i.display_key for i in w.issues[:15]}
    for child in tree.children:
        [link] = child.issue_links()
        assert child.is_subagent
        assert child.row.agent_type == "otter-reviewer"
        assert link.role == "worked"
    # Each child has its own issue: the first thread's is the first issue.
    first = next(c for c in tree.children if c.row.thread == thread_id(0))
    assert first.issue_links()[0].issue_id == w.issues[0].id


async def test_issue_filter_finds_the_tree_under_each_issue(db_session: AsyncSession, w: TreeWorld) -> None:
    built = await _thirty_on_fifteen(db_session, w)
    for issue in w.issues[:15]:
        filters = await reads.filters_for(db_session, w.p, w.manager, issue_ref=issue.display_key)
        assert filters is not None
        page = await reads.list_for_project(db_session, w.p, w.manager, filters)
        [tree] = page.trees
        assert tree.root.id == built.main.id
        matched = [c for c in tree.children if c.matched]
        assert len(matched) == 2
        assert {c.issue_links()[0].issue_id for c in matched} == {issue.id}
        # The matches come first, the other children after them.
        assert all(c.matched for c in tree.children[:2])
    # An issue no member worked on, and an unknown key, match nothing.
    assert await reads.filters_for(db_session, w.p, w.manager, issue_ref="NOPE-1") is None
    filters = await reads.filters_for(db_session, w.p, w.manager, issue_ref=w.issues[15].display_key)
    assert (await reads.list_for_project(db_session, w.p, w.manager, filters)).total == 0


async def test_hidden_issues_leave_no_trace(db_session: AsyncSession, w: TreeWorld) -> None:
    # Three subagents on the private issue, two on visible ones; the main thread on a visible one too.
    secret = w.secret
    subagents = [(thread_id(n), secret) for n in range(3)] + [
        (thread_id(10), w.issues[1]),
        (thread_id(11), w.issues[2]),
    ]
    built = await client_session(db_session, w, "awl-mixed", main_issues=[w.issues[0]], subagents=subagents)
    # Give every link steps so the counts can be compared.
    await db_session.execute(
        update(AgentWorkSessionIssue).where(AgentWorkSessionIssue.root_id == built.main.id).values(step_count=4)
    )
    await db_session.commit()

    manager = (await reads.list_for_project(db_session, w.p, w.manager)).trees[0]
    lead_page = await reads.list_for_project(db_session, w.p, w.lead)
    lead = lead_page.trees[0]
    assert manager.child_total == 5 and manager.step_count == 6 * 4
    assert lead.child_total == 2 and lead_page.subagent_total == 2
    assert {c.row.thread for c in lead.children} == {thread_id(10), thread_id(11)}
    assert secret.id not in {link.issue_id for link in lead.issue_links()}
    assert lead.step_count == 3 * 4
    # Times come from the visible links only.
    visible_links = [link for m in lead.members for link in m.links]
    assert lead.started_at == min(link.first_at for link in visible_links)
    assert lead.last_activity_at == max(link.last_at for link in visible_links)
    # The issue filter on the hidden issue tells nothing either.
    assert await reads.filters_for(db_session, w.p, w.lead, issue_ref=secret.display_key) is None


async def test_a_tree_linked_only_to_hidden_or_other_projects_issues_is_absent(
    db_session: AsyncSession, w: TreeWorld
) -> None:
    await client_session(db_session, w, "awl-secret", main_issues=[w.secret])
    await client_session(db_session, w, "awl-far", main_issues=[w.q_issue])
    visible = await client_session(db_session, w, "awl-open", main_issues=[w.issues[0]])

    lead = await reads.list_for_project(db_session, w.p, w.lead)
    assert [t.root.id for t in lead.trees] == [visible.main.id] and lead.total == 1
    manager = await reads.list_for_project(db_session, w.p, w.manager)
    assert manager.total == 2
    # The other project's session is Q's, not P's.
    q_page = await reads.list_for_project(db_session, w.q, w.agent)
    assert [t.root.row.external_session_id for t in q_page.trees] == ["awl-far"]
    # The page answers 404 for the hidden one.
    secret = next(t for t in manager.trees if t.root.row.external_session_id == "awl-secret")
    with pytest.raises(Exception, match="not found"):
        await reads.get_for_project(db_session, w.p, secret.root.id, w.lead)


async def test_a_parent_with_only_hidden_links_is_a_stub_for_its_visible_child(
    db_session: AsyncSession, w: TreeWorld
) -> None:
    parent = await client_session(db_session, w, "awl-parent", main_issues=[w.secret])
    child = await client_session(db_session, w, "awl-child", main_issues=[w.issues[0]], parent="awl-parent")
    [tree] = (await reads.list_for_project(db_session, w.p, w.lead)).trees
    assert tree.root.id == parent.main.id
    assert tree.stub and tree.root.links == []
    assert [c.id for c in tree.children] == [child.main.id]
    assert tree.issue_links()[0].issue_id == w.issues[0].id
    # The stub opens (it gives the child a place), with nothing of its own work.
    assert (await reads.get_for_project(db_session, w.p, parent.main.id, w.lead)).id == parent.main.id


async def test_paging_is_by_roots_and_children_are_capped(db_session: AsyncSession, w: TreeWorld) -> None:
    olds = [
        await client_session(db_session, w, f"awl-page-{n}", main_issues=[w.issues[n]], ago=60 - n) for n in range(3)
    ]
    big = await client_session(
        db_session, w, "awl-many", main_issues=[w.issues[0]], subagents=[(thread_id(n), w.issues[1]) for n in range(55)]
    )
    first = await reads.list_for_project(db_session, w.p, w.manager, offset=0, limit=2)
    assert first.total == 4 and first.subagent_total == 55
    assert [t.root.id for t in first.trees] == [big.main.id, olds[2].main.id]
    [many] = [t for t in first.trees if t.root.id == big.main.id]
    assert len(many.children) == reads.CHILDREN_PER_PARENT and many.child_total == 55
    second = await reads.list_for_project(db_session, w.p, w.manager, offset=2, limit=2)
    assert [t.root.id for t in second.trees] == [olds[1].main.id, olds[0].main.id]
    assert (await reads.list_for_project(db_session, w.p, w.manager, offset=10, limit=2)).trees == []


async def test_account_active_and_session_filters(db_session: AsyncSession, w: TreeWorld) -> None:
    built = await client_session(
        db_session, w, "awl-filter", main_issues=[w.issues[0]], subagents=[(thread_id(1), w.issues[1])]
    )

    async def ids(**kw: Any) -> list[int]:
        filters = await reads.filters_for(db_session, w.p, w.manager, **kw)
        if filters is None:
            return []
        return [t.root.id for t in (await reads.list_for_project(db_session, w.p, w.manager, filters)).trees]

    assert await ids(account=w.agent.login.upper()) == [built.main.id]
    assert await ids(account=w.member.login) == []
    assert await ids(account="nobody") == []
    assert await ids(external_session_id="awl-filter") == [built.main.id]
    assert await ids(external_session_id="awl-nothing") == []
    assert await ids(active=True) == [built.main.id]
    assert await ids(active=False) == []


async def test_a_key_limited_to_another_project_sees_nothing(db_session: AsyncSession, w: TreeWorld) -> None:
    await client_session(db_session, w, "awl-key", main_issues=[w.issues[0]])
    token = _current_scope.set(ProjectScope(project_ids=frozenset({w.q.id})))
    try:
        page = await reads.list_for_project(db_session, w.p, w.manager)
    finally:
        _current_scope.reset(token)
    assert page.total == 0 and page.trees == []


async def test_work_and_measured_numbers_follow_the_ai_usage_rules(db_session: AsyncSession, w: TreeWorld) -> None:
    built = await client_session(
        db_session, w, "awl-work", main_issues=[w.issues[0]], subagents=[(thread_id(1), w.issues[1])]
    )
    key = (w.agent.id, "awl-work")
    by_thread, by_session = await reads.work_by_thread(db_session, w.manager, w.p, [key])
    assert by_session[key].runs == 2 * 4
    assert by_thread[(w.agent.id, "awl-work", thread_id(1))].span_seconds == 60
    assert by_thread[(w.agent.id, "awl-work", None)].runs == 4
    # A member without view_ai_usage reads none of the agent's.
    assert await reads.work_by_thread(db_session, w.member, w.p, [key]) == ({}, {})
    assert built.main.id


async def test_query_count_does_not_grow_with_parents_or_children(db_session: AsyncSession, w: TreeWorld) -> None:
    await client_session(db_session, w, "awl-q-0", main_issues=[w.issues[0]], subagents=[(thread_id(0), w.issues[1])])
    clear_role_cache(db_session)
    with _queries(db_session) as one:
        await reads.list_for_project(db_session, w.p, w.lead)
    for n in range(1, 25):
        await client_session(
            db_session,
            w,
            f"awl-q-{n}",
            main_issues=[w.issues[n % 15]],
            subagents=[(thread_id(1000 * n + c), w.issues[c % 15]) for c in range(50 if n < 3 else 2)],
        )
    clear_role_cache(db_session)
    with _queries(db_session) as many:
        page = await reads.list_for_project(db_session, w.p, w.lead)
    assert len(page.trees) == 25
    assert len(many) == len(one) <= 5, many


async def test_an_issue_added_later_changes_nothing_for_other_trees(db_session: AsyncSession, w: TreeWorld) -> None:
    extra = await add_issue(db_session, w, w.p, "AWL late otter")
    built = await client_session(db_session, w, "awl-late", main_issues=[extra])
    page = await reads.list_for_project(db_session, w.p, w.member)
    assert [t.root.id for t in page.trees] == [built.main.id]
