"""BIGINT keys on journals and search chunks; redundant indexes dropped; bare foreign keys indexed.

Create Date: 2026-12-03
Revision ID: 0114
Revises: 0113

Keys. ``journals``, ``journal_details`` and ``search_chunks`` grow with
activity, so their ids become ``BIGINT`` now, while widening is cheap:

- ``journals.id`` and every column that references it
  (``journals.reply_to_id``, ``journal_details.journal_id``,
  ``reactions.journal_id``, ``mentions.journal_id``,
  ``notifications.journal_id``, ``entity_links.source_journal_id``);
- ``journal_details.id`` and ``relation_history_fix_0107.journal_detail_id``
  (the 0107 record table);
- ``search_chunks.id`` and ``chunk_embeddings.chunk_id``;
- the columns that hold a journal id without a foreign key:
  ``search_sources.entity_id`` (a comment's search source),
  ``attachments.container_id`` (a comment's files) and
  ``import_id_map.target_id`` (an imported comment).

``relation_history_fix_0107`` is skipped where it was dropped by hand (the
0107 downgrade allows that). Their sequences become ``BIGINT`` too. Values do not change. Each table is
rewritten once (all its columns in one ``ALTER TABLE``) under an
``ACCESS EXCLUSIVE`` lock; foreign keys and indexes are rebuilt by PostgreSQL.
``search_sources.id`` stays ``INTEGER`` (one row per issue, page or comment
source, not per chunk), so ``search_chunks.source_id`` does too.

Indexes. Dropped, because another index of the table with the same leading
columns and the same predicate serves every lookup they served (named in
:data:`_DROPPED` next to each): exact duplicates, and indexes whose columns
lead a longer index. On the partitioned audit log the
drop on the parent drops the index of every partition; months attached later
copy the parent's indexes. The audit log keeps its BRIN index on
``created_at``: reads of a stretch of time with no other filter (the audit
throttle sweep, the admin list filtered by date) need it on PostgreSQL before
18, which cannot skip-scan ``ix_security_audit_event_type_created``, and it
costs next to nothing on append-only rows.

Added (:data:`_ADDED`): an index for each foreign key that had none, so that
deleting the referenced row does not scan the table. Partial
(``WHERE col IS NOT NULL``) on nullable columns. Small lookup and
configuration tables (trackers, issue categories, recurring patterns,
per-project embedding configs) are left as they are; the guard test lists them.

The downgrade drops the added indexes, recreates the dropped ones and turns the
columns and sequences back into ``INTEGER``. It refuses, with the table and
column named, when a stored id or a sequence has gone past the ``INTEGER``
range.
"""

from __future__ import annotations

from sqlalchemy import text

from alembic import op

revision = "0114"
down_revision = "0113"
branch_labels = None
depends_on = None

_INT4_MAX = 2**31 - 1

#: Per table, the columns that become BIGINT, in an order that keeps the parents first.
_WIDENED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("journals", ("id", "reply_to_id")),
    ("journal_details", ("id", "journal_id")),
    ("reactions", ("journal_id",)),
    ("mentions", ("journal_id",)),
    ("notifications", ("journal_id",)),
    ("entity_links", ("source_journal_id",)),
    ("relation_history_fix_0107", ("journal_detail_id",)),
    ("search_sources", ("entity_id",)),
    ("search_chunks", ("id",)),
    ("chunk_embeddings", ("chunk_id",)),
    ("attachments", ("container_id",)),
    ("import_id_map", ("target_id",)),
)

_SEQUENCES = ("journals_id_seq", "journal_details_id_seq", "search_chunks_id_seq")

