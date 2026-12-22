"""AI usage per day: a rollup the budget check and the spend reports read, fed by triggers through a delta log.

Create Date: 2026-12-17
Revision ID: 0149
Revises: 0148

``ai_usage_daily`` holds the counted (not excluded) ``ai_usage_entries``
summed per UTC day and per the columns the budget check and the AI spend
reports group and filter by: user, project, tool, provider, model, cost type,
subscription, payer, billing account, billing method, route, the unattended
flag, profile and the two amount currencies. Its sums are the entries, the
unpriced entries, the requests, each token class over both buckets and the
marginal and API-equivalent amounts.

Three statement-level ``AFTER`` triggers on ``ai_usage_entries`` (insert,
update, delete; transition tables) append each statement's signed delta per
key to ``ai_usage_daily_delta`` in the writing transaction. That table has no
index and no unique key, so a writer never waits for or locks a row another
writer touched: two transactions writing the same day and model cannot
deadlock or queue on the rollup. Triggers rather than service code because
they see every write: ORM writes, bulk ``UPDATE`` statements (cost
recomputation, billing re-resolution) and the foreign keys' ``ON DELETE
CASCADE`` (a deleted project) and ``SET NULL`` (a deleted subscription or
billing account), which no service call runs. An update that changes no key
or sum (a reporter resending the same totals, a comment) appends nothing.

A compactor (Celery beat, about every minute; ``specivo.services.
ai_usage_rollup.compact_rollup``) moves the deltas into ``ai_usage_daily``
with one ``DELETE ... RETURNING`` folded per key, and drops keys that reach
zero entries. Readers sum the rollup and the pending deltas together, so a
report is exact the moment a write commits; the compactor only keeps the
delta log short. A fourth trigger empties both tables on ``TRUNCATE``.

The trigger functions run with ``search_path = pg_catalog, public`` and name
their tables with the schema, like the other trigger functions (0141, 0142,
0147).

``ck_ai_usage_entries_long_context_counts`` keeps ``long_context`` an object
of whole, non-negative numbers (or nulls), what ingest writes: the triggers
and the readers cast each value to ``bigint``, and a stray ``1.5`` or ``"7"``
would otherwise fail every later write of that row.

The upgrade takes ``ACCESS EXCLUSIVE`` on ``ai_usage_entries`` first (the
check needs it; asking for it up front rather than after a weaker lock avoids
a lock upgrade), so reads and writes of the AI usage entries wait until the
whole upgrade commits; taking the lock also waits for open transactions that
use the entries. It then lists the rows the check would refuse and stops with
their ids and a repair hint if there are any, adds the check, and fills the
rollup from the existing entries in one grouped pass. Nothing can write an
entry between the fill and the triggers. On a test instance with 3 million
entries the backfill took about 11 seconds and the whole migration about 20;
budget about a minute per 10 million entries.

No index on ``usage_date`` alone is added for the reads that stay on the
entries (agent time, issue and branch groupings): on PostgreSQL 18 and later
the planner skip-scans ``ix_ai_usage_entries_project_date`` for a date range
over every project, and measured faster with it than with a new index.

Downgrade drops the triggers, their functions, the check and both tables.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0149"
down_revision = "0148"
branch_labels = None
depends_on = None

_TABLE = "public.ai_usage_daily"
_DELTA = "public.ai_usage_daily_delta"
_ENTRIES = "public.ai_usage_entries"

#: Key columns, as on ``ai_usage_entries``, with their types (``ROLLUP_KEYS`` of the model, same order).
_KEYS: tuple[tuple[str, str, bool], ...] = (
    ("usage_date", "date", False),
    ("user_id", "integer", False),
    ("project_id", "integer", True),
    ("tool_slug", "varchar(50)", False),
    ("provider", "varchar(50)", True),
    ("model", "varchar(200)", False),
    ("cost_type", "varchar(12)", False),
    ("subscription_id", "integer", True),
    ("payer", "varchar(8)", False),
    ("billing_account_id", "integer", True),
    ("billing_method", "varchar(16)", False),
    ("route", "varchar(100)", True),
    ("unattended", "boolean", False),
    ("profile", "varchar(100)", True),
    ("marginal_currency", "char(3)", True),
    ("api_equivalent_currency", "char(3)", True),
)
_TOKEN_CLASSES = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read", "reasoning")

#: Sum columns: (name, type, nullable, the expression of one entry row ``e``).
_SUMS: tuple[tuple[str, str, bool, str], ...] = (
    ("entries", "bigint", False, "1"),
    ("unpriced_entries", "bigint", False, "(e.cost_basis = 'unpriced')::int"),
    ("request_count", "bigint", False, "e.request_count"),
    *((c, "bigint", False, f"e.{c} + coalesce((e.long_context ->> '{c}')::bigint, 0)") for c in _TOKEN_CLASSES),
    ("marginal_amount", "numeric(28, 8)", True, "e.marginal_amount"),
    ("api_equivalent_amount", "numeric(28, 8)", True, "e.api_equivalent_amount"),
)

# Every name built into the SQL below is one of these constants, never a value.
_KEY_LIST = ", ".join(k for k, _t, _n in _KEYS)
_SUM_LIST = ", ".join(s for s, _t, _n, _e in _SUMS)

#: ``long_context`` values the casts above accept: SQL or JSON null, or an object of whole numbers (up to 13
#: digits) and nulls. The ORM stores ``None`` as JSON ``null``.
# Match the JSON representation of the immediate values, so decimals and
# numeric strings stay invalid without the PostgreSQL 17 jsonpath string() method.
_LONG_CONTEXT_CHECK = (
    "long_context IS NULL OR jsonb_typeof(long_context) = 'null' OR (jsonb_typeof(long_context) = 'object' "
    "AND jsonb_path_query_array(long_context, '$.*')::text "
    "~ '^[[]((null|[0-9]{1,13})(, (null|[0-9]{1,13}))*)?[]]$')"
)


def _signed(source: str, sign: str) -> str:
    """The rows of transition table *source* as keys plus signed sums (*sign* ``+`` or ``-``), counted rows only."""
    sums = ", ".join(f"{sign}({expr}) AS {name}" for name, _t, _n, expr in _SUMS)
    keys = ", ".join(f"e.{k}" for k, _t, _n in _KEYS)
    return f"SELECT {keys}, {sums} FROM {source} e WHERE e.excluded_at IS NULL"  # noqa: S608


def _function(function: str, sources: tuple[tuple[str, str], ...]) -> str:
    """Trigger function *function*, appending the delta of *sources* ``(transition table, sign)`` per key."""
    union = "\n        UNION ALL\n        ".join(_signed(table, sign) for table, sign in sources)
    totals = ", ".join(f"sum(s.{name})" for name, _t, _n, _e in _SUMS)
    changed = " OR ".join(
        f"coalesce(sum(s.{name}), 0) <> 0" if nullable else f"sum(s.{name}) <> 0" for name, _t, nullable, _e in _SUMS
    )
    return f"""
