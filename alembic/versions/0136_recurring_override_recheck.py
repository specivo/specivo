"""Stored occurrence overrides are checked again: fields that no longer pass are dropped, each change audited.

Create Date: 2026-12-10
Revision ID: 0136
Revises: 0135

An occurrence override (``recurrence_exceptions`` with ``kind = 'override'``)
is checked field by field when it is saved since 0.18.0. Overrides saved
before were not, and the generator only drops fields that fail the override
schema itself. The upgrade checks every stored override payload again and
drops a field that fails:

- the override schema (``OccurrenceOverride`` then): an unknown key, a null, a
  wrong type (an id that is not a JSON integer included), a blank or too
  long subject, a negative or too large estimate;
- ``priority_id``: a priority that does not exist or is not active;
- ``metadata``: each key the override changes over the pattern's template is
  checked against the project's issue metadata schemas for the template
  tracker (project-wide ones included), as an issue update judges the keys it
  changes; a failing key is dropped, the others stay. When the metadata still
  breaks a schema after that (a rule over the whole object, or one tying
  keys together), the metadata field goes as a whole, as a save would refuse
  it. Computed keys are judged like any other (the save strips them first).

The valid fields stay. A payload that is not an object becomes ``{}``. Each
changed row is audited (``recurring_override_cleaned``, no actor, the field
names in ``details.dropped``, never their values). Running it again changes
nothing (the cleaned payloads pass). A row whose check fails (a broken
schema, say) is left as it is and logged, rather than stopping the upgrade.

The downgrade changes nothing: the dropped values are not kept anywhere, so
they cannot be put back.

The checks are frozen here as they stood on 2026-12-10 (the override model
and the metadata schema rules), with no import of application code, so a
later change to the app cannot change what this migration does.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

import jsonschema
import sqlalchemy as sa
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic import ValidationError as PydanticValidationError

from alembic import op

revision = "0136"
down_revision = "0135"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_EVENT = "recurring_override_cleaned"
_REASON = "the stored override no longer passed the override checks"
_BATCH = 500

_OVERRIDES = sa.text(
    """
    SELECT e.id, e.recurring_pattern_id, e.occurrence_at, e.override_payload,
           p.project_id, p.template_tracker_id, p.template_metadata
    FROM recurrence_exceptions e
    JOIN recurring_patterns p ON p.id = e.recurring_pattern_id
    WHERE e.kind = 'override' AND e.override_payload IS NOT NULL AND e.id > :after
    ORDER BY e.id
    LIMIT :batch
    """
)
_UPDATE = sa.text("UPDATE recurrence_exceptions SET override_payload = CAST(:payload AS jsonb) WHERE id = :id")
_AUDIT = sa.text(
    """
    INSERT INTO security_audit_logs (event_type, user_id, resource_type, resource_id, project_id, details)
    VALUES (:event, NULL, 'recurrence_exception', :id, :project_id, CAST(:details AS jsonb))
    """
)


# ---------------------------------------------------------------------------
# Frozen checks (copied 2026-12-10; do not import application code here)
# ---------------------------------------------------------------------------

_MAX_HOURS = Decimal("99999999.99")


class _Override(BaseModel):
    """The occurrence override model as it stood when this migration was written."""

    model_config = ConfigDict(extra="forbid")

    subject: str | None = Field(None, min_length=1, max_length=1024)
    description: str | None = None
    assigned_to_id: int | None = None
    priority_id: int | None = None
    estimated_hours: Decimal | None = Field(None, ge=0, le=_MAX_HOURS)
    metadata: dict[str, Any] | None = None

    @field_validator("subject", "description", "assigned_to_id", "priority_id", "estimated_hours", "metadata")
    @classmethod
    def _not_null(cls, v: Any) -> Any:
        if v is None:
            raise ValueError("must not be null")
        return v

    @field_validator("subject")
    @classmethod
    def _strip_subject(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("subject must not be blank")
        return v


# Alembic loads a migration without registering it in ``sys.modules``, so the
# postponed annotations are resolved against an explicit namespace.
_Override.model_rebuild(_types_namespace={"Any": Any, "Decimal": Decimal})


def _as_json(value: object) -> str:
    """*value* in a form that tells JSON types apart (``True == 1`` in Python, not in JSON)."""
    return json.dumps(value, sort_keys=True, default=str)


def _changed_keys(metadata: dict, previous: dict) -> set[str]:
    """The top-level keys *metadata* sets, changes or removes compared to *previous*."""
    return {
        key
        for key in metadata.keys() | previous.keys()
        if key not in metadata or key not in previous or _as_json(metadata[key]) != _as_json(previous[key])
    }


def _additional_keys(metadata: dict, definition: dict) -> list[str]:
    """Keys of *metadata* that neither ``properties`` nor ``patternProperties`` name."""
    props = definition.get("properties") or {}
    patterns = list((definition.get("patternProperties") or {}).keys())
    return [key for key in metadata if key not in props and not any(re.search(p, key) for p in patterns)]


def _missing_required(error: jsonschema.exceptions.ValidationError, metadata: dict) -> list[str]:
    """Names a root ``required`` error lists that *metadata* does not have."""
    required = error.validator_value if isinstance(error.validator_value, list) else []
    return [str(name) for name in required if name not in metadata]


def _validator(definition: dict) -> jsonschema.protocols.Validator:
    return jsonschema.validators.validator_for(definition, default=Draft202012Validator)(definition)


def _error_counts(
    error: jsonschema.exceptions.ValidationError, metadata: dict, definition: dict, changed: set[str]
) -> bool:
    """Whether *error* counts for an update that changes *changed* (never a create here)."""
    path = list(error.absolute_path)
    if path:
        return str(path[0]) in changed
    if error.validator == "required":
        missing = _missing_required(error, metadata)
        named = next((name for name in missing if error.message.startswith(f"{name!r} ")), None)
        required_key = named if named is not None else (missing[0] if missing else None)
        return required_key is not None and required_key in changed
    if error.validator == "additionalProperties":
        return any(key in changed for key in _additional_keys(metadata, definition))
    return bool(changed)


def _breaks(metadata: dict, definition: dict, changed: set[str]) -> bool:
    """Whether an update that changes *changed* to *metadata* breaks *definition*."""
    return any(
        _error_counts(error, metadata, definition, changed) for error in _validator(definition).iter_errors(metadata)
    )


def _invalid_keys(metadata: dict, definition: dict) -> set[str]:
    """The top-level keys of *metadata* that break *definition* (``""`` for a root error naming no key)."""
    keys: set[str] = set()
    for error in _validator(definition).iter_errors(metadata):
        path = list(error.absolute_path)
        if path:
            keys.add(str(path[0]))
        elif error.validator == "required":
            keys.update(_missing_required(error, metadata))
        elif error.validator == "additionalProperties":
            keys.update(_additional_keys(metadata, definition))
        else:
            keys.add("")
    return keys


def _schemas(conn: sa.Connection) -> dict[int, list[tuple[int | None, str, dict]]]:
    """Each project's issue metadata schemas: (tracker id or None for project-wide, name, definition)."""
    rows = conn.execute(
        sa.text(
            "SELECT project_id, tracker_id, name, schema_definition FROM metadata_schemas"
            " WHERE content_type = 'issue' ORDER BY id"
        )
    )
    by_project: dict[int, list[tuple[int | None, str, dict]]] = defaultdict(list)
    for project_id, tracker_id, name, definition in rows:
        by_project[project_id].append((tracker_id, name, definition))
    return by_project