#: Index name -> (its definition, recreated by the downgrade; the index that covers it).
_DROPPED: dict[str, tuple[str, str]] = {
    # Exact duplicates.
    "idx_issue_display_key": (
        "CREATE INDEX idx_issue_display_key ON issues (project_key, sequence_number)",
        "uq_issue_display_key",
    ),
    "ix_search_sources_type_entity": (
        "CREATE INDEX ix_search_sources_type_entity ON search_sources (source_type, entity_id)",
        "uq_search_source",
    ),
    "ix_projects_identifier": (
        "CREATE INDEX ix_projects_identifier ON projects (identifier)",
        "projects_identifier_key",
    ),
    "ix_metadata_presets_slug": (
        "CREATE UNIQUE INDEX ix_metadata_presets_slug ON metadata_presets (slug)",
        "metadata_presets_slug_key",
    ),
    # The column leads a longer index.
    "ix_journals_issue_id": ("CREATE INDEX ix_journals_issue_id ON journals (issue_id)", "uq_journals_issue_sequence"),
    "ix_journals_project_id": (
        "CREATE INDEX ix_journals_project_id ON journals (project_id)",
        "idx_journals_project_created",
    ),
    "ix_issues_project_id": ("CREATE INDEX ix_issues_project_id ON issues (project_id)", "ix_issues_project_created"),
    "ix_search_chunks_source_id": (
        "CREATE INDEX ix_search_chunks_source_id ON search_chunks (source_id)",
        "uq_search_chunk",
    ),
    "ix_chunk_embeddings_chunk_id": (
        "CREATE INDEX ix_chunk_embeddings_chunk_id ON chunk_embeddings (chunk_id)",
        "uq_chunk_embedding",
    ),
    "ix_reactions_journal_id": ("CREATE INDEX ix_reactions_journal_id ON reactions (journal_id)", "uq_reaction"),
    "ix_mentions_journal_id": ("CREATE INDEX ix_mentions_journal_id ON mentions (journal_id)", "uq_mention"),
    "ix_watchers_issue_id": ("CREATE INDEX ix_watchers_issue_id ON watchers (issue_id)", "uq_watchers_issue_user"),
    "ix_wiki_contents_page_id": (
        "CREATE INDEX ix_wiki_contents_page_id ON wiki_contents (page_id)",
        "uq_wiki_contents_page_version",
    ),
    "ix_wiki_redirects_wiki_id": (
        "CREATE INDEX ix_wiki_redirects_wiki_id ON wiki_redirects (wiki_id)",
        "uq_wiki_redirects_from",
    ),
    "ix_tag_links_tag_id": ("CREATE INDEX ix_tag_links_tag_id ON tag_links (tag_id)", "uq_tag_links_tag_issue"),
    "ix_members_user_id": ("CREATE INDEX ix_members_user_id ON members (user_id)", "uq_members_user_project"),
    "ix_members_group_id": ("CREATE INDEX ix_members_group_id ON members (group_id)", "uq_members_group_project"),
    "ix_issue_relations_from": (
        "CREATE INDEX ix_issue_relations_from ON issue_relations (issue_from_id)",
        "uq_issue_relation",
    ),
    "ix_entity_suggestions_model_id": (
        "CREATE INDEX ix_entity_suggestions_model_id ON entity_suggestions (model_id)",
        "uq_entity_suggestions_pair",
    ),
    "ix_entity_links_source_issue_id": (
        "CREATE INDEX ix_entity_links_source_issue_id ON entity_links (source_issue_id)",
        "uq_entity_links_source_target",
    ),
    "ix_enabled_modules_project_id": (
        "CREATE INDEX ix_enabled_modules_project_id ON enabled_modules (project_id)",
        "uq_enabled_modules_project_name",
    ),
    "ix_issue_categories_project_id": (
        "CREATE INDEX ix_issue_categories_project_id ON issue_categories (project_id)",
        "uq_issue_categories_project_name",
    ),
    "ix_metadata_schemas_project_id": (
        "CREATE INDEX ix_metadata_schemas_project_id ON metadata_schemas (project_id)",
        "uq_metadata_schema_project_tracker_name",
    ),
    "ix_wf_transitions_lookup": (
        "CREATE INDEX ix_wf_transitions_lookup ON workflow_transitions (tracker_id, role_id, old_status_id)",
        "uq_workflow_transition",
    ),
    "ix_webhook_deliveries_webhook_id": (
        "CREATE INDEX ix_webhook_deliveries_webhook_id ON webhook_deliveries (webhook_id)",
        "ix_webhook_deliveries_webhook_id_created_at",
    ),
    "ix_project_embedding_configs_project_id": (
        "CREATE INDEX ix_project_embedding_configs_project_id ON project_embedding_configs (project_id)",
        "uq_project_embedding_config",
    ),
    "ix_agent_group_memberships_group_id": (
        "CREATE INDEX ix_agent_group_memberships_group_id ON agent_group_memberships (group_id)",
        "uq_agent_group_member",
    ),
    "ix_notification_channel_configs_user_id": (
        "CREATE INDEX ix_notification_channel_configs_user_id ON notification_channel_configs (user_id)",
        "uq_user_channel",
    ),
    "ix_recurrence_exceptions_pattern_id": (
        "CREATE INDEX ix_recurrence_exceptions_pattern_id ON recurrence_exceptions (recurring_pattern_id)",
        "uq_recurrence_exception",
    ),
    "ix_user_group_members_group_id": (
        "CREATE INDEX ix_user_group_members_group_id ON user_group_members (group_id)",
        "uq_user_group_members_group_user",
    ),
    "ix_user_identities_provider_id": (
        "CREATE INDEX ix_user_identities_provider_id ON user_identities (provider_id)",
        "uq_user_identities_provider_user",
    ),
    "ix_sso_group_mappings_provider_id": (
        "CREATE INDEX ix_sso_group_mappings_provider_id ON sso_group_mappings (provider_id)",
        "uq_sso_group_mappings_provider_group_user_group",
    ),
    # The partitioned audit log: created on the parent, which creates it on every partition.
    "ix_security_audit_event_type": (
        "CREATE INDEX ix_security_audit_event_type ON security_audit_logs (event_type)",
        "ix_security_audit_event_type_created",
    ),
    "ix_security_audit_user_id": (
        "CREATE INDEX ix_security_audit_user_id ON security_audit_logs (user_id)",
        "ix_security_audit_user_id_created",
    ),
}