CREATE OR REPLACE FUNCTION public.{function}() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, public AS $fn$
BEGIN
    -- Append only: no unique key, no row lock, nothing another writer waits for.
    INSERT INTO {_DELTA} ({_KEY_LIST}, {_SUM_LIST})
    SELECT {_KEY_LIST}, {totals}
    FROM (
    {union}
    ) s
    GROUP BY {_KEY_LIST}
    HAVING {changed};
    RETURN NULL;
END
$fn$
"""  # noqa: S608


_FUNCTIONS: tuple[tuple[str, str, str, tuple[tuple[str, str], ...]], ...] = (
    # (function and trigger name, event, REFERENCING clause, sources)
    ("ai_usage_daily_on_insert", "INSERT", "NEW TABLE AS new_rows", (("new_rows", "+"),)),
    (
        "ai_usage_daily_on_update",
        "UPDATE",
        "OLD TABLE AS old_rows NEW TABLE AS new_rows",
        (("old_rows", "-"), ("new_rows", "+")),
    ),
    ("ai_usage_daily_on_delete", "DELETE", "OLD TABLE AS old_rows", (("old_rows", "-"),)),
)

_TRUNCATE_FUNCTION = f"""
CREATE OR REPLACE FUNCTION public.ai_usage_daily_on_truncate() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, public AS $fn$
BEGIN
    TRUNCATE {_TABLE}, {_DELTA};
    RETURN NULL;
