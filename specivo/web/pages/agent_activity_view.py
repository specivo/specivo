"""The view model of "On the agent's machine": a session's work activity as the templates show it.

Shared by the issue Agents tab (one per block) and the agent session page (one
for the session), which both render ``pages/issues/_agent_activity.html``. The
numbers come from :mod:`specivo.services.agent_work_summary`; this module only
formats them for the reader's locale and lays out the timeline bar. Nothing
here produces markup: the template escapes every name.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qsl

from specivo.core.i18n import format_duration
from specivo.services.agent_work_summary import ActivityTotals, BlockActivity, ThreadActivity
from specivo.web.pages.agent_session_sections import (
    SectionQuery,
    SessionIssue,
    issue_filter,
    join_query,
    page_of,
    pager,
    section_paging,
    with_query,
)
from specivo.web.pages.ai_usage._common import _fmt_int
from specivo.web.pagination import Paging

#: Items of each long list (files, commands, MCP servers, commits, spans, days) shown before "Show more",
#: and how many more each "Show more" loads.
LIST_STEP = 20
#: The lists capped that way, by their query parameter (``act_<name>``).
LISTS = ("files", "commands", "mcp", "commits", "spans", "days")
#: The most items of one list a URL may ask for.
_LIST_MAX = 100_000
#: Prefix of the activity's query parameters on the session page and the issue's Agents tab.
ACTIVITY_PREFIX = "act_"
#: The narrowest a timeline segment is drawn, in percent of the bar, so a short span stays visible.
_MIN_SEGMENT_PCT = 0.4


def totals_view(totals: ActivityTotals, locale: str) -> dict[str, Any]:
    files = [
        {"path": f.path, "edits": f.edits, "added": _fmt_int(f.added, locale), "removed": _fmt_int(f.removed, locale)}
        for f in totals.files
    ]
    return {
        "runs": totals.runs,
        "duration": format_duration(totals.seconds, locale),
        "categories": [
            {"category": c.category, "count": c.count, "duration": format_duration(c.seconds, locale)}
            for c in totals.categories
        ],
        "files_changed": totals.files_changed,
        "files_distinct": totals.files_distinct,
        "lines_added": _fmt_int(totals.lines_added, locale),
        "lines_removed": _fmt_int(totals.lines_removed, locale),
        "test_runs": totals.test_runs,
        "test_runs_failed": totals.test_runs_failed,
        "subagents_spawned": totals.subagents_spawned,
        "commands": [{"name": c.name, "count": c.count, "failed": c.failed} for c in totals.commands],
        "mcp_servers": [
            {"server": m.server, "count": m.count, "duration": format_duration(m.seconds, locale)}
            for m in totals.mcp_servers
        ],
        "files": files,
        "files_total": len(files),
        "files_outside": totals.files_outside,
        "commits": [
            {
                "sha": c.sha,
                "short": c.sha[:10],
                "branch": c.branch or "",
                "subject": c.subject or "",
                "committed_at": c.committed_at,
            }
            for c in totals.commits
        ],
        "agent_types": totals.agent_types,
    }


def _thread_view(thread: ThreadActivity, locale: str) -> dict[str, Any]:
    return {
        "kind": thread.thread_kind,
        "thread": (thread.thread or "")[:8],
        "agent_type": thread.agent_type or "",
        "totals": totals_view(thread.totals, locale),
        "days": [{"date": day.usage_date, "totals": totals_view(day.totals, locale)} for day in thread.days],
    }


def activity_view(
    activity: BlockActivity | None,
    locale: str,
    issues: dict[int, tuple[str, str]] | None = None,
    measured: Mapping[int | None, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """A block's work activity as the template shows it; ``None`` without any.

    *issues* (``{issue id: (display key, subject)}``, the issues the reader
    may see) labels the per-issue split of ``activity.issues``; the split is
    shown only when it has more than one row. A part on an issue missing from
    *issues* is labelled without its key or subject.

    *measured* (the session page: ``{issue id or None: measured time cell}``,
    see ``agent_sessions.measured_cell``) adds the measured wall clock and
    agent time to each row (``time``), and a row for every issue with
    measured time but no activity (``totals`` None). A part on an issue the
    reader cannot see never gets measured time.
    """
    if activity is None:
        return None
    axis = max((activity.axis_end - activity.axis_start).total_seconds(), 1.0)
    segments = []
    for segment in activity.timeline:
        left = (segment.start - activity.axis_start).total_seconds() / axis * 100
        width = max(segment.seconds / axis * 100, _MIN_SEGMENT_PCT)
        left = min(max(left, 0.0), 100.0 - _MIN_SEGMENT_PCT)
        segments.append(
            {
                "category": segment.category,
                "start": segment.start,
                "end": segment.end,
                "style": f"left:{left:.2f}%;width:{min(width, 100.0 - left):.2f}%",
            }
        )
    known = issues or {}
    times = measured or {}

    def row(issue_id: int | None, totals: dict[str, Any] | None) -> dict[str, Any]:
        key, subject = known.get(issue_id, ("", "")) if issue_id is not None else ("", "")
        kind = "none" if issue_id is None else ("issue" if key else "hidden")
        return {
            "kind": kind,
            "key": key,
            "subject": subject,
            "totals": totals,
            "time": times.get(issue_id) if kind != "hidden" else None,
        }

    listed = {part.issue_id for part in activity.issues}
    # Issues with measured time but no activity follow the activity's parts, the longest first.
    extra = sorted(
        (row(issue_id, None) for issue_id in times if issue_id not in listed),
        key=lambda r: -int(r["time"]["wall_seconds"]) if r["time"] else 0,
    )
    rows = [row(part.issue_id, totals_view(part.totals, locale)) for part in activity.issues] + extra
    # "No issue" (at most one row) stays last.
    by_issue = [r for r in rows if r["kind"] != "none"] + [r for r in rows if r["kind"] == "none"]
    if len(by_issue) < 2:
        by_issue = []
    return {
        "totals": totals_view(activity.totals, locale),
        "threads": [_thread_view(thread, locale) for thread in activity.threads],
        "segments": segments,
        "axis_start": activity.axis_start,
        "axis_end": activity.axis_end,
        "truncated": activity.truncated,
        "segments_omitted": activity.segments_omitted,
        "by_issue": by_issue,
        "by_issue_measured": any(r["time"] for r in by_issue),
    }


def _count(text: str | None) -> int:
    """A list's shown count from the query: a multiple of :data:`LIST_STEP`, at least one step."""
    value = text or ""
    if not (value.isascii() and value.isdecimal() and len(value) <= 6):
        return LIST_STEP
    number = min(max(int(value), LIST_STEP), _LIST_MAX)
    return (number + LIST_STEP - 1) // LIST_STEP * LIST_STEP


