"""The built-in knowledge health rules, and their registration in report order.

``stale_page``
    A page that ``documents`` or ``implements`` an issue (a typed link either
    way round) whose issue, after the page's latest version plus the grace
    period, was finished (a done or closed status), reopened, or had its
    subject or description changed. "Last edited" is the newest content
    version, never ``wiki_pages.updated_at``, which also moves for a rename or
    the protected flag. One finding per page, naming every visible issue that
    changed; the newest change first.
``resolved_without_docs``
    An issue of one of the configured trackers in a done or closed status,
    finished within the window, with no typed link to or from a readable wiki page
    and no readable page whose text mentions it. It was finished at its newest status
    change into done or closed, else at ``closed_on`` (imports), else when it
    was created.
``decision_without_issue``
    An accepted decision that still needs implementation, taken (or recorded,
    without a day) more than the configured days ago, with no
    ``implemented_by`` link.
``orphan_page``, ``broken_link``
    In ``knowledge_health_link_rules``.

Every rule is one statement through :meth:`RuleContext.fetch`. For decisions
and orphan pages, an implementing issue or incoming link the reader may not
see still counts and makes the finding go away. A change
recorded in a private journal (an import can put attribute changes on a
private note) counts for nobody, so it shows no reader a hidden change.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, Integer, and_, case, cast, exists, func, literal, or_, select, true, union
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import aliased

from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.core.sql_ids import id_in
from specivo.models.decision import LINK_IMPLEMENTED_BY, STATUS_ACCEPTED, Decision, DecisionLink
from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services import knowledge_health_subjects as subjects
from specivo.services.entity_link_types import DECISION, ISSUE, WIKI_PAGE, decision_ref, wiki_ref
from specivo.services.knowledge_health import Finding, Rule, RuleContext, register_rule
from specivo.services.knowledge_health_link_rules import broken_link, orphan_page

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.sql.selectable import LateralFromClause

STALE_PAGE = "stale_page"
RESOLVED_WITHOUT_DOCS = "resolved_without_docs"
DECISION_WITHOUT_ISSUE = "decision_without_issue"

#: Status categories of a finished issue.
FINISHED = ("done", "closed")
#: Typed link types that make a page describe an issue (``stale_page``).
DESCRIBING_LINKS = ("documents", "implements")


def iso(value: datetime | None) -> str | None:
    """A timestamp as facts and reasons hold it: ISO 8601 in UTC, to the second."""
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="seconds")


def day(value: datetime) -> str:
    """The UTC day of a timestamp, as reasons name it."""
    return value.astimezone(UTC).date().isoformat()


# -- status changes ---------------------------------------------------------------------------


def _status_of(value: Any) -> ColumnElement[Any]:
    """The status id a journal detail value holds, or NULL when it is not a number."""
    return case((value.regexp_match("^[0-9]{1,9}$"), cast(value, Integer)), else_=None)


def _status_change(issue_id: Any, after: Any, *, finishing_only: bool) -> LateralFromClause:
    """The newest journal change of *issue_id* (after *after*) that finished it, reopened it or rewrote it.

    Columns ``changed_at`` and ``change`` (``closed``, ``resolved``,
    ``reopened``, ``subject``, ``description``). With *finishing_only*, only
    the changes into a done or closed status count.
    """
    old = aliased(IssueStatus)
    new = aliased(IssueStatus)
    was_finished = func.coalesce(old.category.in_(FINISHED), False)
    is_finished = func.coalesce(new.category.in_(FINISHED), False)
    status_change = and_(JournalDetail.prop_key == "status_id", is_finished != was_finished)
    if finishing_only:
        wanted = and_(status_change, is_finished)
    else:
        wanted = or_(JournalDetail.prop_key.in_(("subject", "description")), status_change)
    change = case(
        (JournalDetail.prop_key != "status_id", JournalDetail.prop_key),
        (new.category == "closed", "closed"),
        (is_finished, "resolved"),
        else_="reopened",
    )
    stmt = (
        select(Journal.created_at.label("changed_at"), change.label("change"))
        .join(JournalDetail, JournalDetail.journal_id == Journal.id)
        .outerjoin(old, old.id == _status_of(JournalDetail.old_value))
        .outerjoin(new, new.id == _status_of(JournalDetail.new_value))
        .where(
            Journal.issue_id == issue_id,
            Journal.is_private.is_(False),
            JournalDetail.property == "attr",
            wanted,
        )
        .order_by(Journal.created_at.desc(), JournalDetail.id.desc())
        .limit(1)
    )
    if after is not None:
        stmt = stmt.where(Journal.created_at > after)
    return stmt.lateral("status_change")


# -- stale_page -------------------------------------------------------------------------------


def _described_issues(ctx: RuleContext) -> Any:
    """``(page_id, issue_id)`` of the project's pages and the issues they document or implement, either way round."""
    in_project = subjects.page_in(ctx.project.id)
    only = ctx.only(WIKI_PAGE)
    typed = and_(EntityLink.kind == KIND_TYPED_LINK, EntityLink.link_type.in_(DESCRIBING_LINKS))
    from_page = (
        select(WikiPage.id.label("page_id"), EntityLink.target_issue_id.label("issue_id"))
        .join(EntityLink, EntityLink.source_wiki_page_id == WikiPage.id)
        .where(in_project, typed, EntityLink.target_issue_id.is_not(None))
    )
    to_page = (
        select(WikiPage.id.label("page_id"), EntityLink.source_issue_id.label("issue_id"))
        .join(EntityLink, EntityLink.target_wiki_page_id == WikiPage.id)
        .where(in_project, typed, EntityLink.source_issue_id.is_not(None))
    )
    if only is not None:
        from_page = from_page.where(WikiPage.id == only)
        to_page = to_page.where(WikiPage.id == only)
    return union(from_page, to_page).subquery("described")


