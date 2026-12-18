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

**Rows without the column.** Rows written before it are filled by a
maintenance job (``specivo.services.audit_issue_ids_backfill``). Whatever the
job's state, every read guards a row whose ``issue_ids`` is NULL with the
regular expression (``CASE WHEN issue_ids IS NULL``): a row the job has not
reached, or one written with the trigger disabled (a data-only restore), is
read as before instead of dropping out of the answer. PostgreSQL evaluates
only the branch a row takes, so a filled row never runs the regular
expression.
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

from specivo.models.issue import Issue, IssueRefAlias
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
#: Longer strings are not matched against it (a project key is at most 128 characters, the number nine digits).
KEY_MAX_LENGTH = 160

# ---------------------------------------------------------------------------
# Predicates and columns on security_audit_logs
# ---------------------------------------------------------------------------


def names_issue_clause(issue_matches: ColumnElement[bool]) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names an existing issue for which *issue_matches* holds.

    *issue_matches* is a predicate on ``issues``. A row without ``issue_ids``
    is read with the regular expression.
    """
    by_column = exists().where(Issue.id == any_(SecurityAuditLog.issue_ids), issue_matches)
    return case((SecurityAuditLog.issue_ids.is_(None), _regex_names_issue(issue_matches)), else_=by_column)


def on_issues_clause(issue_ids: Sequence[int]) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names one of *issue_ids*, or names no existing issue.

    The steps an issue's Agents tab shows of a session's connections. Combine
    it with the hidden-steps rule: a row naming this issue and a hidden one is
    still left out. *issue_ids* are existing issues, so overlapping the column
    is naming one of them.
    """
    wanted = sorted({int(i) for i in issue_ids})
    names_none = not_(names_issue_clause(true()))
    if not wanted:
        return names_none
    overlap = case(
        (SecurityAuditLog.issue_ids.is_(None), _regex_names_issue(Issue.id.in_(wanted))),
        else_=SecurityAuditLog.issue_ids.overlap(array(wanted, type_=Integer)),
    )
    return or_(overlap, names_none)


def named_issues_column() -> Any:
    """A column of ``security_audit_logs``: the existing issues the row names, as ``[[id, project_id], ...]``.

    ``NULL`` when it names none. A row without ``issue_ids`` is read with the regular expression.
    """
    by_column = _named_by(Issue.id == any_(SecurityAuditLog.issue_ids))
    regex = _named_by(Issue.id.in_(_regex_issue_ids()))
    return case((SecurityAuditLog.issue_ids.is_(None), regex), else_=by_column)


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
    value = strings.c.value.op("#>>")(literal_column("'{}'::text[]"))
    parts = func.regexp_match(func.upper(value), ISSUE_KEY_RE, type_=ARRAY(Text))
    return (
        select(parts[1].label("project_key"), cast(parts[2], Integer).label("number"))
        .select_from(strings)
        .where(func.length(value) <= KEY_MAX_LENGTH)
        .subquery(f"{name}_keys")
    )


def _detail_numbers(name: str) -> Any:
    """The numbers under the issue id keys of the details, as ``numeric``."""
    # ``keyvalue()`` needs an object: details of any other shape name no id (as in the SQL function).
    details = case(
        (func.jsonb_typeof(SecurityAuditLog.details) == "object", SecurityAuditLog.details),
        else_=literal_column("'{}'::jsonb"),
    )
    numbers = (
        func.jsonb_path_query(details, cast(literal(DETAIL_ISSUE_IDS), JSONPATH))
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
    "named_issues_column",
    "names_issue_clause",
    "on_issues_clause",
]
