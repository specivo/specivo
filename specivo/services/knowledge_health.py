"""Knowledge health: deterministic rules that find stale pages and missing knowledge in a project.

Nothing here calls a model. Each **rule** is one bounded SQL statement over
the project's issues, wiki pages, decisions and links, filtered for the
reader (``knowledge_health_access``), run under a statement timeout
(:data:`STATEMENT_TIMEOUT_MS`) and cut at :data:`MAX_FINDINGS_PER_RULE`.
Findings are computed on every request and never stored; a **dismissal**
(``knowledge_finding_dismissals``) hides a finding until its facts change,
because it keeps the :func:`fingerprint` of the facts it dismissed, or until
newer evidence turns up (:attr:`Finding.evidence_at`).

The built-in rules (``knowledge_health_rules``): ``stale_page``,
``resolved_without_docs``, ``decision_without_issue``, ``orphan_page``,
``broken_link``; and ``action_item_without_issue`` of the meetings
(``knowledge_health_meetings``, subject type ``action_item``). Their parameters are the project settings object
``knowledge_health`` (``specivo.schemas.knowledge_health``).

Adding a rule from another module
---------------------------------
A rule is a :class:`Rule`: a name, the subject types its findings are about,
whether a reader may see it at all (``applies``), the function that runs it
and, optionally, the permission that dismisses it (else the subject type's)::

    from specivo.services import knowledge_health as kh

    async def _my_rule(ctx: kh.RuleContext) -> list[kh.Finding]:
        rows = await ctx.fetch(select(...).where(...).limit(ctx.cap))  # one statement, timed out
        return [kh.Finding(rule="my_rule", subject_type="issue", ...) for row in rows]

    kh.register_rule(kh.Rule("my_rule", ("issue",), _my_rule, applies=lambda access: access.issues))

and the module's dotted name goes into :data:`RULE_MODULES`, which is
imported before the first report. A subject type that is not one of
``issue``, ``wiki_page``, ``decision`` is registered first with
:func:`register_subject_type` (its dismissal column, the permission that
dismisses its findings, how a ref names it and whether a reader may see it);
the column comes with a migration (``specivo.models.knowledge_health``).

A rule honours :attr:`RuleContext.subject_id` (only that subject, for a
dismissal) and :attr:`RuleContext.cap` (its ``LIMIT``), and puts into
``facts`` exactly what the finding depends on: changing a fact brings a
dismissed finding back, and anything else in ``facts`` (a title, an age)
would bring it back for nothing.

Dismissals belong to the project, not to the reader, so what is hashed must
be the same for every reader of the finding. When the evidence a rule shows
is filtered by what the reader may see (the issues that changed after a page
edit, the broken links in comments), the rule hashes only the part every
reader shares (``basis``) and gives the time of the newest evidence the
reader sees as ``evidence_at``: a dismissal then holds until its basis
changes or evidence newer than the dismissal turns up. Hashing the hidden
evidence instead would tell a reader that something hidden changed.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from specivo.core.exceptions import AppError
from specivo.core.statement_timeout import is_statement_timeout
from specivo.models.knowledge_health import RULE_MAX, SUBJECT_COLUMNS
from specivo.schemas.knowledge_health import KnowledgeHealthConfig, typed_link_hints_enabled

if TYPE_CHECKING:
    from sqlalchemy import Row, Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.issue import IssueUpdateHint
    from specivo.services.knowledge_health_access import ReaderAccess
    from specivo.services.permission_service import Permission

logger = logging.getLogger(__name__)

#: The bound on each rule's one statement. A rule that hits it is reported as timed out, not as an error.
STATEMENT_TIMEOUT_MS = 2000
#: The most findings one rule reports; a rule that finds more is listed as truncated.
MAX_FINDINGS_PER_RULE = 500
#: The modules that register rules when imported (see the module docstring).
RULE_MODULES: tuple[str, ...] = (
    "specivo.services.knowledge_health_rules",
    "specivo.services.knowledge_health_meetings",
)


@dataclass(frozen=True, slots=True)
class Finding:
    """What a rule found about one subject: why, and the facts it depends on."""

    rule: str
    subject_type: str
    subject_id: int
    subject_ref: str
    title: str
    reason: str
    facts: dict[str, Any]
    detected_at: datetime
    #: What the fingerprint hashes when ``facts`` depend on the reader: the part every reader shares.
    basis: dict[str, Any] | None = None
    #: The newest evidence the reader sees, when it depends on the reader: newer than a dismissal, it undoes it.
    evidence_at: datetime | None = None
    #: Optional route for subjects whose report ref is not their page URL.
    subject_url: str | None = None
    #: A decision's recorded calendar day should not shift when viewed in another timezone.
    date_is_calendar_day: bool = False


def fingerprint(finding: Finding) -> str:
    """The SHA-256 of the rule, the subject and the facts (or ``basis``): equal while they stay the same."""
    facts = finding.facts if finding.basis is None else finding.basis
    payload = json.dumps(
        {"rule": finding.rule, "subject": [finding.subject_type, finding.subject_id], "facts": facts},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class RuleTimeoutError(Exception):
    """A rule's statement ran past :data:`STATEMENT_TIMEOUT_MS`."""