#: Index name -> definition, for the foreign keys that had no index.
_ADDED: dict[str, str] = {
    "ix_credential_audit_logs_credential_id": (
        "CREATE INDEX ix_credential_audit_logs_credential_id ON credential_audit_logs (credential_id)"
        " WHERE credential_id IS NOT NULL"
    ),
    "ix_credential_audit_logs_system_id": (
        "CREATE INDEX ix_credential_audit_logs_system_id ON credential_audit_logs (system_id)"
    ),
    "ix_credential_audit_logs_agent_user_id": (
        "CREATE INDEX ix_credential_audit_logs_agent_user_id ON credential_audit_logs (agent_user_id)"
    ),
    "ix_active_timers_project_id": "CREATE INDEX ix_active_timers_project_id ON active_timers (project_id)",
    "ix_active_timers_issue_id": (
        "CREATE INDEX ix_active_timers_issue_id ON active_timers (issue_id) WHERE issue_id IS NOT NULL"
    ),
    "ix_recurrence_exceptions_materialized_issue_id": (
        "CREATE INDEX ix_recurrence_exceptions_materialized_issue_id ON recurrence_exceptions"
        " (materialized_issue_id) WHERE materialized_issue_id IS NOT NULL"
    ),
    "ix_time_entries_activity_id": "CREATE INDEX ix_time_entries_activity_id ON time_entries (activity_id)",
    "ix_workflow_transitions_role_id": (
        "CREATE INDEX ix_workflow_transitions_role_id ON workflow_transitions (role_id)"
    ),
    "ix_workflow_transitions_old_status_id": (
        "CREATE INDEX ix_workflow_transitions_old_status_id ON workflow_transitions (old_status_id)"
    ),
    "ix_workflow_transitions_new_status_id": (
        "CREATE INDEX ix_workflow_transitions_new_status_id ON workflow_transitions (new_status_id)"
    ),
    "ix_workflow_field_rules_role_id": (
        "CREATE INDEX ix_workflow_field_rules_role_id ON workflow_field_rules (role_id)"
    ),
    "ix_workflow_field_rules_status_id": (
        "CREATE INDEX ix_workflow_field_rules_status_id ON workflow_field_rules (status_id)"
    ),
    "ix_wiki_pages_deleted_by_id": (
        "CREATE INDEX ix_wiki_pages_deleted_by_id ON wiki_pages (deleted_by_id) WHERE deleted_by_id IS NOT NULL"
    ),
    "ix_tag_links_created_by_id": (
        "CREATE INDEX ix_tag_links_created_by_id ON tag_links (created_by_id) WHERE created_by_id IS NOT NULL"
    ),
    "ix_tags_created_by_id": (
        "CREATE INDEX ix_tags_created_by_id ON tags (created_by_id) WHERE created_by_id IS NOT NULL"
    ),
    "ix_project_key_aliases_renamed_by_id": (
        "CREATE INDEX ix_project_key_aliases_renamed_by_id ON project_key_aliases (renamed_by_id)"
    ),
}


#: A table that may have been dropped by hand: 0107's record of the rows it changed.
_OPTIONAL = frozenset({"relation_history_fix_0107"})


def _present(table: str) -> bool:
    return table not in _OPTIONAL or op.get_bind().scalar(text("SELECT to_regclass(:t)"), {"t": table}) is not None


def _alter_types(kind: str) -> None:
    for table, columns in _WIDENED:
        if not _present(table):
            continue
        changes = ", ".join(f"ALTER COLUMN {column} TYPE {kind}" for column in columns)
        op.execute(f"ALTER TABLE {table} {changes}")
    for sequence in _SEQUENCES:
        op.execute(f"ALTER SEQUENCE {sequence} AS {kind}")


def _refuse_overflow() -> None:
    """Stop the downgrade, naming the column or sequence, when a value no longer fits in INTEGER."""
    bind = op.get_bind()
    for table, columns in _WIDENED:
        if not _present(table):
            continue
        for column in columns:
            query = f"SELECT max({column}) FROM {table} WHERE {column} > {_INT4_MAX}"  # noqa: S608 - fixed names
            over = bind.execute(text(query)).scalar()
            if over is not None:
                raise RuntimeError(
                    f"Cannot downgrade 0114: {table}.{column} holds {over}, above the INTEGER range."
                    " Remove or renumber those rows first."
                )
    for sequence in _SEQUENCES:
        last = bind.execute(text(f"SELECT last_value FROM {sequence}")).scalar()  # noqa: S608 - fixed names
        if last is not None and last > _INT4_MAX:
            raise RuntimeError(
                f"Cannot downgrade 0114: sequence {sequence} is at {last}, above the INTEGER range."
                f" Reset it with setval() below {_INT4_MAX} first."
            )


def upgrade() -> None:
    # Drop first, so the rewrites rebuild fewer indexes.
    for name in _DROPPED:
        op.execute(f"DROP INDEX {name}")
    _alter_types("BIGINT")
    for definition in _ADDED.values():
        op.execute(definition)


def downgrade() -> None:
    _refuse_overflow()
    for name in _ADDED:
        op.execute(f"DROP INDEX {name}")
    _alter_types("INTEGER")
    for definition, _covered_by in _DROPPED.values():
        op.execute(definition)