async def stale_page(ctx: RuleContext) -> list[Finding]:
    """See the module docstring."""
    described = _described_issues(ctx)
    page = aliased(WikiPage)
    latest = (
        select(WikiContent.id, WikiContent.created_at)
        .where(WikiContent.page_id == described.c.page_id)
        .order_by(WikiContent.version.desc())
        .limit(1)
        .lateral("latest")
    )
    grace = timedelta(days=ctx.settings.stale_page.grace_days)
    change = _status_change(Issue.id, latest.c.created_at + grace, finishing_only=False)
    pairs = (
        select(
            described.c.page_id,
            latest.c.id.label("version_id"),
            latest.c.created_at.label("edited_at"),
            Issue.id.label("issue_id"),
            func.concat(Issue.project_key, "-", Issue.sequence_number).label("issue_ref"),
            change.c.changed_at,
            change.c.change,
        )
        .select_from(described)
        .join(latest, true())
        .join(Issue, Issue.id == described.c.issue_id)
        .join(change, true())
        .where(ctx.access.visible_issue())
        .subquery("pairs")
    )
    issue = func.jsonb_build_object(
        "issue_id",
        pairs.c.issue_id,
        "ref",
        pairs.c.issue_ref,
        "change",
        pairs.c.change,
        "changed_at",
        pairs.c.changed_at,
    )
    stmt = (
        select(
            pairs.c.page_id,
            page.slug,
            page.title,
            pairs.c.version_id,
            pairs.c.edited_at,
            func.max(pairs.c.changed_at).label("last_change"),
            func.jsonb_agg(aggregate_order_by(issue, pairs.c.changed_at.desc(), pairs.c.issue_id)).label("issues"),
        )
        .join(page, page.id == pairs.c.page_id)
        .group_by(pairs.c.page_id, page.slug, page.title, pairs.c.version_id, pairs.c.edited_at)
        .order_by(func.max(pairs.c.changed_at).desc(), pairs.c.page_id)
        .limit(ctx.cap)
    )
    return [_stale_finding(ctx, row) for row in await ctx.fetch(stmt)]


