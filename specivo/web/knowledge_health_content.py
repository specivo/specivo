"""Labels, links and local dates for the knowledge health page and banner."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from specivo.core.i18n import gettext as _
from specivo.services.entity_link_types import (
    DECISION,
    ISSUE,
    WIKI_PAGE,
    decision_url,
    issue_url,
    wiki_url,
)
from specivo.services.knowledge_health_rules import STALE_PAGE, day, stale_reason
from specivo.web.deps import _localdt

if TYPE_CHECKING:
    from specivo.services.knowledge_health import Finding


def labels() -> dict[str, str]:
    return {
        STALE_PAGE: _("Stale wiki pages"),
        "resolved_without_docs": _("Resolved issues without documentation"),
        "decision_without_issue": _("Decisions without an issue"),
        "orphan_page": _("Orphan wiki pages"),
        "broken_link": _("Broken links"),
        "action_item_without_issue": _("Meeting action items without an issue"),
    }


def finding_url(project_key: str, finding: Finding) -> str:
    subject = finding.subject_ref
    value = subject.rsplit("/", 1)[-1]
    if finding.subject_type == ISSUE:
        return issue_url(subject)
    if finding.subject_type == WIKI_PAGE:
        return wiki_url(project_key, value)
    if finding.subject_type == DECISION:
        return decision_url(project_key, int(value))
    return finding.subject_url or ""


def reason(finding: Finding, zone: str) -> str:
    """Format the dates of the finding the reader already sees in their timezone."""
    if finding.rule == STALE_PAGE:
        facts = finding.facts
        return stale_reason(
            facts["issues"], facts["edited_at"], lambda value: _localdt(datetime.fromisoformat(value), zone, "yMMMd")
        )
    if finding.date_is_calendar_day:
        zone = "UTC"
    return finding.reason.replace(day(finding.detected_at), _localdt(finding.detected_at, zone, "yMMMd"))