@dataclass(frozen=True)
class ActivityState:
    """The URL state of "On the agent's machine": the threads' page, the by-issue table's page and issue filter,
    how many items of each long list are shown, and the thread opened by a "Show more" inside it.

    Parameters (all under :data:`ACTIVITY_PREFIX`): ``act_threads_page``/``act_threads_per_page``,
    ``act_by_page``/``act_by_per_page``/``act_by_issue``, ``act_files``, ``act_commands``, ``act_mcp``,
    ``act_commits``, ``act_spans``, ``act_days`` and ``act_open``.
    """

    threads: Paging = field(default_factory=section_paging)
    by_issue: SectionQuery = field(default_factory=lambda: SectionQuery(f"{ACTIVITY_PREFIX}by_", section_paging()))
    shown: tuple[tuple[str, int], ...] = tuple((name, LIST_STEP) for name in LISTS)
    open: int | None = None

    @classmethod
    def read(cls, params: Mapping[str, str]) -> ActivityState:
        p = ACTIVITY_PREFIX
        opened = params.get(f"{p}open", "")
        return cls(
            threads=section_paging(params.get(f"{p}threads_page", ""), params.get(f"{p}threads_per_page", "")),
            by_issue=SectionQuery.read(f"{p}by_", params),
            shown=tuple((name, _count(params.get(f"{p}{name}"))) for name in LISTS),
            open=int(opened) if opened.isascii() and opened.isdecimal() and len(opened) <= 6 else None,
        )

    def count(self, name: str) -> int:
        return dict(self.shown).get(name, LIST_STEP)

    def more(self, name: str, thread: int | None = None) -> ActivityState:
        """This state with one more step of list *name* (opened in *thread* when the link is inside one)."""
        shown = tuple((n, c + LIST_STEP if n == name else c) for n, c in self.shown)
        return replace(self, shown=shown, open=thread)

    def pairs(self, *, without: str = "") -> list[tuple[str, str]]:
        """The state as query pairs, defaults left out; *without* ``threads`` or ``by`` leaves that pager's page out."""
        p = ACTIVITY_PREFIX
        out: list[tuple[str, str]] = []
        if without != "threads":
            out += [(f"{p}threads_{k}", v) for k, v in self.threads.params()]
        out += self.by_issue.filter_pairs()
        if without != "by":
            out += [(f"{p}by_{k}", v) for k, v in self.by_issue.paging.params()]
        out += [(f"{p}{name}", str(count)) for name, count in self.shown if count != LIST_STEP]
        if self.open is not None:
            out.append((f"{p}open", str(self.open)))
        return out


