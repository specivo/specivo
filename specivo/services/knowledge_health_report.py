"""The knowledge health report of a project for one reader, and dismissing its findings.

:func:`report` runs the chosen rules (every one by default) for the reader,
matches their findings with the project's dismissals and returns one page of
them with the counts per rule. A finding is **dismissed** while a dismissal of
its rule and subject holds the same fingerprint and no evidence the reader
sees is newer than the dismissal (``Finding.evidence_at``); once its facts
change it is shown again (the dismissal stays, marked not ``current``, until
someone dismisses it again or removes it).
``include_dismissed`` lists the dismissed ones too. Rows and counts hold only
what the reader may see (``knowledge_health_access``).

:func:`dismiss` stores (or renews) the dismissal of one current finding:

1. the rule exists, else 422 ``unknown_rule``;
2. the finding exists and the actor may see it, else 404 ``not_found``: a
   subject that does not exist, one the actor may not see and one without a
   finding all answer the same;
3. the actor holds the rule's dismiss permission in the project
   (``edit_issues`` for an issue, ``manage_wiki`` for a page,
   ``manage_decisions`` for a decision), else 403; an agent acting for a
   person also passes ``acting_principal.require``.

Two dismissals of the same finding at once store one row (an upsert on the
unique index of the subject column and the rule).

:func:`remove_dismissal` deletes one by id: 404 unless it belongs to the
project and the actor may see its subject, then 403 without the permission
that dismisses it (the subject type's, when the rule is no longer registered).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.knowledge_health import SUBJECT_COLUMNS, KnowledgeFindingDismissal
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.knowledge_health import (
    MAX_FINDINGS_PER_RULE,
    Finding,
    Rule,
    RuleContext,
    find_rule,
    fingerprint,
    get_rule,
    run_rule,
    select_rules,
    settings_of,
    subject_type,
    subject_type_of_column,
)
from specivo.services.knowledge_health_access import ReaderAccess, reader_access
from specivo.services.permission_service import Permission, check_module_permission

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project

SubjectKey = tuple[str, str, int]


@dataclass(frozen=True, slots=True)
class Dismissal:
    """A stored dismissal as the report shows it."""

    id: int
    dismissed_by: str | None
    created_at: datetime
    reason: str | None
    fingerprint: str


@dataclass(frozen=True, slots=True)
class ReportedFinding:
    """A finding with its fingerprint and the dismissal of its rule and subject, if any."""

    finding: Finding
    fingerprint: str
    dismissal: Dismissal | None

    @property
    def dismissed(self) -> bool:
        """Whether the dismissal still holds: the same facts, and no evidence newer than the dismissal."""
        if self.dismissal is None or self.dismissal.fingerprint != self.fingerprint:
            return False
        evidence_at = self.finding.evidence_at
        return evidence_at is None or evidence_at <= self.dismissal.created_at


@dataclass
class Report:
    """One page of findings and the counts per rule."""

    rules: list[str]
    items: list[ReportedFinding]
    total_count: int
    totals: dict[str, int] = field(default_factory=dict)
    dismissed: dict[str, int] = field(default_factory=dict)
    truncated: list[str] = field(default_factory=list)
    timed_out: list[str] = field(default_factory=list)


def _key(finding: Finding) -> SubjectKey:
    return (finding.rule, finding.subject_type, finding.subject_id)


async def _dismissals(session: AsyncSession, project: Project, rules: Sequence[str]) -> dict[SubjectKey, Dismissal]:
    """The project's dismissals of *rules*, by rule and subject."""
    rows = await session.execute(
        select(KnowledgeFindingDismissal, User.login)
        .outerjoin(User, User.id == KnowledgeFindingDismissal.dismissed_by_id)
        .where(KnowledgeFindingDismissal.project_id == project.id, KnowledgeFindingDismissal.rule.in_(list(rules)))
    )
    out: dict[SubjectKey, Dismissal] = {}
    for row, login in rows:
        column, subject_id = _subject_of(row)
        kind = subject_type_of_column(column)
        if kind is None:
            continue
        out[(row.rule, kind.name, subject_id)] = Dismissal(row.id, login, row.created_at, row.reason, row.fingerprint)
    return out


def _subject_of(row: KnowledgeFindingDismissal) -> tuple[str, int]:
    """The subject column a dismissal sets, and its value."""
    for column in SUBJECT_COLUMNS:
        value = getattr(row, column)
        if value is not None:
            return column, int(value)
    raise ValueError(f"Dismissal {row.id} has no subject")  # the check constraint rules this out


async def report(
    session: AsyncSession,
    reader: User,
    project: Project,
    *,
    rules: Sequence[str] | None = None,
    offset: int = 0,
    limit: int = 25,
    include_dismissed: bool = False,
    now: datetime | None = None,
) -> Report:
    """The page ``offset``/``limit`` of the findings of *rules* in *project* that *reader* may see."""
    chosen = select_rules(rules)
    access = await reader_access(session, reader, project)
    ctx = RuleContext(session, access, settings_of(project), now or utcnow())
    dismissals = await _dismissals(session, project, [rule.name for rule in chosen])
    out = Report(rules=[rule.name for rule in chosen], items=[], total_count=0)
    listed: list[ReportedFinding] = []
    for rule in chosen:
        reported = await _reported(rule, ctx, dismissals, out)
        listed.extend(r for r in reported if include_dismissed or not r.dismissed)
    out.total_count = len(listed)
    out.items = listed[offset : offset + limit]
    return out


