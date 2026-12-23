"""The AI usage tab of an issue: what the feature cost, at a glance, with its sessions a page at a time.

- ``/partials/issues/{key}/ai-usage/``: the tab, loaded by htmx when it opens
  on the issue page, and swapped in again by the tab's own links;
- ``/issue/{key}/ai-usage/``: the same view as a page of its own, so every
  link of the tab (sub-issue switch, pages, page sizes) also works without
  JavaScript and can be shared.

What it shows (:func:`_summary`): the headline numbers (spend, API-equivalent
value, tokens, entries, people, first and last day, and the measured agent
time: wall clock first, the summed agent time second), spend by person, by tool
and by model (the largest few and one "other"), spend over time when the
usage spans :data:`CHART_MIN_DAYS` days or more, and the sessions (the
entries, newest first, :data:`PAGE_SIZES` per page). An issue with sub-issues
counts their usage too unless the reader switches to "this issue only"
(``sub=0``); without sub-issues there is no switch.

Every number comes from :class:`AiSpendReportService` over the issue's
entries the reader may read, with the project report's rules: seat cost is
part of the spend only for a reader who sees every entry of the project in
the range (``sees_every_entry``), otherwise it is left out and the tab says
so. The totals are SQL sums over all entries, never over the page shown. The
summary is cached per reader like the report charts
(:func:`~specivo.web.pages.ai_usage.charts.cached_chart_payload`: keyed by the issue,
the switch, the reader and what they may see, and the project's data version);
each request spends one AI report from the reader's budget
(:func:`~specivo.core.ai_report_limits.enforce_ai_report_rate_limit`).

The Time tab's "Agent time (measured)" block (:func:`agent_time_block`, served
by ``/partials/issues/{key}/agent-time/``) is built here too, with the same
sub-issue switch (:class:`AgentTimeState`), the same visibility and the same
kind of cache.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any, ClassVar
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.ai_report_limits import enforce_ai_report_rate_limit
from specivo.core.app_url import prefixed
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import format_date, format_duration, get_locale
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.agent_time_service import AgentTime, AgentTimeService
from specivo.services.ai_spend_report_service import (
    MAX_RANGE_DAYS,
    AiSpendReportService,
    ReportFilters,
    ReportRow,
    SpendReport,
    fold_rows,
)
from specivo.services.ai_usage_chart_service import NEUTRAL_SLOT, TOP_N, AiUsageChartService, color_slots
from specivo.services.ai_usage_service import AiUsageService, issue_subtree_ids
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, ai_usage_visibility, check_permission
from specivo.web.deps import get_templates, require_user
from specivo.web.pages.ai_spend_reports.people import _initials
from specivo.web.pages.ai_spend_reports.view import _short_int, _version_stmt
from specivo.web.pages.ai_usage._common import _fmt_int, _project_for
from specivo.web.pages.ai_usage.charts import _charts_view, cached_chart_payload
from specivo.web.pages.ai_usage.rows import _money_view, _rows, _tool_names
from specivo.web.pagination import paging_from_text
from specivo.web.project_navigation import load_project_navigation

router = APIRouter(tags=["web-ai-usage"], include_in_schema=False)

_reports = AiSpendReportService()
_usage = AiUsageService()
_issues = IssueService()
_agent_time = AgentTimeService()

#: Page sizes of the sessions list; the first is the default.
PAGE_SIZES = (10, 25, 50)
#: Bars of the "by tool" and "by model" lists; the rest are one "other" bar.
BARS = TOP_N
#: Person cards shown; the rest are counted.
PEOPLE = TOP_N
#: The spend-over-time chart is drawn when the usage spans at least this many days.
CHART_MIN_DAYS = 4
#: Where the user guide explains how usage is attributed to an issue.
ATTRIBUTION_GUIDE_URL = "https://specivo.io/docs/specivo/ai-agents/reporting-ai-usage/#which-issue-the-usage-counts-for"
#: Where the user guide explains measured agent time.
AGENT_TIME_GUIDE_URL = "https://specivo.io/docs/specivo/ai-agents/reporting-ai-usage/#measured-agent-time"


@dataclass
class TabState:
    """The tab's state, all of it in the URL: the sub-issue switch and the sessions page.

    Other lazily loaded issue tabs with the same switch and paging subclass it
    with their own ``segment`` (the last part of the tab's URLs) and ``page_sizes``.
    """

    #: The tab's URLs: ``/issue/{key}/<segment>/`` and ``/partials/issues/{key}/<segment>/``.
    segment: ClassVar[str] = "ai-usage"
    #: The page sizes the tab offers; the first is the default.
    page_sizes: ClassVar[tuple[int, ...]] = PAGE_SIZES

    issue_key: str
    #: Whether the issue has sub-issues (only then is there a switch).
    has_children: bool
    #: Whether the numbers include the sub-issues' usage.
    sub: bool
    #: The page shown (1-based) and its size.
    page: int = 1
    per_page: int = PAGE_SIZES[0]

    @classmethod
    def read(cls, issue_key: str, has_children: bool, sub: str, page: str, per_page: str) -> TabState:
        """Clean the query: unknown values fall back to the defaults (sub-issues included when there are any)."""
        sizes = cls.page_sizes
        paging = paging_from_text(page, per_page, default=sizes[0], sizes=sizes)
        return cls(
            issue_key=issue_key,
            has_children=has_children,
            sub=has_children and sub != "0",
            page=paging.page,
            per_page=paging.per_page,
        )

    @property
    def offset(self) -> int:
        """Rows before this page."""
        return (self.page - 1) * self.per_page

    @property
    def limit(self) -> int:
        """Rows on this page."""
        return self.per_page

    def query(self, **override: Any) -> str:
        """The query of this state with *override*, defaults left out."""
        values: dict[str, Any] = {"sub": self.sub, "page": self.page, "per_page": self.per_page, **override}
        params = {
            "sub": "0" if self.has_children and not values["sub"] else "",
            "page": str(values["page"]) if values["page"] > 1 else "",
            "per_page": str(values["per_page"]) if values["per_page"] != self.page_sizes[0] else "",
        }
        return urlencode({k: v for k, v in params.items() if v})

    def link(self, **override: Any) -> dict[str, str]:
        """The page URL (``href``, works without JavaScript) and the partial URL (``hx-get``) of a state."""
        query = self.query(**override)
        suffix = f"?{query}" if query else ""
        return {
            "href": f"/issue/{self.issue_key}/{self.segment}/{suffix}",
            "hx": f"/partials/issues/{self.issue_key}/{self.segment}/{suffix}",
        }


def _issue_version_stmt(project: Project) -> Any:
    """The data version of an issue view's cache: the project's entries and plans, and its issues.

    The issues' count and latest change are part of it, so a sub-issue made
    private, moved or deleted is not shown from a cached summary.
    """
    return _version_stmt(project).add_columns(
        select(func.count(Issue.id)).where(Issue.project_id == project.id).scalar_subquery(),
        select(func.max(Issue.updated_at)).where(Issue.project_id == project.id).scalar_subquery(),
    )


class AgentTimeState(TabState):
    """The sub-issue switch of the Time tab's agent time block.

    The switch links swap the block (``hx``); without JavaScript they open the
    issue's AI usage page with the same switch, which shows the same two numbers.
    """

    segment: ClassVar[str] = "agent-time"

    def link(self, **override: Any) -> dict[str, str]:
        query = self.query(**override, page=1, per_page=self.page_sizes[0])
        suffix = f"?{query}" if query else ""
        return {
            "href": f"/issue/{self.issue_key}/{TabState.segment}/{suffix}",
            "hx": f"/partials/issues/{self.issue_key}/{self.segment}/{suffix}",
        }


async def can_open_ai_usage(db: AsyncSession, user: User, project: Project) -> bool:
    """Whether the issue page offers *user* the AI usage of *project*'s issues: ``view_ai_usage`` or ``log_ai_usage``.

    The gate of the AI usage tab and of the Time tab's agent time block.
    """
    if user.is_anonymous:
        return False
    return await check_permission(user, project.id, Permission.VIEW_AI_USAGE, db) or await check_permission(
        user, project.id, Permission.LOG_AI_USAGE, db
    )


def agent_time_view(agent: AgentTime) -> dict[str, Any]:
    """What the views show of *agent*: the durations formatted for the active locale, the notes as flags."""
    if not agent.estimate_hours:
        estimate = ""
    elif agent.estimate_counted_hours >= agent.estimate_hours:
        estimate = "counted"
    elif agent.estimate_counted_hours > 0:
        estimate = "partly"
    else:
        estimate = "not_counted"
    return {
        "measured": agent.measured,
        "wall": format_duration(agent.wall_seconds),
        "sum": format_duration(agent.active_seconds),
        "wall_seconds": agent.wall_seconds,
        "active_seconds": agent.active_seconds,
        "sessions": agent.sessions,
        "measured_entries": agent.measured_entries,
        "unmeasured_entries": agent.unmeasured_entries,
        "partly": agent.partly_measured,
        "versions": list(agent.versions),
        "several_versions": len(agent.versions) > 1,
        "partial_view": agent.partial_view,
        "estimate": estimate,
        "estimate_hours": format_duration(float(agent.estimate_hours) * 3600),
        "estimate_counted_hours": format_duration(float(agent.estimate_counted_hours) * 3600),
    }


async def agent_time_block(db: AsyncSession, user: User, project: Project, issue: Issue, sub: str) -> dict[str, Any]:
    """The context of the Time tab's agent time block (``pages/issues/_tab_time_agent.html``).

    The measured numbers are cached like the AI usage tab's summary (per
    issue, switch, reader and what they may see, and the project's data
    version); the agent-logged estimate follows time entries, so it is read
    each time (one query).
    """
    has_children = bool(await db.scalar(select(exists().where(Issue.parent_id == issue.id))))
    state = AgentTimeState.read(issue.display_key, has_children, sub, "", "")

    async def build() -> dict[str, Any] | None:
        agent = await _agent_time.for_issue(db, user, project, issue, include_subissues=state.sub, estimate=False)
        return agent.to_cache()

    parts = {
        "issue": issue.id,
        "sub": state.sub,
        "viewer": user.id,
        "admin": bool(user.is_admin),
        "visibility": await ai_usage_visibility(db, user, project),
    }
    prefix = f"aiu:issue-agent-time:{project.id}:{issue.id}:{user.id}"
    cached = await cached_chart_payload(db, prefix, parts, _issue_version_stmt(project), build)
    agent = AgentTime.from_cache(cached) if cached else AgentTime()
    ids = issue_subtree_ids(issue.id) if state.sub else [issue.id]
    hours, counted = await _agent_time.agent_logged_estimate(db, user, project, ids)
    agent = replace(agent, estimate_hours=hours, estimate_counted_hours=counted)
    return {
        "issue": issue,
        "state": state,
        "agent": agent_time_view(agent),
        "sub_links": {"on": state.link(sub=True), "off": state.link(sub=False)},
        "guide_url": AGENT_TIME_GUIDE_URL,
    }


def _filters(issue: Issue, sub: bool) -> ReportFilters:
    return ReportFilters(issue_tree_id=issue.id) if sub else ReportFilters(issue_id=issue.id)


def _spend(row: ReportRow) -> Decimal:
    return row.total_spend.total.amount if row.total_spend is not None else Decimal(0)


def _api(row: ReportRow) -> Decimal:
    return row.api_equivalent.total.amount if row.api_equivalent is not None else Decimal(0)


def _width(part: Decimal, largest: Decimal) -> float:
    """A bar width (0-100) relative to the largest bar."""
    if largest <= 0 or part <= 0:
        return 0.0
    return round(min(float(part / largest * 100), 100.0), 1)


def _grouped(report: SpendReport, dim: str) -> list[tuple[Any, str, ReportRow]]:
    """The report's rows summed per value of *dim*: ``(key, label, row)``, largest spend (then value) first."""
    parts: dict[Any, list[ReportRow]] = defaultdict(list)
    labels: dict[Any, str] = {}
    for row in report.rows:
        key = row.key.get(dim)
        parts[key].append(row)
        labels.setdefault(key, row.labels.get(dim, "") or "")
    out = [(key, labels[key], fold_rows(rows, report.currency, report.seat_cost_shown)) for key, rows in parts.items()]
    out.sort(key=lambda g: (-_spend(g[2]), -_api(g[2]), g[1].lower()))
    return out


