"""Which issues an audit row names: ``security_audit_logs.issue_ids``, written when the row is.

The agent session pages hide the steps that name an issue the reader cannot
see, show an issue's Agents tab only the steps on it, and attribute each step
to the issues it names. Audit details name issues in many shapes: a key under
``issue_ref``, ``issue``, ``issue_to_key``, ``target_ref`` (``issue:ACME-12``)
or in a list of keys; an id under ``issue_id``, ``issue``, ``issue_ids`` or
``issues``; or the row's own ``resource_type = 'issue'`` and ``resource_id``.

**The rule.** ``issue_ids`` holds, sorted and without repeats:

- every issue that a string anywhere in the details shaped like an issue key
  (``^(ISSUE:)?KEY-N$``, upper-cased) names, directly (the issue's current key)
  or through an old key (``issue_ref_aliases``); a key that names no issue
  adds nothing;
- every whole number in the id range under the issue id keys
  (``issue``, ``issue_id``, ``issue_ids``, ``issues``, at any depth below them);
- the row's ``resource_id`` when its ``resource_type`` is ``issue``.

It is computed by the SQL function ``security_audit_issue_ids(details,
resource_type, resource_id)``, which a ``BEFORE INSERT`` trigger runs for every
row (migration 0155): every write path (the request's audit batch, the MCP held
queue, ``log_event``, the throttle's flushes, raw SQL) gets the column without
knowing about it, and whatever a writer puts there is replaced. Ids stay in the
column when their issue is deleted later; the reads below join ``issues``, so
a deleted issue is named by no row, as before.

These are the shapes the reads matched with ``jsonb_path_query`` and a regular
expression on every read, and they resolve to the same issues, with one
deliberate difference: a key is resolved when the row is written. A row
written while ``ACME-150`` did not exist yet (an agent asking for an issue
that is not there) does not name the ``ACME-150`` created later; read with the
regular expression, it did.

**Rows written before the column.** A maintenance job fills them
(``specivo.services.audit_issue_ids_backfill``), newest partition first. Until
it has finished, :func:`issue_ids_derived` is False and the reads use the
column where it is filled and the regular expression where it is not (per row,
``CASE WHEN issue_ids IS NULL``); once it has finished, the statements read
the column alone.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Integer,
    Numeric,
    Text,
    and_,
    any_,
    case,
    cast,
    exists,
    false,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    true,
    union,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH, array
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.maintenance_job import JOB_DONE, MaintenanceJob
from specivo.models.security_audit import SecurityAuditLog

#: The maintenance job that fills ``issue_ids`` of the rows written before the column (scope ``instance``).
JOB_AUDIT_ISSUE_IDS = "audit_issue_ids"
JOB_SCOPE = "instance"

#: Every string anywhere in an audit row's details: the ones shaped like an issue key are checked.
DETAIL_STRINGS = '$.** ? (@.type() == "string")'
#: The numbers under the detail keys that hold issue ids (``issue_id``, ``issue``, ``issue_ids``, ``issues``).
DETAIL_ISSUE_IDS = '$.keyvalue() ? (@.key like_regex "^issue(_id|_ids|s)?$").value.** ? (@.type() == "number")'
#: An issue key (``ACME-12``, also ``issue:ACME-12``), upper-cased: the project key and the number.
ISSUE_KEY_RE = "^(?:ISSUE:)?([A-Z][A-Z0-9_]*)-([0-9]{1,9})$"

# Set once the backfill has finished: it never goes back (a new row always gets the column).
_derived = False


async def issue_ids_derived(session: AsyncSession) -> bool:
    """Whether every audit row has ``issue_ids`` (the backfill finished); remembered once True."""
    global _derived
    if not _derived:
        state = await session.scalar(
            select(MaintenanceJob.state).where(
                MaintenanceJob.job == JOB_AUDIT_ISSUE_IDS, MaintenanceJob.scope == JOB_SCOPE
            )
        )
        _derived = state == JOB_DONE
    return _derived


def forget_derived() -> None:
    """Ask the database again on the next read (tests, and a backfill started over)."""
    global _derived
    _derived = False


# ---------------------------------------------------------------------------
# Predicates and columns on security_audit_logs
# ---------------------------------------------------------------------------


def names_issue_clause(issue_matches: ColumnElement[bool], *, derived: bool) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names an existing issue for which *issue_matches* holds.

    *issue_matches* is a predicate on ``issues``. *derived*: every row has
    ``issue_ids`` (:func:`issue_ids_derived`); otherwise a row without it is
    read with the regular expression.
    """
    by_column = exists().where(Issue.id == any_(SecurityAuditLog.issue_ids), issue_matches)
    if derived:
        return by_column
    return case((SecurityAuditLog.issue_ids.is_(None), _regex_names_issue(issue_matches)), else_=by_column)


