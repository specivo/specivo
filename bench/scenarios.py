"""The timed scenarios: each one calls the real service functions, as a page or an API route does.

A scenario has an untimed ``prepare`` (load the reader's project, issue or
page, as the route's dependencies do) and a timed ``call``. ``readers`` limits
it to some readers (the admin reports open to admins only, writes are made by
the admin); ``request_class`` is the statement timeout class the route runs
under. Writes run in a transaction the runner rolls back, so the dataset stays
the same from run to run.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from bench.fixtures import AUDIT_IP, Fixtures
from bench.vocabulary import ABSENT, COMMON, MEDIUM
from specivo.core.statement_timeout import RequestClass
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User

Prepare = Callable[[AsyncSession, Fixtures, User], Awaitable[dict[str, Any]]]
Call = Callable[[AsyncSession, Fixtures, User, dict[str, Any]], Awaitable[Any]]

ALL_READERS = ("admin", "member", "broad", "agent")
ADMIN_ONLY = ("admin",)


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    group: str
    call: Call
    prepare: Prepare | None = None
    readers: tuple[str, ...] = ALL_READERS
    request_class: RequestClass = RequestClass.READ
    write: bool = False
    #: False when the untimed prepare warms the caches the cold call would measure (the deep cursor walk).
    cold: bool = True


async def _nothing(_s: AsyncSession, _f: Fixtures, _u: User) -> dict[str, Any]:
    return {}


async def _project(session: AsyncSession, project_id: int, user: User | None = None) -> Project:
    """The project, after the reach check the project routes make for *user* (when given)."""
    from specivo.services.project_service import ProjectService

    project = await session.get(Project, project_id)
    if project is None:
        raise LookupError(f"project {project_id} is missing")
    if user is not None:
        await ProjectService().require_project_access(session, project, user)
    return project


async def _issue(session: AsyncSession, issue_id: int) -> Issue:
    issue = await session.get(Issue, issue_id)
    if issue is None:
        raise LookupError(f"issue {issue_id} is missing")
    return issue


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def _keyword(query: str, scope: str = "all") -> Call:
    async def call(session: AsyncSession, _f: Fixtures, user: User, _a: dict[str, Any]) -> Any:
        from specivo.services.search_service import SearchService

        return await SearchService().search(session, query, user, scope=scope)

    return call


def _hybrid(project: str | None) -> Call:
    async def call(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
        from specivo.services.search_service import SearchService

        project_id = (await _project(session, fx[project], user)).id if project else None
        return await SearchService().hybrid_page(session, " ".join(COMMON), user, project_id=project_id)

    return call


def _hybrid_logged() -> Call:
    """``search.hybrid.global`` plus what a signed-in search adds: its impression, written as the routes write it.

    Every project counts as opted in, so the INSERT always runs (the worst case); the runner rolls it back.
    """

    async def call(session: AsyncSession, _f: Fixtures, user: User, _a: dict[str, Any]) -> Any:
        from unittest.mock import patch

        from specivo.services import search_impressions, search_trace
        from specivo.services.search_service import SearchService

        with search_trace.tracing() as trace:
            page = await SearchService().hybrid_page(session, " ".join(COMMON), user)
        record = search_impressions.SearchRecord(
            search_id=search_impressions.new_search_id(),
            channel="api",
            mode="hybrid",
            scope="all",
            results=page.results,
            total=page.total,
            trace=trace,
        )
        with patch.object(search_impressions, "project_allows", lambda *_a: True):
            await search_impressions.record(session, user, record)
        return page

    return call


async def _impression_prepare(session: AsyncSession, _f: Fixtures, user: User) -> dict[str, Any]:
    from specivo.services.search_service import SearchService

    return {"page": await SearchService().hybrid_page(session, " ".join(COMMON), user)}


async def _impression_only(session: AsyncSession, _f: Fixtures, user: User, args: dict[str, Any]) -> Any:
    """The impression of a prepared 25-result page alone: the project lookup, the savepoint and the INSERT."""
    from unittest.mock import patch

    from specivo.services import search_impressions

    page = args["page"]
    record = search_impressions.SearchRecord(
        search_id=search_impressions.new_search_id(),
        channel="api",
        mode="hybrid",
        scope="all",
        results=page.results,
        total=page.total,
    )
    with patch.object(search_impressions, "project_allows", lambda *_a: True):
        return await search_impressions.record(session, user, record)


async def _semantic(session: AsyncSession, _f: Fixtures, user: User, _a: dict[str, Any]) -> Any:
    from specivo.services.search_service import SearchService

    return await SearchService().semantic_search(session, " ".join(COMMON), user, skip_count=False)


async def _identifier_prepare(session: AsyncSession, fx: Fixtures, _u: User) -> dict[str, Any]:
    issue = await _issue(session, fx["hub_issue"])
    return {"query": f"{issue.project_key}-{issue.sequence_number}"}


async def _identifier(session: AsyncSession, _f: Fixtures, user: User, args: dict[str, Any]) -> Any:
    from specivo.services.search_service import SearchService

    return await SearchService().search(session, args["query"], user)


# ---------------------------------------------------------------------------
# Issue lists, autocomplete, trees
# ---------------------------------------------------------------------------


def _list(filters: dict[str, Any], sort: str = "created_at:desc", *, all_projects: bool = False) -> Call:
    async def call(session: AsyncSession, fx: Fixtures, user: User, args: dict[str, Any]) -> Any:
        from specivo.services.issue_service import IssueService

        project_id = None if all_projects else (await _project(session, fx["largest_project"], user)).id
        return await IssueService().list_issues(
            session, project_id, dict(filters), sort, 0, 25, user, cursor=args.get("cursor")
        )

    return call


#: How deep the cursor scenario starts: this many rows into the largest project (fewer when it is smaller).
DEEP_ROWS = 10_000
_PAGE = 200


async def _deep_cursor(session: AsyncSession, fx: Fixtures, user: User) -> dict[str, Any]:
    """Walk the largest project's list with keyset cursors until about ``DEEP_ROWS`` rows deep (untimed)."""
    from specivo.services.issue_service import IssueService

    service = IssueService()
    await _project(session, fx["largest_project"], user)
    cursor: str | None = None
    seen = 0
    while seen < DEEP_ROWS:
        page = await service.list_issues(
            session, fx["largest_project"], {"status": "all"}, "updated_at:desc", 0, _PAGE, user, cursor=cursor
        )
        if page.next_cursor is None or len(page.items) < _PAGE:
            break
        cursor, seen = page.next_cursor, seen + len(page.items)
    return {"cursor": cursor, "depth": seen}