#: Ids are stored as JSON integers; the generator ignores any other form, so another form is dropped.
_ID_FIELDS = frozenset({"priority_id", "assigned_to_id"})


def _passes_schema(key: str, value: Any) -> bool:
    if key in _ID_FIELDS and type(value) is not int:
        return False
    try:
        _Override.model_validate({key: value})
    except PydanticValidationError:
        return False
    return True


def _clean_metadata(metadata: dict, template: dict, schemas: list[tuple[str, dict]]) -> tuple[dict | None, list[str]]:
    """The keys of *metadata* that pass *schemas* over *template*, and the dropped ones (None: drop it all)."""
    changed = _changed_keys({**template, **metadata}, template)
    bad: set[str] = set()
    for _name, definition in schemas:
        bad |= _invalid_keys({**template, **metadata}, definition) & changed & set(metadata)
    kept = {key: value for key, value in metadata.items() if key not in bad}
    dropped = [f"metadata.{key}" for key in sorted(bad)]
    merged = {**template, **kept}
    still_changed = _changed_keys(merged, template)
    if any(_breaks(merged, definition, still_changed) for _name, definition in schemas):
        return None, dropped
    return kept, dropped


def clean_payload(
    payload: Any, template: dict, schemas: list[tuple[str, dict]], active_priorities: set[int]
) -> tuple[dict, list[str]]:
    """*payload* with the fields that fail the checks dropped, and the names dropped (empty: unchanged)."""
    if not isinstance(payload, dict):
        return {}, ["payload"]
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    for key, value in payload.items():
        if not _passes_schema(key, value):
            dropped.append(key)
            continue
        if key == "priority_id" and value not in active_priorities:
            dropped.append(key)
            continue
        if key == "metadata" and schemas:
            metadata, metadata_dropped = _clean_metadata(value, template, schemas)
            dropped += metadata_dropped
            if metadata is None:
                dropped.append(key)
                continue
            value = metadata
        kept[key] = value
    return kept, dropped


def upgrade() -> None:
    conn = op.get_bind()
    active_priorities = set(conn.execute(sa.text("SELECT id FROM issue_priorities WHERE active")).scalars())
    schemas = _schemas(conn)
    after = 0
    while True:
        rows = conn.execute(_OVERRIDES, {"after": after, "batch": _BATCH}).all()
        if not rows:
            break
        for exc_id, pattern_id, occurrence_at, payload, project_id, tracker_id, template in rows:
            after = exc_id
            applicable = [
                (name, definition)
                for schema_tracker, name, definition in schemas.get(project_id, [])
                if schema_tracker is None or schema_tracker == tracker_id
            ]
            try:
                kept, dropped = clean_payload(payload, template or {}, applicable, active_priorities)
            except Exception:  # noqa: BLE001 - one odd row (a broken schema, say) must not stop the upgrade
                # Left as it is: the generator still drops what fails the override schema when it reads it.
                logger.warning("Migration %s: left recurrence exception %s unchecked", revision, exc_id, exc_info=True)
                continue
            if not dropped:
                continue
            conn.execute(_UPDATE, {"id": exc_id, "payload": json.dumps(kept)})
            details = {
                "pattern_id": pattern_id,
                "occurrence_at": occurrence_at.isoformat(),
                "dropped": dropped,
                "reason": _REASON,
                "migration": revision,
            }
            conn.execute(
                _AUDIT, {"event": _EVENT, "id": exc_id, "project_id": project_id, "details": json.dumps(details)}
            )


def downgrade() -> None:
    # Nothing to undo: the dropped values were not kept (the audit rows name the fields only).
    pass
