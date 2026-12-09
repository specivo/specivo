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

The downgrade adds the value back (at the end of the list, leaving later
changes alone) for the projects this upgrade changed, read from those audit
rows, and audits each restore in turn (the audit log is append-only: the
upgrade's rows stay). Audit rows already pruned by retention leave their
project as it is.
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
               'reason', CAST(:reason AS text), 'migration', CAST(:migration AS text), 'step', 'upgrade'
           )
    FROM changed
    """
)

_RESTORE = sa.text(
    """
    WITH changed AS (
        UPDATE projects AS p
        SET settings = jsonb_set(
            p.settings,
            '{graph_people_edges}',
            coalesce(p.settings -> 'graph_people_edges', CAST('[]' AS jsonb)) || jsonb_build_array(CAST(:value AS text))
        )
        FROM (
            SELECT DISTINCT project_id FROM security_audit_logs
            WHERE event_type = :event AND details ->> 'migration' = :migration AND details ->> 'step' = 'upgrade'
        ) AS a
        WHERE a.project_id = p.id
          AND NOT coalesce(p.settings -> 'graph_people_edges', CAST('[]' AS jsonb))
              @> jsonb_build_array(CAST(:value AS text))
        RETURNING p.id, p.key, p.settings -> 'graph_people_edges' AS after
    )
    INSERT INTO security_audit_logs (event_type, user_id, resource_type, resource_id, project_id, details)
    SELECT :event, NULL, 'project', id, id,
           jsonb_build_object(
               'project_key', key, 'old', after - CAST(:value AS text), 'new', after,
               'reason', 'downgrade below 0134', 'migration', CAST(:migration AS text), 'step', 'downgrade'
           )
    FROM changed
    """
)


def upgrade() -> None:
    op.get_bind().execute(_UPGRADE, _PARAMS)


def downgrade() -> None:
    op.get_bind().execute(_RESTORE, {"event": _PARAMS["event"], "migration": revision, "value": _PARAMS["value"]})