_CHANGE_WORDS = {
    "closed": "%(ref)s was closed on %(changed)s, after the page was last edited on %(edited)s",
    "resolved": "%(ref)s was resolved on %(changed)s, after the page was last edited on %(edited)s",
    "reopened": "%(ref)s was reopened on %(changed)s, after the page was last edited on %(edited)s",
    "subject": "The subject of %(ref)s changed on %(changed)s, after the page was last edited on %(edited)s",
    "description": "The description of %(ref)s changed on %(changed)s, after the page was last edited on %(edited)s",
}


def stale_reason(
    issues: list[dict[str, Any]], edited_at: str, format_day: Callable[[str], str] = lambda value: value[:10]
) -> str:
    """Summarize the newest visible issue change, with dates formatted for the caller."""
    first = issues[0]
    reason = _(_CHANGE_WORDS[first["change"]]) % {
        "ref": first["ref"],
        "changed": format_day(first["changed_at"]),
        "edited": format_day(edited_at),
    }
    if len(issues) > 1:
        more = len(issues) - 1
        reason += " " + ngettext("(%(count)d more issue changed)", "(%(count)d more issues changed)", more) % {
            "count": more
        }
    return reason


def _stale_finding(ctx: RuleContext, row: Any) -> Finding:
    issues = [
        {"issue_id": i["issue_id"], "ref": i["ref"], "change": i["change"], "changed_at": _from_json(i["changed_at"])}
        for i in row.issues
    ]
    return Finding(
        rule=STALE_PAGE,
        subject_type=WIKI_PAGE,
        subject_id=row.page_id,
        subject_ref=wiki_ref(ctx.project.key, row.slug),
        title=row.title,
        reason=stale_reason(issues, row.edited_at.astimezone(UTC).isoformat()),
        facts={"page_version_id": row.version_id, "edited_at": iso(row.edited_at), "issues": issues},
        detected_at=row.last_change,
        # The issues are the ones the reader sees: a dismissal holds for the page version until a newer change.
        basis={"page_version_id": row.version_id},
        evidence_at=row.last_change,
    )


def _from_json(value: str) -> str:
    """A timestamp out of ``jsonb_build_object`` (``2026-11-20T09:00:00.123+00:00``), as :func:`iso` writes it."""
    return iso(datetime.fromisoformat(value)) or value


# -- resolved_without_docs --------------------------------------------------------------------


