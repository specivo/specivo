"""Drop low-value indexes of the write-heavy tables, index the foreign keys that need one.

Create Date: 2026-12-18
Revision ID: 0154
Revises: 0153

Every index of a table is written on each insert, and on each update that is
not HOT. ``ai_usage_entries`` (written on every reporter push) carried 17
indexes, more bytes than its rows, and ``entity_links`` nearly three times
its heap in indexes. Usage statistics of a small instance showed most of the
dropped ones never scanned; that alone decided nothing (a small table is read
by sequential scan anyway), so each index was judged by two questions:

1. Does deleting or re-keying the **parent** row of a foreign key need it? A
   foreign key check without an index reads the whole child table, once per
   parent row deleted. Kept wherever the parent is deleted in normal use: API
   keys (deleted by their owner), subscriptions, prices, attachments, agent
   sessions (merged), versions, sprints, issue categories (with their
   project), journals (with their issue), projects. Not needed where it never
   is: **users** are deactivated, never deleted (and several of their foreign
   keys are ``RESTRICT``); currencies, AI tools, billing accounts, trackers
   and priorities have no delete path either.
2. Does a read need it at scale? Kept where a query starts from the column.

Dropped (the schema guard lists each unindexed foreign key with its reason):

- ``ai_usage_entries``:
  ``ix_..._marginal_currency``, ``_api_equivalent_currency``,
  ``_reported_cost_currency`` (currencies are never deleted; reads filter by
  user, project or day first and only then by currency);
  ``_excluded_by_id`` (users; no read); ``_tool_slug`` (tools are never
  deleted; the list filter on a tool always comes with a person, project or
  day); ``_billing_account_id`` (accounts are never deleted; the re-billing
  of an account reads ``account = x OR <route or owner rule>`` in id order,
  which no single index serves); ``_priced_at`` (only the "recompute every
  model in a range" admin action read it, in id-ordered batches; the per
  model count and recompute use ``_model_priced_at``); ``_project_date``
  (``_project_unattended_date`` leads with the same column and serves
  ``project + date range`` through a B-tree skip scan over the two values of
  ``unattended``, PostgreSQL 18 and later; it also serves the project's
  cascade).
- ``ai_usage_entries._subscription_id`` is replaced by the partial
  ``ix_ai_usage_entries_subscription_date (subscription_id, usage_date) WHERE
  subscription_id IS NOT NULL``: it serves the subscription's ``SET NULL``
  and the seat report, which reads a plan's entries by day.
- ``entity_links``: ``ix_..._created_by_id``, ``_created_on_behalf_of_id``,
  ``_confirmed_by_id``, ``_confirmed_on_behalf_of_id`` (users; no read).
- ``agent_work_activities``: ``_tool_slug``, ``_reporter_user_id`` (tools,
  users; no read).
- ``journals``: ``_on_behalf_of_id``, ``_edited_by_id``, ``_resolved_by_id``
  (users; no read); ``idx_journals_created_at_brin`` (every read by time uses
  ``ix_journals_created_at_id`` or ``idx_journals_project_created``).
- ``issues``: ``_on_behalf_of_id`` (users; read only together with the
  author); ``_tracker_id``, ``_priority_id`` (never deleted; a handful of
  values, too unselective for an index to help a read);
  ``_recurring_pattern_id`` (``uq_issue_occurrence`` leads with the same
  column; ``recurring_pattern_id = x`` implies its ``IS NOT NULL``
  predicate).
- ``tags``: ``ix_tags_project_id`` (``uq_tags_project_name_lower`` leads with
  ``project_id``).

Made partial (``WHERE col IS NOT NULL``; same name, most rows hold NULL):
``ix_entity_links_target_attachment_id``, ``ix_journals_api_key_id``,
``ix_journals_reply_to_id``, ``ix_issues_category_id``.

Kept on ``ai_usage_entries``: ``uq_..._user_key`` (reporter upsert),
``_user_date``, ``_user_session``, ``_project_unattended_date``,
``_reporter_date``, ``_issue_id`` (issues are deleted), ``_reporter_api_key_id``
(keys are deleted), ``_price_id`` (a price row's use is counted before it may
be deleted or ended), ``_model_priced_at``. On ``journals``: ``_user_id`` (the
dashboard's activity of one person). On ``issues``: ``_author_id`` (the "own"
visibility and the same dashboard filter).

Added:

- ``ix_agent_work_activities_usage_date``: the activity retention purge
  takes the expired rows by day, batch after batch. A B-tree rather than a
  BRIN: an index scan skips the rows the batches before it deleted (they are
  marked dead in the index), where a BRIN bitmap scan reads them again each
  batch until vacuum. It replaces two dropped indexes of the table.
- ``ix_recurring_patterns_template_category_id``, ``_template_fixed_version_id``,
  ``_template_sprint_id``, partial: versions and sprints are deleted, and
  categories go with their project, each clearing the templates that name
  them. The pattern's other unindexed foreign keys point at users or lookup
  rows that are never deleted.

Every index is built and dropped with ``CONCURRENTLY`` (outside the upgrade's
transaction), so writes go on. A drop waits for the transactions using the
table; a build reads the table twice. An index made partial is dropped
before its replacement is built, so for that build the parent's deletes
read the child table. An upgrade interrupted half way can be run again: an
invalid index a cancelled build left behind is dropped and built again.

Downgrade drops what was added and builds the dropped indexes again, also
concurrently.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0154"
down_revision = "0153"
branch_labels = None
depends_on = None

#: Indexes this migration adds: name, table, body after ``ON <table>``.
_ADDED: tuple[tuple[str, str, str], ...] = (
    (
        "ix_ai_usage_entries_subscription_date",
        "ai_usage_entries",
        "(subscription_id, usage_date) WHERE subscription_id IS NOT NULL",
    ),
    ("ix_agent_work_activities_usage_date", "agent_work_activities", "(usage_date)"),
    *(
        (f"ix_recurring_patterns_{column}", "recurring_patterns", f"({column}) WHERE {column} IS NOT NULL")
        for column in ("template_category_id", "template_fixed_version_id", "template_sprint_id")
    ),
)

#: Indexes made partial under the same name: name, table, old body, new body.
_PARTIAL: tuple[tuple[str, str, str, str], ...] = tuple(
    (name, table, f"({column})", f"({column}) WHERE {column} IS NOT NULL")
    for name, table, column in (
        ("ix_entity_links_target_attachment_id", "entity_links", "target_attachment_id"),
        ("ix_journals_api_key_id", "journals", "api_key_id"),
        ("ix_journals_reply_to_id", "journals", "reply_to_id"),
        ("ix_issues_category_id", "issues", "category_id"),
    )
)

#: Indexes this migration drops: name, table, body (to build them again on downgrade).
_DROPPED: tuple[tuple[str, str, str], ...] = (
    ("ix_ai_usage_entries_marginal_currency", "ai_usage_entries", "(marginal_currency)"),
    ("ix_ai_usage_entries_api_equivalent_currency", "ai_usage_entries", "(api_equivalent_currency)"),
    ("ix_ai_usage_entries_reported_cost_currency", "ai_usage_entries", "(reported_cost_currency)"),
    ("ix_ai_usage_entries_excluded_by_id", "ai_usage_entries", "(excluded_by_id)"),
    ("ix_ai_usage_entries_tool_slug", "ai_usage_entries", "(tool_slug)"),
    ("ix_ai_usage_entries_billing_account_id", "ai_usage_entries", "(billing_account_id)"),
    ("ix_ai_usage_entries_priced_at", "ai_usage_entries", "(priced_at)"),
    ("ix_ai_usage_entries_project_date", "ai_usage_entries", "(project_id, usage_date)"),
    ("ix_ai_usage_entries_subscription_id", "ai_usage_entries", "(subscription_id)"),
    *(
        (f"ix_entity_links_{column}", "entity_links", f"({column}) WHERE {column} IS NOT NULL")
        for column in ("created_by_id", "created_on_behalf_of_id", "confirmed_by_id", "confirmed_on_behalf_of_id")
    ),
    ("ix_agent_work_activities_tool_slug", "agent_work_activities", "(tool_slug)"),
    ("ix_agent_work_activities_reporter_user_id", "agent_work_activities", "(reporter_user_id)"),
    *(
        (f"ix_journals_{column}", "journals", f"({column}) WHERE {column} IS NOT NULL")
        for column in ("on_behalf_of_id", "edited_by_id", "resolved_by_id")
    ),
    ("idx_journals_created_at_brin", "journals", "USING brin (created_at)"),
    ("ix_issues_on_behalf_of_id", "issues", "(on_behalf_of_id) WHERE on_behalf_of_id IS NOT NULL"),
    ("ix_issues_tracker_id", "issues", "(tracker_id)"),
    ("ix_issues_priority_id", "issues", "(priority_id)"),
    ("ix_issues_recurring_pattern_id", "issues", "(recurring_pattern_id)"),
    ("ix_tags_project_id", "tags", "(project_id)"),
)


def _is_invalid(name: str) -> bool:
    """Whether *name* is an index a cancelled concurrent build left invalid."""
    valid = op.get_bind().scalar(
        text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
    )
    return valid is False


def _is_partial(name: str) -> bool | None:
    """Whether index *name* has a predicate; None when it does not exist."""
    partial = op.get_bind().scalar(
        text("SELECT indpred IS NOT NULL FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name}
    )
    return None if partial is None else bool(partial)


def _create(name: str, table: str, body: str) -> None:
    if _is_invalid(name):
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {body}")


def _drop(name: str) -> None:
    op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


def _swap(name: str, table: str, body: str, *, partial: bool) -> None:
    """Build *name* again with *body* unless it already has the wanted shape."""
    if _is_partial(name) is not partial:
        _drop(name)
    _create(name, table, body)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, body in _ADDED:
            _create(name, table, body)
        for name, table, _old, new in _PARTIAL:
            _swap(name, table, new, partial=True)
        for name, _table, _body in _DROPPED:
            _drop(name)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, body in reversed(_DROPPED):
            _create(name, table, body)
        for name, table, old, _new in reversed(_PARTIAL):
            _swap(name, table, old, partial=False)
        for name, _table, _body in reversed(_ADDED):
            _drop(name)
