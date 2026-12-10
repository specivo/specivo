"""``specivo_knowledge_report`` and ``specivo_dismiss_finding``: the knowledge health report over MCP.

Thin over ``knowledge_health_report``, which the REST routes use too: the
same rules, the same filtering for the caller and the same checks on a
dismissal. Each call writes one ``resource_access`` row (``_log_tool``).

The report is text grouped by rule. Titles and the refs a broken link points
at were written by people, so each is one line (``one_line``); the reasons
are the rules' own words.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.mcp.tools._common import _log_tool
from specivo.mcp.untrusted import one_line
from specivo.services import decision_access, knowledge_health_report
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.services.knowledge_health_report import Report, ReportedFinding

REPORT_TOOL = "specivo_knowledge_report"
DISMISS_TOOL = "specivo_dismiss_finding"
#: The most findings one report call lists.
LIMIT_MAX = 100
#: The facts a line shows of a broken link finding.
_LISTED_TARGETS = 5


def _facts_text(reported: ReportedFinding) -> str:
    facts: dict[str, Any] = reported.finding.facts
    if "targets" in facts:
        shown = ", ".join(one_line(str(t)) for t in facts["targets"][:_LISTED_TARGETS])
        more = facts["count"] - min(len(facts["targets"]), _LISTED_TARGETS)
        return f"  targets: {shown}" + (f" (+{more})" if more > 0 else "")
    if "issues" in facts:
        return "  issues: " + ", ".join(f"{i['ref']} {i['change']} {i['changed_at'][:10]}" for i in facts["issues"])
    return ""


def _line(reported: ReportedFinding) -> str:
    finding = reported.finding
    line = f"- {one_line(finding.subject_ref)} {one_line(finding.title)}: {finding.reason}"
    if reported.dismissal is not None:
        state = "dismissed" if reported.dismissed else "dismissed earlier, facts changed since"
        by = f" by {one_line(reported.dismissal.dismissed_by)}" if reported.dismissal.dismissed_by else ""
        line += f" [{state}{by}, dismissal #{reported.dismissal.id}]"
    facts = _facts_text(reported)
    return line + ("\n" + facts if facts else "")


def format_report(project_key: str, result: Report, offset: int) -> str:
    """The report as text: the counts, then the findings of the page under one heading per rule."""
    counts = ", ".join(f"{rule} {result.totals.get(rule, 0)}" for rule in result.rules)
    lines = [f"Knowledge health of {project_key}: {counts} (dismissed findings not counted)."]
    if result.truncated:
        lines.append(f"Cut at the report's bound (counts are lower bounds): {', '.join(result.truncated)}.")
    if result.timed_out:
        lines.append(f"Timed out, nothing listed: {', '.join(result.timed_out)}.")
    if not result.items:
        lines.append("No findings on this page." if offset else "No findings.")
        return "\n".join(lines)
    end = offset + len(result.items)
    lines.append(f"Findings {offset + 1}-{end} of {result.total_count}:")
    current = None
    for reported in result.items:
        if reported.finding.rule != current:
            current = reported.finding.rule
            lines.append(f"\n## {current}")
        lines.append(_line(reported))
    if end < result.total_count:
        lines.append(f"\nMore: offset={end}.")
    return "\n".join(lines)


async def knowledge_report(
    session: AsyncSession, user: User, project_key: str, rules: list[str] | None, limit: int, offset: int
) -> str:
    """Run ``specivo_knowledge_report``; see the tool's help."""
    project = await decision_access.project_for_reader(session, user, project_key)
    result = await knowledge_health_report.report(session, user, project, rules=rules, offset=offset, limit=limit)
    details: dict[str, Any] = {"project_key": project.key, "rules": result.rules}
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, REPORT_TOOL, details, project_id=project.id)
    return format_report(project.key, result, offset)


async def dismiss_finding(
    session: AsyncSession, user: User, project_key: str, rule: str, subject_ref: str, reason: str | None
) -> str:
    """Run ``specivo_dismiss_finding``; see the tool's help."""
    project = await decision_access.project_for_reader(session, user, project_key)
    clean = (reason or "").strip() or None
    row, finding = await knowledge_health_report.dismiss(session, user, project, rule, subject_ref, clean)
    details: dict[str, Any] = {"project_key": project.key, "rule": row.rule, "dismissal_id": row.id}
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, DISMISS_TOOL, details, project_id=project.id)
    return (
        f"Dismissed {row.rule} for {finding.subject_ref} (dismissal #{row.id}); it shows again when its facts change."
    )