async def _reported(
    rule: Rule, ctx: RuleContext, dismissals: dict[SubjectKey, Dismissal], out: Report
) -> list[ReportedFinding]:
    """The findings of *rule* with their fingerprints and dismissals; its counts and bounds go into *out*."""
    found = await run_rule(rule, ctx)
    if found is None:
        out.timed_out.append(rule.name)
        found = []
    if len(found) > MAX_FINDINGS_PER_RULE:
        out.truncated.append(rule.name)
        found = found[:MAX_FINDINGS_PER_RULE]
    reported = [ReportedFinding(f, fingerprint(f), dismissals.get(_key(f))) for f in found]
    out.dismissed[rule.name] = sum(1 for r in reported if r.dismissed)
    out.totals[rule.name] = len(reported) - out.dismissed[rule.name]
    return reported


async def subject_finding(ctx: RuleContext, rule_name: str) -> ReportedFinding | None:
    """The rule's finding for one already resolved subject, with its matching dismissal."""
    if ctx.subject_type is None or ctx.subject_id is None:
        raise ValueError("A subject is required")
    found = await run_rule(get_rule(rule_name), ctx)
    if not found:
        return None
    finding = found[0]
    kind = subject_type(ctx.subject_type)
    row = await ctx.session.scalar(
        select(KnowledgeFindingDismissal).where(
            KnowledgeFindingDismissal.project_id == ctx.project.id,
            KnowledgeFindingDismissal.rule == rule_name,
            getattr(KnowledgeFindingDismissal, kind.column) == ctx.subject_id,
        )
    )
    dismissal = None if row is None else Dismissal(row.id, None, row.created_at, row.reason, row.fingerprint)
    return ReportedFinding(finding, fingerprint(finding), dismissal)


# -- dismissing -------------------------------------------------------------------------------


async def _current_finding(
    session: AsyncSession, access: ReaderAccess, project: Project, rule: Rule, subject_ref: str, now: datetime
) -> Finding:
    """The finding of *rule* about the subject *subject_ref* names, as the actor sees it; else the one 404."""
    for name in rule.subject_types:
        kind = subject_type(name)
        subject_id = await kind.find(session, project, subject_ref)
        if subject_id is None:
            continue
        ctx = RuleContext(session, access, settings_of(project), now, subject_type=name, subject_id=subject_id)
        found = await run_rule(rule, ctx)
        if found:
            return found[0]
    raise NotFoundError(_("No such finding"))


async def _require_dismiss(
    session: AsyncSession, actor: User, project: Project, rule: Rule | None, kind: str, subject_id: int
) -> None:
    """403 unless *actor* may dismiss *rule*'s findings about a *kind*; then the "on behalf of" guard."""
    subject = subject_type(kind)
    permission: Permission = (rule.dismiss_permission if rule else None) or subject.dismiss_permission
    if not await check_module_permission(session, actor, project.id, permission):
        raise PermissionDeniedError(_("You do not have permission to dismiss this finding"))
    items = [(kind, subject_id)] if subject.item_scoped else []
    await acting_principal.require(session, actor, permission, project.id, items)


async def dismiss(
    session: AsyncSession,
    actor: User,
    project: Project,
    rule_name: str,
    subject_ref: str,
    reason: str | None = None,
    *,
    now: datetime | None = None,
) -> tuple[KnowledgeFindingDismissal, Finding]:
    """Dismiss the current finding of *rule_name* about *subject_ref* (see the module docstring); flushes."""
    rule = get_rule(rule_name)
    access = await reader_access(session, actor, project)
    if not rule.applies(access):
        raise NotFoundError(_("No such finding"))
    at = now or utcnow()
    finding = await _current_finding(session, access, project, rule, subject_ref, at)
    await _require_dismiss(session, actor, project, rule, finding.subject_type, finding.subject_id)
    column = subject_type(finding.subject_type).column
    values = {
        "project_id": project.id,
        "rule": rule.name,
        column: finding.subject_id,
        "fingerprint": fingerprint(finding),
        "dismissed_by_id": actor.id,
        "reason": reason,
        "created_at": at,  # the clock the findings' evidence_at is compared with
    }
    upsert = insert(KnowledgeFindingDismissal).values(**values)
    stmt = upsert.on_conflict_do_update(
        index_elements=[column, "rule"],
        index_where=text(f"{column} IS NOT NULL"),
        set_={
            "project_id": upsert.excluded.project_id,
            "fingerprint": upsert.excluded.fingerprint,
            "dismissed_by_id": upsert.excluded.dismissed_by_id,
            "reason": upsert.excluded.reason,
            "created_at": upsert.excluded.created_at,
        },
    ).returning(KnowledgeFindingDismissal.id)
    dismissal_id = await session.scalar(stmt)
    row = await session.get(KnowledgeFindingDismissal, dismissal_id, populate_existing=True)
    if row is None:  # the upsert returned the row's id in this transaction
        raise NotFoundError(_("No such finding"))
    return row, finding


async def remove_dismissal(session: AsyncSession, actor: User, project: Project, dismissal_id: int) -> None:
    """Delete dismissal *dismissal_id* of *project* (see the module docstring); flushes."""
    row = await session.get(KnowledgeFindingDismissal, dismissal_id)
    if row is None or row.project_id != project.id:
        raise NotFoundError(_("Dismissal not found"))
    column, subject_id = _subject_of(row)
    kind = subject_type_of_column(column)
    access = await reader_access(session, actor, project)
    if kind is None or not await kind.visible(session, access, subject_id):
        raise NotFoundError(_("Dismissal not found"))
    await _require_dismiss(session, actor, project, find_rule(row.rule), kind.name, subject_id)
    await session.delete(row)
    await session.flush()
