"""The requested values of a workflow write and their effect on field rules."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.issue import Issue
from specivo.schemas.issue import ISSUE_DATE_FIELDS, ISSUE_ESTIMATE_FIELDS

# Fields an update can clear by sending null; the others ignore a null.
_CLEARABLE_FIELDS = frozenset({"fixed_version_id", "sprint_id", *ISSUE_ESTIMATE_FIELDS, *ISSUE_DATE_FIELDS})

#: What a write does to an issue, for the field rules: ``edit`` judges the change of an existing issue
#: (an update, a move), ``create`` the first values of a new one, ``template`` only the status a recurring
#: pattern's issues are created in (their values are known per occurrence).
WriteKind = Literal["edit", "create", "template"]


@dataclass(frozen=True, slots=True)
class WorkflowWrite:
    """One write of an issue, as the workflow judges it.

    *issue* is the issue as it stands; for a new issue, a transient stand-in
    with no field set, in the tracker's default status or the requested
    starting status (:meth:`WorkflowService.creation`). *data* is what the write requests: an
    ``IssueUpdate`` (see :func:`_requested_value`) or a mapping of field to
    the value the write stores (a move's cleared fields, a new issue's values).
    *target_status_id* is the status the issue ends up in.
    """

    issue: Issue
    data: Any
    target_status_id: int
    kind: WriteKind = "edit"
    checks_starting_status: bool = False

    @property
    def changes_status(self) -> bool:
        return self.target_status_id != self.issue.status_id

    @property
    def target_tracker_id(self) -> int:
        _requested, tracker_id = _requested_value(self.data, "tracker_id")
        return int(tracker_id) if tracker_id is not None else self.issue.tracker_id

    @property
    def changes_tracker(self) -> bool:
        return self.target_tracker_id != self.issue.tracker_id

    @property
    def requires_transition(self) -> bool:
        return self.changes_status

    @property
    def retains_status_on_tracker_change(self) -> bool:
        return self.changes_tracker and not self.requires_transition

    @property
    def requires_status_check(self) -> bool:
        return self.requires_transition or self.changes_tracker or self.checks_starting_status


def _requested_value(update_data: Any, field_name: str) -> tuple[bool, Any]:
    """Return whether *update_data* sets *field_name*, and the value it would store.

    A mapping sets exactly its keys. An ``IssueUpdate`` follows
    ``IssueService.update_with_journal``: ``fixed_version_id``,
    ``sprint_id``, the estimates and the dates count as set when present in
    ``model_fields_set`` (null clears them); ``parent_id`` 0 means no parent; any other null means
    "leave unchanged".
    """
    if isinstance(update_data, Mapping):
        return field_name in update_data, update_data.get(field_name)
    value = getattr(update_data, field_name, None)
    if field_name in _CLEARABLE_FIELDS:
        return field_name in getattr(update_data, "model_fields_set", set()), value
    if field_name == "parent_id" and value == 0:
        return True, None
    return value is not None, value


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


@dataclass(frozen=True, slots=True)
class _FieldChange:
    """What a write does to one rule-governed field."""

    requested: bool
    new: Any
    current: Any
    #: The issue enters the rule's status with this write (a status change, a new issue).
    entering: bool

    @property
    def after(self) -> Any:
        return self.new if self.requested else self.current


def _edit_breaks_required(change: _FieldChange) -> bool:
    """Entering the status needs a value afterwards; staying in it refuses only clearing one."""
    if change.entering:
        return _is_empty(change.after)
    return change.requested and _is_empty(change.new) and not _is_empty(change.current)


#: Whether a write of kind ``WriteKind`` breaks a rule, by (kind, rule). A pair not listed never refuses:
#: a read-only rule protects a value an issue already has, so it binds a new issue's later edits, not its
#: first values; a recurring template is judged by its status only.
_RULE_BROKEN: dict[tuple[WriteKind, str], Callable[[_FieldChange], bool]] = {
    ("edit", "required"): _edit_breaks_required,
    ("edit", "readonly"): lambda change: change.requested and change.new != change.current,
    ("create", "required"): lambda change: _is_empty(change.after),
}


def _rule_error(rule: str, field_name: str) -> AppError:
    if rule == "required":
        return AppError(
            code="workflow_field_required",
            message=_("Field '{field}' is required for this status").format(field=field_name),
            status_code=422,
            field=field_name,
        )
    return AppError(
        code="workflow_field_readonly",
        message=_("Field '{field}' is read-only for this status").format(field=field_name),
        status_code=422,
        field=field_name,
    )


def _field_change(write: WorkflowWrite, field_name: str) -> _FieldChange:
    requested, new_val = _requested_value(write.data, field_name)
    current_val = getattr(write.issue, field_name, None)
    if field_name == "estimated_hours":
        # Zero estimated hours reads as none, stored or sent.
        new_val, current_val = new_val or None, current_val or None
    entering = write.changes_status or write.changes_tracker or write.kind != "edit"
    return _FieldChange(requested=requested, new=new_val, current=current_val, entering=entering)


def check_field_changes(write: WorkflowWrite, rules: Iterable[tuple[str, str]]) -> None:
    for field_name, rule in sorted(rules):
        broken = _RULE_BROKEN.get((write.kind, rule))
        if broken is not None and broken(_field_change(write, field_name)):
            raise _rule_error(rule, field_name)