END
$fn$
"""


def _backfill() -> str:
    sums = ", ".join(f"sum({expr})" for _name, _t, _n, expr in _SUMS)
    keys = ", ".join(f"e.{k}" for k, _t, _n in _KEYS)
    select = f"SELECT {keys}, {sums} FROM {_ENTRIES} e WHERE e.excluded_at IS NULL GROUP BY {keys}"  # noqa: S608
    return f"INSERT INTO {_TABLE} ({_KEY_LIST}, {_SUM_LIST}) {select}"


def _refuse_bad_long_context() -> None:
    """Stop with the ids of entries the long-context check would refuse, rather than a bare constraint error."""
    bad = [
        row[0]
        for row in op.get_bind().execute(
            sa.text(f"SELECT id FROM {_ENTRIES} WHERE NOT ({_LONG_CONTEXT_CHECK}) ORDER BY id LIMIT 20")  # noqa: S608
        )
    ]
    if bad:
        ids = ", ".join(str(i) for i in bad)
        hint = f"UPDATE ai_usage_entries SET long_context = NULL WHERE id IN ({ids})"  # noqa: S608 (ids are ints)
        raise RuntimeError(
            f"ai_usage_entries rows with a long_context that is not an object of whole token counts "
            f"(first {len(bad)} ids: {ids}). Fix or clear them, for example with {hint}, then upgrade again."
        )


def upgrade() -> None:
    columns = [f"{k} {t}{'' if n else ' NOT NULL'}" for k, t, n in _KEYS]
    columns += [f"{s} {t}{'' if n else ' NOT NULL'}" for s, t, n, _e in _SUMS]
    op.execute(
        f"CREATE TABLE {_TABLE} (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, {', '.join(columns)}) "
        "WITH (fillfactor = 80)"
    )
    # Append-only log between the triggers and the compactor: no key, no index. Emptied by every
    # compaction, so vacuum it after a fixed number of dead rows rather than a fraction of its size.
    op.execute(
        f"CREATE TABLE {_DELTA} ({', '.join(columns)}, created_at timestamptz NOT NULL DEFAULT now()) "
        "WITH (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000)"
    )
    # The check below needs ACCESS EXCLUSIVE: take it first, not after a weaker lock. Reads and writes
    # of the entries wait from here to the end of the upgrade.
    op.execute(f"LOCK TABLE {_ENTRIES} IN ACCESS EXCLUSIVE MODE")
    _refuse_bad_long_context()
    op.execute(
        f"ALTER TABLE {_ENTRIES} ADD CONSTRAINT ck_ai_usage_entries_long_context_counts CHECK ({_LONG_CONTEXT_CHECK})"
    )
    op.execute("SET LOCAL work_mem = '256MB'")
    op.execute(_backfill())
    op.execute(f"CREATE UNIQUE INDEX uq_ai_usage_daily_key ON {_TABLE} ({_KEY_LIST}) NULLS NOT DISTINCT")
    op.execute(f"ANALYZE {_TABLE}")
    for name, event, referencing, sources in _FUNCTIONS:
        op.execute(_function(name, sources))
        op.execute(
            f"CREATE TRIGGER {name} AFTER {event} ON {_ENTRIES} REFERENCING {referencing} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION public.{name}()"
        )
    op.execute(_TRUNCATE_FUNCTION)
    op.execute(
        f"CREATE TRIGGER ai_usage_daily_on_truncate AFTER TRUNCATE ON {_ENTRIES} "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.ai_usage_daily_on_truncate()"
    )


def downgrade() -> None:
    for name in ("ai_usage_daily_on_truncate", *(f[0] for f in _FUNCTIONS)):
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON {_ENTRIES}")
        op.execute(f"DROP FUNCTION IF EXISTS public.{name}()")
    op.execute(f"ALTER TABLE {_ENTRIES} DROP CONSTRAINT IF EXISTS ck_ai_usage_entries_long_context_counts")
    op.execute(f"DROP TABLE IF EXISTS {_DELTA}")
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