@dataclass(frozen=True)
class ActivityNav:
    """Where the activity's links go: the page (``href``, without JavaScript) and the partial (``hx-get``).

    Both take the same parameters: *query* (the embedding page's own, kept)
    plus the :class:`ActivityState`. *select* is the ``hx-select`` of a partial
    that answers more than the section (the issue's Agents tab). With
    *suggest_url* the by-issue table has the issue filter, suggesting and
    matching *issues* only.
    """

    page_url: str
    partial_url: str
    query: str = ""
    select: str = ""
    suggest_url: str = ""
    issues: Mapping[str, SessionIssue] = field(default_factory=dict)

    def link(self, state: ActivityState) -> dict[str, str]:
        query = join_query(self.query, state.pairs())
        return {"href": with_query(self.page_url, query), "hx": with_query(self.partial_url, query)}


def _capped(items: list[Any], count: int, more: dict[str, str]) -> dict[str, Any]:
    return {
        "items": items[:count],
        "total": len(items),
        "step": LIST_STEP,
        "more": more if len(items) > count else None,
    }


def _lists(totals: dict[str, Any], state: ActivityState, nav: ActivityNav, thread: int | None) -> dict[str, Any]:
    """*totals* with its long lists capped (``<name>_list``: items, total, the "Show more" link or None)."""
    out = dict(totals)
    for name, key in (("files", "files"), ("commands", "commands"), ("mcp", "mcp_servers"), ("commits", "commits")):
        out[f"{name}_list"] = _capped(totals[key], state.count(name), nav.link(state.more(name, thread)))
    return out


def paged_activity(view: dict[str, Any] | None, state: ActivityState, nav: ActivityNav) -> dict[str, Any] | None:
    """:func:`activity_view`'s *view* as one page: threads and by-issue rows paged, long lists capped.

    The totals, the chips and the bar stay those of all the activity. A list's count (``act_files`` and
    so on) applies to that list everywhere in the section, the totals' and every thread's; a "Show more"
    inside a thread also opens that thread (``act_open``). ``state`` is the state shown, pages clamped.
    """
    if view is None:
        return None
    out = dict(view)
    out["nav"] = nav
    out["totals"] = _lists(view["totals"], state, nav, None)
    segments = view["segments"]
    out["spans"] = _capped(segments, state.count("spans"), nav.link(state.more("spans")))
    out["spans_open"] = state.count("spans") > LIST_STEP

    all_threads = view["threads"]
    page, threads_paging = page_of(all_threads, state.threads)
    state = replace(state, threads=threads_paging)
    threads = []
    for offset, thread in enumerate(page):
        index = threads_paging.offset + offset
        item = dict(thread)
        item["index"] = index
        item["open"] = state.open == index
        item["totals"] = _lists(thread["totals"], state, nav, index)
        item["days_list"] = _capped(thread["days"], state.count("days"), nav.link(state.more("days", index)))
        threads.append(item)
    out["threads"] = threads
    out["several"] = len(all_threads) > 1
    out["threads_pager"] = pager(
        len(all_threads),
        threads_paging,
        nav.page_url,
        nav.partial_url,
        f"{ACTIVITY_PREFIX}threads_",
        join_query(nav.query, state.pairs(without="threads")),
        prefixed_partial=True,
        select=nav.select,
    )

    rows = view["by_issue"]
    out["by_issue_filter"] = None
    q = state.by_issue
    if rows and nav.suggest_url:
        if q.issue:
            # Only a visible issue of the session matches: a key the reader may not see matches nothing.
            rows = [r for r in rows if r["kind"] == "issue" and r["key"] == q.issue and q.issue in nav.issues]
        keep = [(k, v) for k, v in state.pairs(without="by") if not k.startswith(q.prefix)]
        keep += [(f"{q.prefix}{k}", v) for k, v in q.paging.params() if k == "per_page"]
        out["by_issue_filter"] = issue_filter(
            q,
            nav.issues,
            page_url=nav.page_url,
            partial_url=nav.partial_url,
            suggest_url=nav.suggest_url,
            testid="activity-by-issue-filter",
            keep=[*_pairs(nav.query), *keep],
            select=nav.select,
        )
    by_page, by_paging = page_of(rows, q.paging)
    state = replace(state, by_issue=q.with_paging(by_paging))
    out["by_issue_rows"] = by_page
    out["state"] = state
    out["by_issue_pager"] = pager(
        len(rows),
        by_paging,
        nav.page_url,
        nav.partial_url,
        q.prefix,
        join_query(nav.query, state.pairs(without="by")),
        prefixed_partial=True,
        select=nav.select,
    )
    return out


def _pairs(query: str) -> list[tuple[str, str]]:
    return parse_qsl(query)


__all__ = [
    "ACTIVITY_PREFIX",
    "LISTS",
    "LIST_STEP",
    "ActivityNav",
    "ActivityState",
    "activity_view",
    "paged_activity",
    "totals_view",
]
