"""Meeting speakers in the link graph start switched off: a project turns them on again by its own decision.

Create Date: 2026-12-09
Revision ID: 0134
Revises: 0133

Until now the ``meeting_speaker`` value of a project's
``settings.graph_people_edges`` switched nothing on: meetings were not in the
link graph. From this release it names the people who spoke in a meeting
(``spoke_in`` edges, who-knows evidence). A project that ticked the box
earlier never decided that, so the upgrade takes the value out of every
project's list and audits each change as the settings form would
(``project_people_edges_changed``, no actor, ``reason`` and ``migration`` in
the details). The other values stay as they are.

The downgrade puts the value back for the projects this upgrade changed (read
from those audit rows) and deletes the rows.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0134"
down_revision = "0133"
branch_labels = None
depends_on = None

_PARAMS = {
    "value": "meeting_speaker",
    "event": "project_people_edges_changed",
    "reason": "meeting speakers now appear in the link graph; switch them on again to show them",
    "migration": revision,
}

_UPGRADE = sa.text(
    """
    WITH old AS (
        SELECT id, key, settings -> 'graph_people_edges' AS edges
        FROM projects
        WHERE jsonb_typeof(settings -> 'graph_people_edges') = 'array'
          AND settings -> 'graph_people_edges' @> jsonb_build_array(CAST(:value AS text))
        FOR UPDATE
    ),
    changed AS (
        UPDATE projects AS p
        SET settings = jsonb_set(
            p.settings,
            '{graph_people_edges}',
            (
                SELECT coalesce(jsonb_agg(e.v ORDER BY e.n), CAST('[]' AS jsonb))
                FROM jsonb_array_elements(old.edges) WITH ORDINALITY AS e(v, n)
                WHERE e.v <> to_jsonb(CAST(:value AS text))
            )
        )
        FROM old
        WHERE p.id = old.id
        RETURNING p.id, old.key, old.edges AS before, p.settings -> 'graph_people_edges' AS after
    )
    INSERT INTO security_audit_logs (event_type, user_id, resource_type, resource_id, project_id, details)
    SELECT :event, NULL, 'project', id, id,
           jsonb_build_object(
               'project_key', key, 'old', before, 'new', after,
               'reason', CAST(:reason AS text), 'migration', CAST(:migration AS text)
           )
    FROM changed
    """
)

_RESTORE = sa.text(
    """
    UPDATE projects AS p
    SET settings = jsonb_set(p.settings, '{graph_people_edges}', a.details -> 'old')
    FROM security_audit_logs AS a
    WHERE a.event_type = :event
      AND a.details ->> 'migration' = :migration
      AND a.project_id = p.id
    """
)

_FORGET = sa.text("DELETE FROM security_audit_logs WHERE event_type = :event AND details ->> 'migration' = :migration")


def upgrade() -> None:
    op.get_bind().execute(_UPGRADE, _PARAMS)


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(_RESTORE, {"event": _PARAMS["event"], "migration": revision})
    bind.execute(_FORGET, {"event": _PARAMS["event"], "migration": revision})