def _stack_slots(chart: dict[str, Any] | None, dim: str) -> dict[str, int]:
    """The colour slots of the chart's stack for *dim* (``{key: slot}``), empty without a chart."""
    stack = ((chart or {}).get("stacks") or {}).get(dim) or {}
    return {str(k): int(c) for k, c in zip(stack.get("keys") or [], stack.get("colors") or [], strict=False)}


def _bars(
    groups: list[tuple[Any, str, ReportRow]],
    measure: str,
    slots: dict[str, int],
    report: SpendReport,
    locale: str,
    names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A compact bar list: the largest :data:`BARS` groups and one "other" bar summing the rest."""
    value = _spend if measure == "spend" else _api

    def text(row: ReportRow) -> str:
        summary = row.total_spend if measure == "spend" else row.api_equivalent
        return summary.total.format(locale) if summary is not None else "–"

    shown, rest = (groups, []) if len(groups) <= BARS + 1 else (groups[:BARS], groups[BARS:])
    fallback = color_slots(str(k) for k, _label, _row in shown)
    largest = max((value(r) for _k, _l, r in shown), default=Decimal(0))
    bars = [
        {
            "label": (names or {}).get(str(key), label) or label or "–",
            "slot": slots.get(str(key), NEUTRAL_SLOT) if slots else fallback[str(key)],
            "amount": text(row),
            "entries": row.entries,
            "width": _width(value(row), largest),
        }
        for key, label, row in shown
    ]
    other = None
    if rest:
        folded = fold_rows([r for _k, _l, r in rest], report.currency, report.seat_cost_shown)
        other = {"groups": len(rest), "amount": text(folded), "entries": folded.entries}
    return {"bars": bars, "other": other}


async def _span(db: AsyncSession, user: User, project: Project, filters: ReportFilters) -> tuple[date, date] | None:
    """The first and last day of the issue's counted entries the reader may read (one min/max)."""
    conditions = await _usage._list_conditions(db, user, project=project, issue_id=filters.issue_id, excluded=False)
    stmt = select(func.min(AiUsageEntry.usage_date), func.max(AiUsageEntry.usage_date)).where(
        *conditions, *filters.conditions()
    )
    first, last = (await db.execute(stmt)).one()
    return (first, last) if first is not None else None


async def _summary(
    db: AsyncSession, user: User, project: Project, issue: Issue, state: TabState
) -> dict[str, Any] | None:
    """Headline numbers, people, tools, models and the time chart of the issue (None without usage).

    One spend report grouped by person, tool and model (folded per dimension
    here), the report's drill facts, and the time chart; bounded whatever the
    number of entries. Cached per reader (see the module docstring).
    """
    filters = _filters(issue, state.sub)

    async def build() -> dict[str, Any] | None:
        span = await _span(db, user, project, filters)
        if span is None:
            return None
        first, last = span
        clipped = (last - first).days + 1 > MAX_RANGE_DAYS
        if clipped:
            first = last - timedelta(days=MAX_RANGE_DAYS - 1)
        report = await _reports.report(
            db,
            user,
            project=project,
            date_from=first,
            date_to=last,
            group_by=("user", "tool", "model"),
            filters=filters,
            sort="spend",
            # The tab shows agent time from its own summary (AgentTimeService.for_issue).
            with_agent_time=False,
        )
        if not report.totals.entries:
            return None
        facts = await _reports.drill_facts(
            db, user, project=project, date_from=first, date_to=last, filters=filters, dim=None
        )
        names = await _tool_names(db)
        locale = get_locale()
        chart = None
        if (last - first).days + 1 >= CHART_MIN_DAYS:
            charts = await AiUsageChartService().report_charts(
                db,
                user,
                project=project,
                date_from=first,
                date_to=last,
                currency=report.currency,
                rate_policy=report.rate_policy,
                filters=filters,
                tool_names=names,
            )
            view = _charts_view(charts)
            if view and not view.get("too_long"):
                chart = {"time": view["time"], "bucket": view["bucket"], "unpriced": view["unpriced"]}
        agent = await _agent_time.for_issue(db, user, project, issue, include_subissues=state.sub, estimate=False)
        totals = report.totals
        total_spend = _spend(totals)
        # Bars measure spend; when nothing in view has any (a seat the reader may not see), the value.
        measure = "spend" if total_spend > 0 else "api"
        time = chart["time"] if chart else None

        people_groups = _grouped(report, "user")
        user_slots = _stack_slots(time, "user") or {
            str(k): s for k, s in color_slots(str(k) for k, _l, _r in people_groups).items()
        }
        value = _spend if measure == "spend" else _api
        largest = max((value(r) for _k, _l, r in people_groups), default=Decimal(0))
        people = []
        for uid, name, row in people_groups[:PEOPLE]:
            usage = facts.usage.get(uid)
            people.append(
                {
                    "name": name or str(uid),
                    "initials": _initials(name or str(uid)),
                    "slot": user_slots.get(str(uid), NEUTRAL_SLOT),
                    "spend": row.total_spend.total.format(locale) if row.total_spend is not None else "–",
                    "api": row.api_equivalent.total.format(locale) if row.api_equivalent is not None else "–",
                    "entries": row.entries,
                    "width": _width(value(row), largest),
                    "tools": [names.get(t, t) for t in usage.tools] if usage else [],
                }
            )
        return {
            "currency": report.currency,
            "first": first.isoformat(),
            "last": last.isoformat(),
            "first_text": format_date(span[0] if not clipped else first, "yMMMd"),
            "last_text": format_date(last, "yMMMd"),
            "clipped": clipped,
            "days": facts.days,
            "entries": totals.entries,
            "unpriced": totals.unpriced_entries,
            "unpriced_models": [{"model": m, "count": n} for m, n in report.unpriced_models],
            "people_count": facts.people,
            "tokens": _fmt_int(totals.total_tokens, locale),
            "tokens_short": _short_int(totals.total_tokens, locale),
            "spend": _money_view(totals.total_spend, locale) if totals.total_spend is not None else None,
            "api": _money_view(totals.api_equivalent, locale) if totals.api_equivalent is not None else None,
            "seat_shown": report.seat_cost_shown,
            "seat_hidden": report.seat_cost_hidden,
            "measure": measure,
            "people": people,
            "people_more": max(0, len(people_groups) - PEOPLE),
            "user_slots": user_slots,
            "tools": _bars(_grouped(report, "tool"), measure, _stack_slots(time, "tool"), report, locale, names),
            "models": _bars(_grouped(report, "model"), measure, _stack_slots(time, "model"), report, locale),
            "chart": chart,
            "agent_time": agent_time_view(agent),
        }

    parts = {
        "issue": issue.id,
        "sub": state.sub,
        "viewer": user.id,
        "admin": bool(user.is_admin),
        "visibility": await ai_usage_visibility(db, user, project),
        "filters": filters.cache_parts(),
    }
    prefix = f"aiu:issue-tab:{project.id}:{issue.id}:{user.id}"
    return await cached_chart_payload(db, prefix, parts, _issue_version_stmt(project), build)


async def _sessions(
    db: AsyncSession,
    user: User,
    project: Project,
    issue: Issue,
    state: TabState,
    summary: dict[str, Any],
    return_to: str,
) -> dict[str, Any]:
    """One page of the counted entries, newest first, each with its spend (seat share where shown)."""
    issue_args: dict[str, Any] = {"issue_tree_id": issue.id} if state.sub else {"issue_id": issue.id}
    first, last = date.fromisoformat(summary["first"]), date.fromisoformat(summary["last"])
    entries, total = await _usage.list_entries(
        db,
        user,
        project=project,
        date_from=first if summary["clipped"] else None,
        excluded=False,
        offset=state.offset,
        limit=state.limit,
        **issue_args,
    )
    if not entries and state.offset and total:
        # A page past the end (entries were deleted since): show the last page instead.
        state.page = (total - 1) // state.per_page + 1
        entries, total = await _usage.list_entries(
            db,
            user,
            project=project,
            date_from=first if summary["clipped"] else None,
            excluded=False,
            offset=state.offset,
            limit=state.limit,
            **issue_args,
        )
    refs = await _usage.references(db, user, entries)
    rows = await _rows(db, user, entries, refs)
    spend = await _reports.entry_spend(
        db,
        user,
        project=project,
        date_from=min((e.usage_date for e in entries), default=first),
        date_to=max((e.usage_date for e in entries), default=last),
        entry_ids=[e.id for e in entries],
        currency=summary["currency"],
    )
    locale = get_locale()
    slots: dict[str, int] = summary.get("user_slots") or {}
    for entry, row in zip(entries, rows, strict=True):
        priced = spend.get(entry.id)
        row["spend"] = priced.total_spend.total.format(locale) if priced and priced.total_spend else "–"
        row["slot"] = slots.get(str(entry.user_id), NEUTRAL_SLOT)
        row["tokens_short"] = _short_int(sum(entry.all_tokens().values()), locale)
    pages = []
    last_page = (total - 1) // state.limit if total else 0
    current = state.offset // state.limit
    for page in range(last_page + 1):
        if page in (0, last_page) or abs(page - current) <= 2:
            pages.append({"number": page + 1, "current": page == current, **state.link(page=page + 1)})
        elif not pages[-1].get("gap"):
            pages.append({"gap": True})
    return {
        "rows": rows,
        "total": total,
        "first": state.offset + 1 if total else 0,
        "last": min(state.offset + state.limit, total),
        "pages": pages if last_page else [],
        "prev": state.link(page=state.page - 1) if current > 0 else None,
        "next": state.link(page=state.page + 1) if current < last_page else None,
        "sizes": [{"size": s, "current": s == state.per_page, **state.link(page=1, per_page=s)} for s in PAGE_SIZES],
        "return_to": return_to,
        "show_issue": state.sub,
    }


async def _context(
    request: Request,
    response: Response,
    db: AsyncSession,
    user: User,
    issue_ref: str,
    sub: str,
    page: str,
    per_page: str,
) -> dict[str, Any]:
    """Everything the tab shows; raises ``NotFoundError`` for an issue the reader cannot see."""
    issue = await _issues.get_by_display_key(db, issue_ref, user=user)
    project = await _project_for(db, user, issue.project_key)
    await enforce_ai_report_rate_limit(request, response, user)
    has_children = bool(await db.scalar(select(exists().where(Issue.parent_id == issue.id))))
    state = TabState.read(issue.display_key, has_children, sub, page, per_page)
    summary = await _summary(db, user, project, issue, state)
    # A next= value: the path the browser asks for, so the prefix is part of it.
    return_to = prefixed(f"/issue/{issue.display_key}/#ai-usage")
    sessions = await _sessions(db, user, project, issue, state, summary, return_to) if summary else None
    excluded_args: dict[str, Any] = {"issue_tree_id": issue.id} if state.sub else {"issue_id": issue.id}
    _none, excluded = await _usage.list_entries(db, user, project=project, excluded=True, limit=0, **excluded_args)
    base = f"/projects/{project.key}/ai-usage/"
    report_url = ""
    if summary:
        report_url = f"{base}report/?" + urlencode(
            {
                "preset": "custom",
                "from_date": summary["first"],
                "to_date": summary["last"],
                "issue": issue.display_key,
                "group": "user",
            }
        )
    return {
        "user": user,
        "issue": issue,
        "project": project,
        "state": state,
        "summary": summary,
        "sessions": sessions,
        "excluded": excluded,
        "can_log": await check_permission(user, project.id, Permission.LOG_AI_USAGE, db),
        "log_url": f"{base}new/?" + urlencode({"issue": issue.display_key, "next": return_to}),
        "list_url": f"{base}?" + urlencode({"issue": issue.display_key}),
        "excluded_url": f"{base}?" + urlencode({"issue": issue.display_key, "status": "excluded"}),
        "report_url": report_url,
        "sub_links": {"on": state.link(sub=True, page=1), "off": state.link(sub=False, page=1)},
        "guide_url": ATTRIBUTION_GUIDE_URL,
        "agent_time_guide_url": AGENT_TIME_GUIDE_URL,
    }


@router.get("/partials/issues/{issue_ref}/ai-usage/", response_class=HTMLResponse)
async def issue_ai_usage_partial(
    issue_ref: str,
    request: Request,
    response: Response,
    user: Annotated[User, Depends(require_user)],
    db: AsyncSession = DB_SESSION,
    sub: str = Query(""),
    page: str = Query(""),
    per_page: str = Query(""),
) -> Response:
    """The issue's AI usage tab (loaded when opened, and by the tab's own links)."""
    try:
        context = await _context(request, response, db, user, issue_ref, sub, page, per_page)
    except NotFoundError:
        return HTMLResponse("", status_code=404)
    return get_templates().TemplateResponse(request, "pages/ai_usage/_issue_tab.html", context=context)


@router.get("/issue/{issue_ref}/ai-usage/", response_class=HTMLResponse)
async def issue_ai_usage_page(
    issue_ref: str,
    request: Request,
    response: Response,
    user: Annotated[User, Depends(require_user)],
    db: AsyncSession = DB_SESSION,
    sub: str = Query(""),
    page: str = Query(""),
    per_page: str = Query(""),
) -> Response:
    """The issue's AI usage as a page of its own: the tab's links without JavaScript, and a shareable view."""
    context = await _context(request, response, db, user, issue_ref, sub, page, per_page)
    context["active_project"] = context["project"]
    await load_project_navigation(request, db, user, context["project"])
    return get_templates().TemplateResponse(request, "pages/ai_usage/issue.html", context=context)
