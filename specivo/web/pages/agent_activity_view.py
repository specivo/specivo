"""The view model of "On the agent's machine": a session's work activity as the templates show it.

Shared by the issue Agents tab (one per block) and the agent session page (one
for the session), which both render ``pages/issues/_agent_activity.html``. The
numbers come from :mod:`specivo.services.agent_work_summary`; this module only
formats them for the reader's locale and lays out the timeline bar. Nothing
here produces markup: the template escapes every name.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from specivo.core.i18n import format_duration
from specivo.services.agent_work_summary import ActivityTotals, BlockActivity, ThreadActivity
from specivo.web.pages.ai_usage._common import _fmt_int

#: Edited files listed before the rest are folded under "Show all".
FILES_SHOWN = 20
#: Timeline segments listed in the text alternative of the bar.
SPANS_LISTED = 100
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
        "files_shown": files[:FILES_SHOWN],
        "files_more": files[FILES_SHOWN:],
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
        "spans_listed": segments[:SPANS_LISTED],
        "axis_start": activity.axis_start,
        "axis_end": activity.axis_end,
        "truncated": activity.truncated,
        "segments_omitted": activity.segments_omitted,
        "by_issue": by_issue,
        "by_issue_measured": any(r["time"] for r in by_issue),
    }


__all__ = ["FILES_SHOWN", "SPANS_LISTED", "activity_view", "totals_view"]
