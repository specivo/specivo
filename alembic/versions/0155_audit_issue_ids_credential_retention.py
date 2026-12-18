"""The issues an audit row names, as a column; the credential audit trail indexed by time for its retention.

Create Date: 2026-12-18
Revision ID: 0155
Revises: 0154

**security_audit_logs.issue_ids.** The agent session pages (steps, timeline,
an issue's Agents tab) decide which audit rows name which issues. They used to
find issue keys and ids in every row's ``details`` with ``jsonb_path_query``
and a regular expression on every read. The rows now carry the answer:

- ``issue_ids integer[]``, nullable (adding it rewrites nothing);
- ``security_audit_issue_ids(details, resource_type, resource_id)``, the
  rule (``specivo.services.audit_issue_refs``): the issues that issue-key
  strings anywhere in the details name, directly or through an old key
  (``issue_ref_aliases``); the whole numbers under the ``issue``,
  ``issue_id``, ``issue_ids`` and ``issues`` keys; and the row's issue
  resource. Sorted, without repeats, ``{}`` when none;
- the ``trg_security_audit_issue_ids`` trigger (``BEFORE INSERT``, on the
  partitioned table, so every partition and every month attached later has
  it), which sets the column on every insert whatever the writer gave;
- ``ix_security_audit_issue_ids_missing``, a partial index of the rows
  still without the column (``(id) WHERE issue_ids IS NULL``), built like
  0148: on the parent alone (``ON ONLY``, invalid until complete), ``CREATE
  INDEX CONCURRENTLY`` on each partition, attached. A month created later
  gets it from the parent when it is attached. The backfill finds its rows
  through it, and this migration checks through it whether any row is left;
  once every row is filled it is empty. No GIN index on the column: every
  read narrows by agent session or project first and tests the column per
  row, which a GIN index cannot serve, while every audit insert would pay
  for one.

The column, the functions and the trigger are added in one short
transaction, so no row is written without the column in between; it waits
at most ``lock_timeout`` (10 s) for the table's lock, and fails with a clear
message instead of queueing every audit write behind it. Rows
written before it are filled by the ``audit_issue_ids`` maintenance job, which
the workers start by themselves (newest month first, resumable; done only
after a whole walk finds no row left). Whatever the job's state, the reads
use the regular expression for any row whose column is NULL, so no answer
changes while it runs or if a row is ever written without the trigger. An
instance with no audit rows yet gets the job marked done here.

**credential_audit_logs.** ``ix_credential_audit_logs_created_at``, built
``CONCURRENTLY``: the new daily purge past ``CREDENTIAL_AUDIT_RETENTION_MONTHS``
(default 24) reads the oldest rows through it, batch after batch. The first
purge after the upgrade deletes every row older than the retention (in
batches, in the background).

An upgrade interrupted half-way can be run again: an invalid index a
cancelled build left is dropped and built again, an index built but not
attached is attached, partitions already covered are skipped, and the
column, functions and trigger are replaced.

Downgrade drops the trigger, the functions, the partial index (with its
partitions' indexes), the column, the job's row and the credential index.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0155"
down_revision = "0154"
branch_labels = None
depends_on = None

_PARENT = "security_audit_logs"
_MISSING = "ix_security_audit_issue_ids_missing"
_MISSING_SUFFIX = "issue_ids_missing_idx"
_MISSING_BODY = "(id) WHERE issue_ids IS NULL"
#: How long the column's DDL waits for the audit table's lock before it gives up.
_LOCK_TIMEOUT = "10s"
_TRIGGER = "trg_security_audit_issue_ids"
_JOB = "audit_issue_ids"
_CREDENTIAL_INDEX = "ix_credential_audit_logs_created_at"

# The rule of ``specivo.services.audit_issue_refs``. Never fails on a row's content: keys are at most
# nine digits, numbers outside the id range or not whole are
# skipped, and details that are not an object name nothing by the id keys. A string longer than 160
# characters (a project key is at most 128, the number nine digits) is not matched against the pattern.
_DERIVE_FUNCTION = r"""
    CREATE OR REPLACE FUNCTION security_audit_issue_ids(details jsonb, resource_type text, resource_id integer)
    RETURNS integer[] AS $$
        WITH keys AS (
            SELECT m[1] AS project_key, CAST(m[2] AS integer) AS number
            FROM jsonb_path_query(details, '$.** ? (@.type() == "string")') AS s(value)
            CROSS JOIN LATERAL regexp_match(
                upper(CASE WHEN length(s.value #>> '{}') <= 160 THEN s.value #>> '{}' END),
                '^(?:ISSUE:)?([A-Z][A-Z0-9_]*)-([0-9]{1,9})$'
            ) AS m
            WHERE m IS NOT NULL
        ),
        numbers AS (
            SELECT CAST(v.value #>> '{}' AS numeric) AS n
            FROM jsonb_path_query(
                CASE WHEN jsonb_typeof(details) = 'object' THEN details ELSE '{}'::jsonb END,
                '$.keyvalue() ? (@.key like_regex "^issue(_id|_ids|s)?$").value.** ? (@.type() == "number")'
            ) AS v(value)
        )
        SELECT COALESCE(array_agg(DISTINCT ids.id ORDER BY ids.id), '{}')
        FROM (
            SELECT i.id FROM keys JOIN public.issues i ON i.project_key = keys.project_key
                AND i.sequence_number = keys.number
            UNION ALL
            SELECT a.issue_id FROM keys JOIN public.issue_ref_aliases a ON a.old_project_key = keys.project_key
                AND a.old_sequence_number = keys.number
            UNION ALL
            SELECT CAST(n AS integer) FROM numbers WHERE n = trunc(n) AND n BETWEEN 1 AND 2147483647
            UNION ALL
            SELECT resource_id WHERE resource_type = 'issue' AND resource_id IS NOT NULL
        ) AS ids(id)
    $$ LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp
"""

_FILL_FUNCTION = """
    CREATE OR REPLACE FUNCTION security_audit_issue_ids_fill() RETURNS trigger AS $$
    BEGIN
        NEW.issue_ids := public.security_audit_issue_ids(NEW.details, NEW.resource_type, NEW.resource_id);
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp
"""


def _ident(name: str) -> str:
    """*name* as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def _index_valid(name: str) -> bool | None:
    """True or False (a cancelled concurrent build), ``None`` when there is no such index."""
    valid = op.get_bind().scalar(
        text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(quote_ident(:name))"), {"name": name}
    )
    return None if valid is None else bool(valid)


def _partitions() -> list[str]:
    """The partitions of the audit table, the default one included, those pending detach left out."""
    rows = op.get_bind().execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = to_regclass(:parent) AND NOT i.inhdetachpending ORDER BY c.relname"
        ),
        {"parent": _PARENT},
    )
    return [str(name) for (name,) in rows]


def _covered(parent_index: str) -> set[str]:
    """The partitions with an index attached to *parent_index*, whatever its name."""
    rows = op.get_bind().execute(
        text(
            "SELECT t.relname FROM pg_inherits i JOIN pg_index x ON x.indexrelid = i.inhrelid"
            " JOIN pg_class t ON t.oid = x.indrelid WHERE i.inhparent = to_regclass(quote_ident(:name))"
        ),
        {"name": parent_index},
    )
    return {str(name) for (name,) in rows}


def _add_issue_ids() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    try:
        op.execute(f"ALTER TABLE {_PARENT} ADD COLUMN IF NOT EXISTS issue_ids integer[]")
    except Exception as exc:
        if "lock timeout" not in str(exc):
            raise
        raise RuntimeError(
            f"{_PARENT} stayed locked for {_LOCK_TIMEOUT} (a long transaction or a running audit export holds it). "
            "Stop the api and worker containers, or wait for it to end, then run the migration again."
        ) from exc
    op.execute(_DERIVE_FUNCTION)
    op.execute(_FILL_FUNCTION)
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON {_PARENT}")
    op.execute(
        f"CREATE TRIGGER {_TRIGGER} BEFORE INSERT ON {_PARENT}"
        " FOR EACH ROW EXECUTE FUNCTION security_audit_issue_ids_fill()"
    )


def _build_missing_index() -> None:
    op.execute(f"CREATE INDEX IF NOT EXISTS {_MISSING} ON ONLY {_PARENT} {_MISSING_BODY}")
    covered = _covered(_MISSING)
    for partition in [p for p in _partitions() if p not in covered]:
        child = f"{partition}_{_MISSING_SUFFIX}"[:63]
        if _index_valid(child) is False:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_ident(child)}")
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_ident(child)} ON {_ident(partition)} {_MISSING_BODY}")
        op.execute(f"ALTER INDEX {_MISSING} ATTACH PARTITION {_ident(child)}")


