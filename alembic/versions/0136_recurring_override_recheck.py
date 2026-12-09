"""Stored occurrence overrides are checked again: fields that no longer pass are dropped, each change audited.

Create Date: 2026-12-10
Revision ID: 0136
Revises: 0135

An occurrence override (``recurrence_exceptions`` with ``kind = 'override'``)
is checked field by field when it is saved since 0.18.0. Overrides saved
before were not, and the generator only drops fields that fail the override
schema itself. The upgrade checks every stored override payload again and
drops a field that fails:

- the override schema (``OccurrenceOverride``): an unknown key, a null, a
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
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from typing import Any

import sqlalchemy as sa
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
    from specivo.schemas.recurring_pattern import OccurrenceOverride

    if key in _ID_FIELDS and type(value) is not int:
        return False
    try:
        OccurrenceOverride.model_validate({key: value})
    except PydanticValidationError:
        return False
    return True


def _clean_metadata(metadata: dict, template: dict, schemas: list[tuple[str, dict]]) -> tuple[dict | None, list[str]]:
    """The keys of *metadata* that pass *schemas* over *template*, and the dropped ones (None: drop it all)."""
    from specivo.services.metadata_schema_service import changed_metadata_keys, invalid_keys, schema_error

    changed = changed_metadata_keys({**template, **metadata}, template)
    bad: set[str] = set()
    for _name, definition in schemas:
        bad |= invalid_keys({**template, **metadata}, definition) & changed & set(metadata)
    kept = {key: value for key, value in metadata.items() if key not in bad}
    dropped = [f"metadata.{key}" for key in sorted(bad)]
    merged = {**template, **kept}
    still_changed = changed_metadata_keys(merged, template)
    for name, definition in schemas:
        if schema_error(merged, definition, name, still_changed, is_create=False) is not None:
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