def _autocomplete(query: str) -> Call:
    async def call(session: AsyncSession, _f: Fixtures, user: User, _a: dict[str, Any]) -> Any:
        from specivo.services.issue_service import IssueService

        return await IssueService().autocomplete(session, query, user)

    return call


async def _descendants(session: AsyncSession, fx: Fixtures, _u: User, _a: dict[str, Any]) -> Any:
    from specivo.services.nested_set_service import NestedSetService

    return await NestedSetService().get_descendants(session, await _issue(session, fx["tree_root"]))


async def _children(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
    from specivo.services.issue_service import IssueService

    epic = await _issue(session, fx["epic"])
    await _project(session, epic.project_id, user)
    return await IssueService().list_visible_children(session, epic, user)


async def _subtask_prepare(session: AsyncSession, fx: Fixtures, user: User) -> dict[str, Any]:
    return {"project": await _project(session, fx["largest_project"], user)}


def _insert_subtask(leaf: str) -> Call:
    """``IssueService.create`` under a leaf of the big tree: the nested-set shift moves every node to its right.

    *leaf* ``last`` (the rightmost leaf) shifts little; ``first`` (the leftmost) shifts nearly the whole tree.
    """

    async def call(session: AsyncSession, fx: Fixtures, user: User, args: dict[str, Any]) -> Any:
        from specivo.schemas.issue import IssueCreate
        from specivo.services.issue_service import IssueService

        project: Project = args["project"]
        parent = fx.tree_leaf_first if leaf == "first" else fx.tree_leaf
        data = IssueCreate(project_key=project.key, tracker_id=1, subject=f"Bench subtask {MEDIUM}", parent_id=parent)
        issue = await IssueService().create(session, project, data, user)
        await session.flush()
        return issue

    return call


# ---------------------------------------------------------------------------
# Wiki
# ---------------------------------------------------------------------------


async def _wiki_tree(session: AsyncSession, fx: Fixtures, _u: User, _a: dict[str, Any]) -> Any:
    from specivo.services.wiki_service import WikiService

    pages = await WikiService().list_pages(session, fx["largest_project"])
    return WikiService.build_page_tree(pages)


async def _wiki_page(session: AsyncSession, fx: Fixtures, _u: User, _a: dict[str, Any]) -> Any:
    from specivo.services.wiki_service import WikiService

    return await WikiService().get_page(session, fx["largest_project"], fx.wiki_slug)


async def _wiki_history(session: AsyncSession, fx: Fixtures, _u: User, _a: dict[str, Any]) -> Any:
    from specivo.services.wiki_service import WikiService

    return await WikiService().get_page_history(session, fx["wiki_page"])


async def _wiki_edit_prepare(session: AsyncSession, fx: Fixtures, _u: User) -> dict[str, Any]:
    from specivo.services.wiki_service import WikiService

    page, content = await WikiService().get_page(session, fx["largest_project"], fx.wiki_slug)
    # One changed section of three: the chunk diff keeps the others.
    changed = content.text.replace("## Notes", f"## Notes\n\nA {MEDIUM} note added by the benchmark.", 1)
    return {"page_id": page.id, "lock_version": page.lock_version, "text": changed}


async def _wiki_edit(session: AsyncSession, _f: Fixtures, user: User, args: dict[str, Any]) -> Any:
    from specivo.services.wiki_service import WikiService

    result = await WikiService().update_page(session, args["page_id"], args["text"], user, args["lock_version"])
    await session.flush()
    return result


# ---------------------------------------------------------------------------
# Links, dashboard
# ---------------------------------------------------------------------------


def _links(depth: int) -> Call:
    async def call(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
        from specivo.services.entity_link_service import EntityLinkService

        return await EntityLinkService().get_links(session, user, ("issue", fx["hub_issue"]), depth=depth)

    return call


async def _suggested(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
    from specivo.core.constants import ENTITY_LINKS_MAX_LIMIT
    from specivo.services.entity_link_kinds import KIND_SIMILAR
    from specivo.services.entity_link_service import EntityLinkService

    return await EntityLinkService().get_links(
        session, user, ("issue", fx["suggested_issue"]), kinds=[KIND_SIMILAR], limit=ENTITY_LINKS_MAX_LIMIT
    )


async def _dashboard(session: AsyncSession, _f: Fixtures, user: User, _a: dict[str, Any]) -> Any:
    from specivo.services import dashboard_activity, dashboard_service

    scope = await dashboard_service.load_scope(session, user)
    return await dashboard_activity.activity_groups(session, scope)


# ---------------------------------------------------------------------------
# Admin reports: audit log, AI usage
# ---------------------------------------------------------------------------


def _audit(**kwargs: Any) -> Call:
    async def call(session: AsyncSession, fx: Fixtures, _u: User, _a: dict[str, Any]) -> Any:
        from specivo.services.audit_log_paging import effective_start
        from specivo.services.security_audit_service import SecurityAuditService

        service = SecurityAuditService()
        query = dict(kwargs)
        all_time = bool(query.pop("all_time", False))
        if query.pop("largest_project", False):
            query["project_id"] = fx["largest_project"]
        after = effective_start(None, None, all_time=all_time, identities=(query.get("ip_address"),))
        page = await service.list_events(session, after=after, **query)
        await service.names_for(session, page.items)
        return page

    return call


async def _audit_former_login(session: AsyncSession, fx: Fixtures, _u: User, _a: dict[str, Any]) -> Any:
    from specivo.services.security_audit_service import SecurityAuditService

    service = SecurityAuditService()
    login = fx.former_login
    if not await service.login_is_named(session, login):
        raise LookupError(f"{login!r} is not a former login in this dataset")
    user_ids = await service.former_user_ids(session, login)
    page = await service.list_events(session, names_login=login, user_ids=user_ids)
    await service.names_for(session, page.items)
    return page


def _month(fx: Fixtures) -> tuple[Any, Any]:
    return fx.anchor.replace(day=1), fx.anchor


def _ai_report(*, project: bool, rollup: bool = True) -> Call:
    async def call(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
        from specivo.services.ai_spend_report_service import AiSpendReportService
        from specivo.services.ai_usage_rollup import rollup_reads

        scope = await _project(session, fx["largest_project"], user) if project else None
        with rollup_reads(rollup):
            return await AiSpendReportService().report(
                session,
                user,
                project=scope,
                date_from=fx.anchor - timedelta(days=30),
                date_to=fx.anchor,
                group_by=("user",),
            )

    return call


async def _budget_month(session: AsyncSession, fx: Fixtures, _u: User, _a: dict[str, Any]) -> Any:
    from specivo.services.ai_spend_report_service import AiSpendReportService

    start, end = _month(fx)
    return await AiSpendReportService().budget_spend(session, date_from=start, date_to=end, currency="USD")


# ---------------------------------------------------------------------------
# Agent sessions
# ---------------------------------------------------------------------------


async def _sessions_list(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
    from specivo.services import agent_work_session_reads as reads

    return await reads.list_for_project(session, await _project(session, fx["largest_project"], user), user)


async def _session_steps(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
    from specivo.services import agent_work_session_reads as reads
    from specivo.services.agent_session_steps import project_step_conditions, session_step_source, steps_page

    project = await _project(session, fx["largest_project"], user)
    row = await reads.get_for_project(session, project, fx["agent_session_row"], user)
    source = await session_step_source(session, project, user, row)
    conditions = await project_step_conditions(session, project.id, user)
    return await steps_page(session, source.windows, source.client, conditions, visible=set(source.threads))


async def _issue_tab(session: AsyncSession, fx: Fixtures, user: User, _a: dict[str, Any]) -> Any:
    from specivo.services.agent_timeline_service import AgentTimelineService

    issue = await _issue(session, fx["agent_issue"])
    project = await _project(session, issue.project_id, user)
    return await AgentTimelineService().page(session, user, project, issue)


_SEARCH = [
    Scenario("search.keyword.common", "search", _keyword(" ".join(COMMON))),
    Scenario("search.keyword.absent", "search", _keyword(ABSENT)),
    Scenario("search.keyword.phrase", "search", _keyword(f'"{COMMON[0]} {COMMON[1]}"')),
    Scenario("search.keyword.identifier", "search", _identifier, _identifier_prepare),
    Scenario("search.keyword.wiki", "search", _keyword(COMMON[0], "wiki")),
    Scenario("search.keyword.comments", "search", _keyword(COMMON[0], "comments")),
    Scenario("search.hybrid.global", "search", _hybrid(None)),
    Scenario("search.hybrid.global.logged", "search", _hybrid_logged(), write=True),
    Scenario("search.impression.record", "search", _impression_only, _impression_prepare, write=True),
    Scenario("search.hybrid.small_project", "search", _hybrid("small_project")),
    Scenario("search.hybrid.largest_project", "search", _hybrid("largest_project")),
    Scenario("search.semantic.with_count", "search", _semantic),
]
_LISTS = [
    Scenario("issues.list.default", "issues", _list({})),
    Scenario("issues.list.updated", "issues", _list({}, "updated_at:desc")),
    Scenario("issues.list.metadata", "issues", _list({"metadata_filters": [("component", "c3")]})),
    Scenario("issues.list.tag", "issues", _list({"tag_id": 1, "status": "all"})),
    Scenario(
        "issues.list.deep_cursor", "issues", _list({"status": "all"}, "updated_at:desc"), _deep_cursor, cold=False
    ),
    Scenario("issues.list.all_projects", "issues", _list({}, all_projects=True)),
    Scenario("issues.autocomplete.match", "issues", _autocomplete(COMMON[0])),
    Scenario("issues.autocomplete.no_match", "issues", _autocomplete(ABSENT)),
]
_TREES = [
    # The nested-set read does not depend on the reader.
    Scenario("tree.descendants.epic", "tree", _descendants, None, ADMIN_ONLY),
    Scenario("tree.children.visible", "tree", _children),
    Scenario(
        "tree.insert_subtask", "tree", _insert_subtask("last"), _subtask_prepare, ADMIN_ONLY, RequestClass.WRITE, True
    ),
    Scenario(
        "tree.insert_subtask.leftmost",
        "tree",
        _insert_subtask("first"),
        _subtask_prepare,
        ADMIN_ONLY,
        RequestClass.WRITE,
        write=True,
    ),
]
_WIKI = [
    # The wiki reads take no reader (the route checks the project before them): one reader is enough.
    Scenario("wiki.tree", "wiki", _wiki_tree, None, ADMIN_ONLY),
    Scenario("wiki.page", "wiki", _wiki_page, None, ADMIN_ONLY),
    Scenario("wiki.history", "wiki", _wiki_history, None, ADMIN_ONLY),
    Scenario("wiki.edit_chunk_diff", "wiki", _wiki_edit, _wiki_edit_prepare, ADMIN_ONLY, RequestClass.WRITE, True),
]
_GRAPH = [
    Scenario("links.hub.depth1", "links", _links(1)),
    Scenario("links.hub.depth2", "links", _links(2)),
    Scenario("links.suggested", "links", _suggested),
    Scenario("dashboard.activity", "dashboard", _dashboard),
]
_REPORT = RequestClass.REPORT
_REPORTS = [
    Scenario("audit.first_page", "audit", _audit(), None, ADMIN_ONLY, _REPORT),
    Scenario("audit.all_time", "audit", _audit(all_time=True), None, ADMIN_ONLY, _REPORT),
    Scenario("audit.project", "audit", _audit(largest_project=True), None, ADMIN_ONLY, _REPORT),
    Scenario("audit.ip", "audit", _audit(ip_address=AUDIT_IP), None, ADMIN_ONLY, _REPORT),
    Scenario("audit.former_login", "audit", _audit_former_login, None, ADMIN_ONLY, _REPORT),
    Scenario("ai.report.instance", "ai", _ai_report(project=False), None, ADMIN_ONLY, _REPORT),
    Scenario("ai.report.project", "ai", _ai_report(project=True), None, ("admin", "member", "broad"), _REPORT),
    Scenario("ai.budget.month", "ai", _budget_month, None, ADMIN_ONLY, _REPORT),
    Scenario(
        "ai.report.instance.raw_entries", "ai", _ai_report(project=False, rollup=False), None, ADMIN_ONLY, _REPORT
    ),
]
_AGENTS = [
    Scenario("agents.sessions.list", "agents", _sessions_list),
    Scenario("agents.sessions.steps", "agents", _session_steps, None, ADMIN_ONLY),
    Scenario("agents.issue_tab", "agents", _issue_tab),
]

SCENARIOS: tuple[Scenario, ...] = (*_SEARCH, *_LISTS, *_TREES, *_WIKI, *_GRAPH, *_REPORTS, *_AGENTS)


def select(names: list[str] | None) -> list[Scenario]:
    """The scenarios named (or whose group is named) in *names*; all of them when *names* is empty."""
    if not names:
        return list(SCENARIOS)
    chosen = [s for s in SCENARIOS if s.name in names or s.group in names or any(s.name.startswith(n) for n in names)]
    if not chosen:
        raise SystemExit(f"no scenario matches {names}")
    return chosen