@dataclass(frozen=True, slots=True)
class RuleContext:
    """What a rule runs with: the reader's access, the project's settings, the clock, its bounds."""

    session: AsyncSession
    access: ReaderAccess
    settings: KnowledgeHealthConfig
    now: datetime
    #: The rule's ``LIMIT``: one more than it may report, so a cut shows.
    cap: int = MAX_FINDINGS_PER_RULE + 1
    #: Only this subject (its type and id), when a dismissal checks one finding.
    subject_type: str | None = None
    subject_id: int | None = None

    @property
    def project(self) -> Project:
        return self.access.project

    def only(self, subject_type: str) -> int | None:
        """The one subject id of *subject_type* to look at, or None for all of them."""
        return self.subject_id if self.subject_type == subject_type else None

    def skips(self, subject_type: str) -> bool:
        """Whether the run is limited to a subject of another type, so a part of the rule has nothing to do."""
        return self.subject_type is not None and self.subject_type != subject_type

    async def fetch(self, stmt: Select[*tuple[Any, ...]]) -> Sequence[Row[Any]]:
        """Run the rule's one statement under the statement timeout; :class:`RuleTimeoutError` when it runs over."""
        savepoint = await self.session.begin_nested()
        try:
            await self.session.execute(text(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}"))
            rows: Sequence[Row[Any]] = (await self.session.execute(stmt)).all()
            return rows
        except DBAPIError as exc:
            if not is_statement_timeout(exc):
                raise
            raise RuleTimeoutError from None
        finally:
            # Rolled back on success too: a released savepoint keeps the SET LOCAL to the end of the transaction.
            if savepoint.is_active:
                await savepoint.rollback()


RuleFunction = Callable[[RuleContext], Awaitable[list[Finding]]]


@dataclass(frozen=True, slots=True)
class Rule:
    """A registered rule; see the module docstring."""

    name: str
    subject_types: tuple[str, ...]
    run: RuleFunction
    #: Whether the reader may see any finding of the rule (its module and read permission).
    applies: Callable[[ReaderAccess], bool]
    #: The permission that dismisses its findings; None takes the subject type's.
    dismiss_permission: Permission | None = None


SubjectFinder = Callable[["AsyncSession", "Project", str], Awaitable[int | None]]
SubjectVisible = Callable[["AsyncSession", "ReaderAccess", int], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class SubjectType:
    """What findings can be about: an issue, a wiki page, a decision (and what other modules add)."""

    name: str
    #: Its column in ``knowledge_finding_dismissals`` (one of ``SUBJECT_COLUMNS``).
    column: str
    #: The permission that dismisses a finding about it, in the subject's project.
    dismiss_permission: Permission
    #: The id of the subject a ref names in a project, or None (not this type, or not there).
    find: SubjectFinder
    #: Whether the reader may see the subject (for removing a dismissal whose finding is gone).
    visible: SubjectVisible
    #: Whether ``acting_principal.require`` checks the person against the subject itself (an issue or a page),
    #: not only against the project.
    item_scoped: bool = True


@dataclass
class _Registry:
    rules: dict[str, Rule] = field(default_factory=dict)
    subject_types: dict[str, SubjectType] = field(default_factory=dict)
    loaded: bool = False


_registry = _Registry()


def register_subject_type(subject_type: SubjectType) -> None:
    """Add a subject type; its column must be a dismissal column. Registering a name twice is an error."""
    if subject_type.column not in SUBJECT_COLUMNS:
        raise ValueError(f"{subject_type.column!r} is not a subject column of knowledge_finding_dismissals")
    if subject_type.name in _registry.subject_types:
        raise ValueError(f"Subject type {subject_type.name!r} is registered already")
    _registry.subject_types[subject_type.name] = subject_type


def register_rule(rule: Rule) -> None:
    """Add a rule at the end of the report; its subject types must be registered. A name twice is an error."""
    unknown = [name for name in rule.subject_types if name not in _registry.subject_types]
    if unknown or not rule.subject_types:
        raise ValueError(f"Rule {rule.name!r} names unknown subject types: {unknown}")
    if rule.name in _registry.rules:
        raise ValueError(f"Rule {rule.name!r} is registered already")
    if not rule.name or len(rule.name) > RULE_MAX:
        raise ValueError(f"Rule name {rule.name!r} must have 1 to {RULE_MAX} characters")
    _registry.rules[rule.name] = rule


def _load() -> None:
    if not _registry.loaded:
        for module in RULE_MODULES:
            importlib.import_module(module)
        _registry.loaded = True  # after the imports: a failed one is tried again next time


def all_rules() -> list[Rule]:
    """Every registered rule, in report order."""
    _load()
    return list(_registry.rules.values())


def subject_type(name: str) -> SubjectType:
    _load()
    return _registry.subject_types[name]


def subject_type_of_column(column: str) -> SubjectType | None:
    """The registered subject type stored in *column*, if any."""
    _load()
    return next((t for t in _registry.subject_types.values() if t.column == column), None)


def find_rule(name: str) -> Rule | None:
    """The rule called *name*, or None when no module registers it (any more)."""
    _load()
    return _registry.rules.get(name)


def get_rule(name: str) -> Rule:
    """The rule called *name*; 422 ``unknown_rule`` listing the rules when there is none."""
    _load()
    found = _registry.rules.get((name or "").strip())
    if found is None:
        raise AppError(
            code="unknown_rule",
            message=f"Unknown rule. Use one of: {', '.join(_registry.rules)}",
            status_code=422,
            field="rule",
        )
    return found


def select_rules(names: Sequence[str] | None) -> list[Rule]:
    """The rules *names* lists (all of them when it is empty), in report order; 422 for an unknown one."""
    if not names:
        return all_rules()
    wanted = {get_rule(name).name for name in names}
    return [rule for rule in all_rules() if rule.name in wanted]


def settings_of(project: Project) -> KnowledgeHealthConfig:
    """The project's rule parameters, defaults filled in."""
    return KnowledgeHealthConfig.from_project_settings(project.settings)


async def run_rule(rule: Rule, ctx: RuleContext) -> list[Finding] | None:
    """The findings of *rule*, best first; None when its statement timed out."""
    if not rule.applies(ctx.access):
        return []
    try:
        return await rule.run(ctx)
    except RuleTimeoutError:
        logger.info("Knowledge health rule %s timed out in project %s", rule.name, ctx.project.id)
        return None


async def docs_link_hint(
    session: AsyncSession, issue: Issue, reader: User, *, status_before: int
) -> IssueUpdateHint | None:
    """Offer the docs hint only when an update first moves a visible issue into a finished category."""
    from specivo.core.i18n import gettext as _
    from specivo.core.utils import utcnow
    from specivo.models.lookups import IssueStatus
    from specivo.models.project import Project
    from specivo.schemas.issue import IssueUpdateHint
    from specivo.services.entity_link_types import ISSUE
    from specivo.services.knowledge_health_access import reader_access
    from specivo.services.knowledge_health_report import subject_finding
    from specivo.services.knowledge_health_rules import FINISHED, RESOLVED_WITHOUT_DOCS

    if issue.status_id == status_before:
        return None
    status = await session.get(IssueStatus, issue.status_id)
    before = await session.get(IssueStatus, status_before)
    if status is None or status.category not in FINISHED or (before is not None and before.category in FINISHED):
        return None
    project = await session.get(Project, issue.project_id)
    if project is None or not typed_link_hints_enabled(project.settings):
        return None
    access = await reader_access(session, reader, project)
    if not access.wiki:  # no wiki to link from: a hint could neither be acted on nor stay quiet about the module
        return None
    ctx = RuleContext(session, access, settings_of(project), utcnow(), subject_type=ISSUE, subject_id=issue.id)
    reported = await subject_finding(ctx, RESOLVED_WITHOUT_DOCS)
    if reported is None or reported.dismissed:
        return None
    return IssueUpdateHint(code="no_docs_link", message=_("No wiki page documents this issue."))