def _undocumented(issue_id: Any, wiki_projects: frozenset[int]) -> ColumnElement[bool]:
    """No page (out of the trash) links or mentions the issue, and the issue has no typed link to a page.

    Two ``NOT EXISTS`` rather than ``NOT (EXISTS OR EXISTS)``, which PostgreSQL cannot plan as anti-joins.
    """
    readable_page = and_(WikiPage.deleted_at.is_(None), id_in(Wiki.project_id, sorted(wiki_projects)))
    from_page = (
        select(literal(1))
        .select_from(EntityLink)
        .join(WikiPage, WikiPage.id == EntityLink.source_wiki_page_id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(EntityLink.target_issue_id == issue_id, readable_page)
    )
    to_page = (
        select(literal(1))
        .select_from(EntityLink)
        .join(WikiPage, WikiPage.id == EntityLink.target_wiki_page_id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(
            EntityLink.source_issue_id == issue_id,
            EntityLink.kind == KIND_TYPED_LINK,
            readable_page,
        )
    )
    return and_(~exists(from_page), ~exists(to_page))


async def resolved_without_docs(ctx: RuleContext) -> list[Finding]:
    """See the module docstring."""
    config = ctx.settings.resolved_without_docs
    trackers = [name.lower() for name in config.trackers]
    if not trackers:
        return []
    finished = _status_change(Issue.id, None, finishing_only=True)
    finished_at = func.coalesce(finished.c.changed_at, Issue.closed_on, Issue.created_at)
    cutoff = ctx.now - timedelta(days=config.closed_within_days)
    stmt = (
        select(
            Issue.id,
            func.concat(Issue.project_key, "-", Issue.sequence_number).label("ref"),
            Issue.subject,
            Tracker.name.label("tracker"),
            finished_at.label("finished_at"),
        )
        .join(IssueStatus, IssueStatus.id == Issue.status_id)
        .join(Tracker, Tracker.id == Issue.tracker_id)
        .outerjoin(finished, true())
        .where(
            Issue.project_id == ctx.project.id,
            IssueStatus.category.in_(FINISHED),
            func.lower(Tracker.name).in_(trackers),
            # Narrows the issues before the journal lateral runs: each of finished_at's sources is at or
            # before updated_at (a journal moves it in the same transaction; imports backdate it to the
            # source's last update), and closed_on is there for an import that left updated_at older.
            or_(Issue.updated_at >= cutoff, Issue.closed_on >= cutoff),
            finished_at >= cutoff,
            _undocumented(Issue.id, ctx.access.wiki_projects),
            ctx.access.visible_issue(),
        )
        .order_by(finished_at.desc(), Issue.id)
        .limit(ctx.cap)
    )
    only = ctx.only(ISSUE)
    if only is not None:
        stmt = stmt.where(Issue.id == only)
    return [
        Finding(
            rule=RESOLVED_WITHOUT_DOCS,
            subject_type=ISSUE,
            subject_id=row.id,
            subject_ref=row.ref,
            title=row.subject,
            reason=_("%(ref)s was finished on %(day)s and no wiki page documents or mentions it")
            % {"ref": row.ref, "day": day(row.finished_at)},
            facts={"finished_at": iso(row.finished_at)},
            detected_at=row.finished_at,
        )
        for row in await ctx.fetch(stmt)
    ]


# -- decision_without_issue -------------------------------------------------------------------


async def decision_without_issue(ctx: RuleContext) -> list[Finding]:
    """See the module docstring."""
    days = ctx.settings.decision_without_issue.older_than_days
    taken_at = func.coalesce(func.timezone("UTC", cast(Decision.decided_on, DateTime())), Decision.created_at)
    implemented = exists(
        select(literal(1)).where(DecisionLink.decision_id == Decision.id, DecisionLink.link_type == LINK_IMPLEMENTED_BY)
    )
    stmt = (
        select(Decision.id, Decision.number, Decision.title, Decision.decided_on, taken_at.label("taken_at"))
        .where(
            Decision.project_id == ctx.project.id,
            Decision.status == STATUS_ACCEPTED,
            Decision.needs_implementation.is_(True),
            taken_at <= ctx.now - timedelta(days=days),
            ~implemented,
        )
        .order_by(taken_at, Decision.number)
        .limit(ctx.cap)
    )
    only = ctx.only(DECISION)
    if only is not None:
        stmt = stmt.where(Decision.id == only)
    return [
        Finding(
            rule=DECISION_WITHOUT_ISSUE,
            subject_type=DECISION,
            subject_id=row.id,
            subject_ref=decision_ref(ctx.project.key, row.number),
            title=row.title,
            reason=_("Accepted on %(day)s and still needs implementation, but no issue implements it")
            % {"day": day(row.taken_at)},
            facts={"taken_at": iso(row.taken_at)},
            date_is_calendar_day=row.decided_on is not None,
            detected_at=row.taken_at,
        )
        for row in await ctx.fetch(stmt)
    ]


register_rule(Rule(STALE_PAGE, (WIKI_PAGE,), stale_page, applies=lambda access: access.wiki))
register_rule(Rule(RESOLVED_WITHOUT_DOCS, (ISSUE,), resolved_without_docs, applies=lambda access: access.issues))
register_rule(
    Rule(DECISION_WITHOUT_ISSUE, (DECISION,), decision_without_issue, applies=lambda access: access.decisions)
)
register_rule(Rule("orphan_page", (WIKI_PAGE,), orphan_page, applies=lambda access: access.wiki))
register_rule(Rule("broken_link", (ISSUE, WIKI_PAGE), broken_link, applies=lambda access: access.issues or access.wiki))
