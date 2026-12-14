"""Wiki versions mark the current one; full-text search indexes only those.

Create Date: 2026-12-14
Revision ID: 0142
Revises: 0141

Wiki search joined every query to ``(SELECT page_id, MAX(version) FROM
wiki_contents GROUP BY page_id)`` to keep the latest version of each page,
and its GIN index held every version, so old versions multiplied the matches
it had to read and throw away (about ten versions per page on a busy wiki).

- ``wiki_contents.is_current`` is true on the version with the highest number
  of each page, and on no other (``uq_wiki_contents_current_page``, unique on
  ``page_id`` where current).
- The database keeps it so, whatever writes a version (editor, API, MCP,
  import, restore through a new version): ``trg_wiki_contents_current``
  (after insert) makes an inserted version current unless its page already
  has a higher one, and takes the mark off the previous one; ``trg_wiki_contents_current_moved``
  hands it to the highest remaining version when the current one is deleted
  or a version is renumbered or moved to another page. History, diffs and
  version reads do not look at the mark and still read every version.
- ``ix_wiki_contents_search_gin`` (every version) is replaced by
  ``ix_wiki_contents_search_gin_current``, partial on ``is_current``, which
  keyword search reads through.

Upgrade, on a large instance: one row per page is updated (in page id
batches), under an ``ACCESS EXCLUSIVE`` lock on ``wiki_contents``. All pending
migrations run in one transaction (``alembic/env.py``), so the lock is held
until the whole upgrade commits, not only while this migration runs: wiki
pages cannot be read or saved until then. The old
GIN index is dropped first so the update does not maintain it; the partial one
is built afterwards over the current versions only. Budget about a minute per
million versions.

Downgrade drops the triggers, the indexes and the column, and builds the GIN
index over every version again.
"""

import logging

from sqlalchemy import text

from alembic import context, op

revision = "0142"
down_revision = "0141"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

#: Page ids per backfill statement.
_BATCH = 20_000

_BACKFILL = """
    UPDATE wiki_contents wc SET is_current = true
    FROM (
        SELECT DISTINCT ON (page_id) id FROM wiki_contents
        WHERE true {range}
        ORDER BY page_id, version DESC
    ) latest
    WHERE wc.id = latest.id
"""

# The functions pin their search_path, so a caller's search_path cannot swap the
# tables or functions they name.
#
# What the triggers do not cover:
#
# - Two transactions that each add a version to one page at the same time
#   both mark theirs, and the second to commit fails on
#   uq_wiki_contents_current_page (or on uq_wiki_contents_page_version, if they
#   picked the same number). Writers serialise on the page instead: the editor
#   through the page's lock_version, the importer by locking the page row; the
#   wiki service answers a collision with a conflict (409).
# - Moving the current version of a page to another page that has a current
#   version (UPDATE ... SET page_id) fails on the unique index, which is not
#   deferrable, before the AFTER trigger could take the mark off. Nothing in
#   Specivo moves versions between pages; clear is_current first if you must.
_FUNCTIONS = (
    """
    CREATE OR REPLACE FUNCTION wiki_contents_mark_current(p_page_id integer) RETURNS void AS $$
    DECLARE
        v_latest integer;
    BEGIN
        SELECT id INTO v_latest FROM wiki_contents
        WHERE page_id = p_page_id ORDER BY version DESC LIMIT 1;
        -- Clear first: the unique index allows one current version per page at any moment.
        UPDATE wiki_contents SET is_current = false
        WHERE page_id = p_page_id AND is_current AND id IS DISTINCT FROM v_latest;
        UPDATE wiki_contents SET is_current = true WHERE id = v_latest AND NOT is_current;
    END;
    $$ LANGUAGE plpgsql SET search_path = pg_catalog, public
    """,
    # AFTER INSERT, not BEFORE: a row an INSERT ... ON CONFLICT DO NOTHING skips
    # fires no AFTER trigger, so its page keeps its current version. A version is
    # inserted unmarked (the column default) and marked here, if it is the newest.
    """
    CREATE OR REPLACE FUNCTION wiki_contents_current_on_insert() RETURNS trigger AS $$
    BEGIN
        PERFORM wiki_contents_mark_current(NEW.page_id);
        RETURN NULL;
    END;
    $$ LANGUAGE plpgsql SET search_path = pg_catalog, public
    """,
    """
    CREATE OR REPLACE FUNCTION wiki_contents_current_on_move() RETURNS trigger AS $$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            IF OLD.is_current THEN
                PERFORM wiki_contents_mark_current(OLD.page_id);
            END IF;
            RETURN NULL;
        END IF;
        PERFORM wiki_contents_mark_current(NEW.page_id);
        IF OLD.page_id <> NEW.page_id THEN
            PERFORM wiki_contents_mark_current(OLD.page_id);
        END IF;
        RETURN NULL;
    END;
    $$ LANGUAGE plpgsql SET search_path = pg_catalog, public
    """,
)

_TRIGGERS = (
    """
    CREATE TRIGGER trg_wiki_contents_current
        AFTER INSERT ON wiki_contents
        FOR EACH ROW EXECUTE FUNCTION wiki_contents_current_on_insert()
    """,
    """
    CREATE TRIGGER trg_wiki_contents_current_moved
        AFTER DELETE OR UPDATE OF version, page_id ON wiki_contents
        FOR EACH ROW EXECUTE FUNCTION wiki_contents_current_on_move()
    """,
)


def _backfill() -> None:
    if context.is_offline_mode():
        op.execute(_BACKFILL.format(range=""))
        return
    conn = op.get_bind()
    low, high = conn.execute(
        text("SELECT COALESCE(min(page_id), 1) - 1, COALESCE(max(page_id), 0) FROM wiki_contents")
    ).one()
    statement = text(_BACKFILL.format(range="AND page_id > :low AND page_id <= :high"))
    done = 0
    while low < high:
        done += conn.execute(statement, {"low": low, "high": low + _BATCH}).rowcount
        low += _BATCH
    logger.info("wiki_contents: %s current versions marked", done)


def upgrade() -> None:
    op.execute("ALTER TABLE wiki_contents ADD COLUMN is_current boolean NOT NULL DEFAULT false")
    op.execute("DROP INDEX IF EXISTS ix_wiki_contents_search_gin")
    _backfill()
    op.execute("CREATE UNIQUE INDEX uq_wiki_contents_current_page ON wiki_contents (page_id) WHERE is_current")
    op.execute(
        "CREATE INDEX ix_wiki_contents_search_gin_current ON wiki_contents USING gin (search_vector) WHERE is_current"
    )
    for statement in (*_FUNCTIONS, *_TRIGGERS):
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_wiki_contents_current_moved ON wiki_contents")
    op.execute("DROP TRIGGER IF EXISTS trg_wiki_contents_current ON wiki_contents")
    op.execute("DROP FUNCTION IF EXISTS wiki_contents_current_on_move()")
    op.execute("DROP FUNCTION IF EXISTS wiki_contents_current_on_insert()")
    op.execute("DROP FUNCTION IF EXISTS wiki_contents_mark_current(integer)")
    op.execute("DROP INDEX IF EXISTS ix_wiki_contents_search_gin_current")
    op.execute("DROP INDEX IF EXISTS uq_wiki_contents_current_page")
    op.execute("ALTER TABLE wiki_contents DROP COLUMN is_current")
    op.execute("CREATE INDEX ix_wiki_contents_search_gin ON wiki_contents USING gin (search_vector)")