def on_issues_clause(issue_ids: Sequence[int], *, derived: bool) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names one of *issue_ids*, or names no existing issue.

    The steps an issue's Agents tab shows of a session's connections. Combine
    it with the hidden-steps rule: a row naming this issue and a hidden one is
    still left out. *issue_ids* are existing issues, so overlapping the column
    is naming one of them.
    """
    wanted = sorted({int(i) for i in issue_ids})
    names_none = not_(names_issue_clause(true(), derived=derived))
    if derived:
        overlap = SecurityAuditLog.issue_ids.overlap(array(wanted, type_=Integer))
        return or_(overlap, names_none) if wanted else names_none
    return or_(names_issue_clause(Issue.id.in_(wanted), derived=False), names_none)


def named_issues_column(*, derived: bool) -> Any:
    """A column of ``security_audit_logs``: the existing issues the row names, as ``[[id, project_id], ...]``.

    ``NULL`` when it names none. *derived* as for :func:`names_issue_clause`.
    """
    by_column = _named_by(Issue.id == any_(SecurityAuditLog.issue_ids))
    if derived:
        return by_column
    return case((SecurityAuditLog.issue_ids.is_(None), _named_by(Issue.id.in_(_regex_issue_ids()))), else_=by_column)


def _named_by(condition: ColumnElement[bool]) -> Any:
    return (
        select(func.jsonb_agg(func.jsonb_build_array(Issue.id, Issue.project_id)))
        .where(condition)
        .correlate(SecurityAuditLog)
        .scalar_subquery()
    )


# ---------------------------------------------------------------------------
# The regular expression: rows written before the column, until the backfill has filled them
# ---------------------------------------------------------------------------


def _detail_keys(name: str) -> Any:
    """``(project_key, number)`` of every string in the details shaped like an issue key."""
    strings = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(DETAIL_STRINGS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias(f"{name}_strings")
    )
    parts = func.regexp_match(
        func.upper(strings.c.value.op("#>>")(literal_column("'{}'::text[]"))), ISSUE_KEY_RE, type_=ARRAY(Text)
    )
    return (
        select(parts[1].label("project_key"), cast(parts[2], Integer).label("number"))
        .select_from(strings)
        .subquery(f"{name}_keys")
    )


def _detail_numbers(name: str) -> Any:
    """The numbers under the issue id keys of the details, as ``numeric``."""
    numbers = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(DETAIL_ISSUE_IDS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias(f"{name}_numbers")
    )
    return numbers, cast(numbers.c.value.op("#>>")(literal_column("'{}'::text[]")), Numeric)


def _regex_names_issue(issue_matches: ColumnElement[bool]) -> ColumnElement[bool]:
    """The row names an existing issue matching *issue_matches*, read from the details (the old rule)."""
    keys = _detail_keys("detail")
    by_key = exists().where(
        Issue.project_key == keys.c.project_key, Issue.sequence_number == keys.c.number, issue_matches
    )
    by_alias = exists().where(
        IssueRefAlias.old_project_key == keys.c.project_key,
        IssueRefAlias.old_sequence_number == keys.c.number,
        Issue.id == IssueRefAlias.issue_id,
        issue_matches,
    )
    named_by_key = exists(select(literal(1)).select_from(keys).where(or_(by_key, by_alias)))
    numbers, number = _detail_numbers("detail")
    ids = select(number.label("id")).select_from(numbers).subquery("detail_issue_ids")
    named_by_id = exists(select(literal(1)).select_from(ids).where(exists().where(Issue.id == ids.c.id, issue_matches)))
    matching_ids = select(Issue.id).where(issue_matches)
    named_as_resource = and_(SecurityAuditLog.resource_type == "issue", SecurityAuditLog.resource_id.in_(matching_ids))
    return or_(named_by_key, named_by_id, func.coalesce(named_as_resource, false()))


def _regex_issue_ids() -> Any:
    """The ids the row's details name by key, alias, id key or resource (the old rule), not checked to exist."""
    keys = _detail_keys("named")
    by_key = select(Issue.id).join(
        keys, and_(Issue.project_key == keys.c.project_key, Issue.sequence_number == keys.c.number)
    )
    by_alias = select(IssueRefAlias.issue_id).join(
        keys,
        and_(IssueRefAlias.old_project_key == keys.c.project_key, IssueRefAlias.old_sequence_number == keys.c.number),
    )
    numbers, number = _detail_numbers("named")
    # Only whole numbers in the id range name an issue (a cast of anything else would fail the query).
    by_id = (
        select(cast(number, Integer))
        .select_from(numbers)
        .where(number == func.trunc(number), number >= 1, number <= 2147483647)
    )
    by_resource = (
        select(SecurityAuditLog.resource_id)
        .where(SecurityAuditLog.resource_type == "issue", SecurityAuditLog.resource_id.is_not(None))
        .correlate(SecurityAuditLog)
    )
    return union(by_key, by_alias, by_id, by_resource)


__all__ = [
    "DETAIL_ISSUE_IDS",
    "DETAIL_STRINGS",
    "ISSUE_KEY_RE",
    "JOB_AUDIT_ISSUE_IDS",
    "JOB_SCOPE",
    "forget_derived",
    "issue_ids_derived",
    "named_issues_column",
    "names_issue_clause",
    "on_issues_clause",
]
