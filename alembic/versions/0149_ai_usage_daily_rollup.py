"""AI usage per day: a rollup the budget check and the spend reports read, kept in step by triggers.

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
update, delete; transition tables) add each statement's signed delta per key
with ``INSERT ... ON CONFLICT DO UPDATE`` in the writing transaction, and
delete a key whose last entry went; a fourth empties the rollup on
``TRUNCATE``. Triggers rather than service code because they see every write:
ORM writes, bulk ``UPDATE`` statements (cost recomputation, billing
re-resolution) and the foreign keys' ``ON DELETE CASCADE`` (a deleted project)
and ``SET NULL`` (a deleted subscription or billing account), which no service
call runs. An update that changes no key or sum (a reporter resending the
same totals, a comment) adds nothing and takes no lock.

The upgrade fills the rollup from the existing entries in one grouped pass,
with writes to ``ai_usage_entries`` blocked (``SHARE ROW EXCLUSIVE``; reads go
on) so no write falls between the backfill and the triggers. It took about
11 seconds for 3 million entries on a test instance; budget about a minute per
10 million entries.

No index on ``usage_date`` alone is added for the reads that stay on the
entries (agent time, issue and branch groupings): on PostgreSQL 18 and later
the planner skip-scans ``ix_ai_usage_entries_project_date`` for a date range
over every project, and measured faster with it than with a new index.

Downgrade drops the triggers, their functions and the rollup; nothing else
changed.
"""

from __future__ import annotations

from alembic import op

revision = "0149"
down_revision = "0148"
branch_labels = None
depends_on = None

_TABLE = "ai_usage_daily"

#: Key columns, as on ``ai_usage_entries``, with their types.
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


def _signed(source: str, sign: str) -> str:
    """The rows of transition table *source* as keys plus signed sums (*sign* ``+`` or ``-``), counted rows only."""
    sums = ", ".join(f"{sign}({expr}) AS {name}" for name, _t, _n, expr in _SUMS)
    keys = ", ".join(f"e.{k}" for k, _t, _n in _KEYS)
    return f"SELECT {keys}, {sums} FROM {source} e WHERE e.excluded_at IS NULL"  # noqa: S608


def _function(function: str, sources: tuple[tuple[str, str], ...]) -> str:
    """Trigger function *function*, adding the delta of *sources* ``(transition table, sign)`` to the rollup."""
    union = "\n        UNION ALL\n        ".join(_signed(table, sign) for table, sign in sources)
    totals = ", ".join(f"sum(s.{name}) AS {name}" for name, _t, _n, _e in _SUMS)
    changed = " OR ".join(
        f"coalesce(sum(s.{name}), 0) <> 0" if nullable else f"sum(s.{name}) <> 0" for name, _t, nullable, _e in _SUMS
    )
    added = ", ".join(f"{name} = d.{name} + EXCLUDED.{name}" for name, _t, _n, _e in _SUMS)
    return f"""
CREATE OR REPLACE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE
    emptied bigint[];
BEGIN
    -- One signed delta per key, in key order (two writers lock shared keys in the same order).
    WITH delta AS (
        SELECT {_KEY_LIST}, {totals}
        FROM (
        {union}
        ) s
        GROUP BY {_KEY_LIST}
        HAVING {changed}
        ORDER BY {_KEY_LIST}
    ),
    upserted AS (
        INSERT INTO {_TABLE} AS d ({_KEY_LIST}, {_SUM_LIST})
        SELECT {_KEY_LIST}, {_SUM_LIST} FROM delta
        ON CONFLICT ({_KEY_LIST}) DO UPDATE SET {added}
        RETURNING d.id, d.entries
    )
    SELECT array_agg(id) INTO emptied FROM upserted WHERE entries = 0;
    IF emptied IS NOT NULL THEN
        DELETE FROM {_TABLE} WHERE id = ANY(emptied) AND entries = 0;
    END IF;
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
CREATE OR REPLACE FUNCTION ai_usage_daily_on_truncate() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    DELETE FROM {_TABLE};
    RETURN NULL;
END
$fn$
"""  # noqa: S608


def _backfill() -> str:
    sums = ", ".join(f"sum({expr})" for _name, _t, _n, expr in _SUMS)
    keys = ", ".join(f"e.{k}" for k, _t, _n in _KEYS)
    return (
        f"INSERT INTO {_TABLE} ({_KEY_LIST}, {_SUM_LIST}) "
        f"SELECT {keys}, {sums} FROM ai_usage_entries e WHERE e.excluded_at IS NULL GROUP BY {keys}"
    )  # noqa: S608


def upgrade() -> None:
    columns = [f"{k} {t}{'' if n else ' NOT NULL'}" for k, t, n in _KEYS]
    columns += [f"{s} {t}{'' if n else ' NOT NULL'}" for s, t, n, _e in _SUMS]
    op.execute(
        f"CREATE TABLE {_TABLE} (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, {', '.join(columns)}) "
        "WITH (fillfactor = 80)"
    )
    # Writers wait from here to the end of the upgrade; readers do not.
    op.execute("LOCK TABLE ai_usage_entries IN SHARE ROW EXCLUSIVE MODE")
    op.execute("SET LOCAL work_mem = '256MB'")
    op.execute(_backfill())
    op.execute(f"CREATE UNIQUE INDEX uq_{_TABLE}_key ON {_TABLE} ({_KEY_LIST}) NULLS NOT DISTINCT")
    op.execute(f"ANALYZE {_TABLE}")
    for name, event, referencing, sources in _FUNCTIONS:
        op.execute(_function(name, sources))
        op.execute(
            f"CREATE TRIGGER {name} AFTER {event} ON ai_usage_entries REFERENCING {referencing} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {name}()"
        )
    op.execute(_TRUNCATE_FUNCTION)
    op.execute(
        "CREATE TRIGGER ai_usage_daily_on_truncate AFTER TRUNCATE ON ai_usage_entries "
        "FOR EACH STATEMENT EXECUTE FUNCTION ai_usage_daily_on_truncate()"
    )


def downgrade() -> None:
    for name in ("ai_usage_daily_on_truncate", *(f[0] for f in _FUNCTIONS)):
        op.execute(f"DROP TRIGGER IF EXISTS {name} ON ai_usage_entries")
        op.execute(f"DROP FUNCTION IF EXISTS {name}()")
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