def _create_credential_index() -> None:
    if _index_valid(_CREDENTIAL_INDEX) is False:
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_CREDENTIAL_INDEX}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_CREDENTIAL_INDEX} ON credential_audit_logs (created_at)")


def _mark_backfill() -> None:
    """Mark the backfill done when no row lacks the column (a new instance); otherwise leave it to the workers.

    The check reads the partial index of the rows without the column, so it costs nothing on a large table.
    """
    bind = op.get_bind()
    missing = bind.scalar(text(f"SELECT EXISTS (SELECT 1 FROM {_PARENT} WHERE issue_ids IS NULL)"))  # noqa: S608
    if missing:
        bind.execute(text("DELETE FROM maintenance_jobs WHERE job = :job AND state = 'done'"), {"job": _JOB})
        return
    bind.execute(
        text(
            "INSERT INTO maintenance_jobs (job, scope, state, params, cursor, stats, processed, total,"
            " total_is_estimate, attempts, started_at, finished_at)"
            " VALUES (:job, 'instance', 'done', '{}', '{}', '{}', 0, 0, false, 1, now(), now())"
            " ON CONFLICT (job, scope) DO UPDATE SET state = 'done', finished_at = now()"
        ),
        {"job": _JOB},
    )


def upgrade() -> None:
    _add_issue_ids()
    with op.get_context().autocommit_block():
        _build_missing_index()
        _create_credential_index()
    _mark_backfill()


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON {_PARENT}")
    op.execute("DROP FUNCTION IF EXISTS security_audit_issue_ids_fill()")
    op.execute("DROP FUNCTION IF EXISTS security_audit_issue_ids(jsonb, text, integer)")
    op.execute(f"DROP INDEX IF EXISTS {_MISSING}")
    op.execute(f"ALTER TABLE {_PARENT} DROP COLUMN IF EXISTS issue_ids")
    op.execute(text("DELETE FROM maintenance_jobs WHERE job = :job").bindparams(job=_JOB))
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_CREDENTIAL_INDEX}")
