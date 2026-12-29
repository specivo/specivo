"""Every namespace of the two-key PostgreSQL advisory locks, in one place so no two share a value.

A two-key advisory lock is ``pg_advisory_*lock(namespace, key)``: the first key
names what is locked (a project's glossary, a link rebuild), the second which one
(usually a project id). Two features that picked the same namespace would wait
on each other, or a ``pg_try_advisory_lock`` would see the other's lock as its
own run, so every namespace is a member of :class:`LockNamespace`, which
``enum.unique`` and ``tests/unit/test_lock_namespaces.py`` keep free of
duplicates. Both keys are ``int4``.

Single-key locks (one ``bigint``, such as ``pg_advisory_xact_lock(hashtext(...))``)
live in a key space PostgreSQL keeps apart from the two-key one and are not
listed here. A lock keyed by an entity id takes the two-key form with a
namespace of its own: a bare id in the single-key space would wait on any
other feature that locks the same number (an issue id and a user id, say).
"""

from __future__ import annotations

import enum


@enum.unique
class LockNamespace(enum.IntEnum):
    """The first key of a two-key advisory lock. Add a member for a new lock; never reuse a value."""

    #: Link writes per target project (``entity_link_service``).
    LINK_TARGET_PROJECT = 0x5E4C
    #: Link writes per source, one namespace per source type (``entity_link_service``).
    LINK_SOURCE_ISSUE = 0x5E4D
    LINK_SOURCE_JOURNAL = 0x5E4E
    LINK_SOURCE_WIKI_PAGE = 0x5E4F
    #: A link graph rebuild of one project, 0 for the whole instance (``link_graph_admin_service``).
    LINK_REBUILD = 0x5E50
    #: A full-text reindex of one project, 0 for the whole instance (``tasks.search``).
    FTS_REINDEX = 0x5E51
    #: Computing a project's link suggestions (``link_suggestion_service``).
    LINK_SUGGESTIONS = 0x5E52
    #: One browser session (``session_service``, the second key is a hash of the session id).
    SESSION = 0x5E55
    #: The time entry source backfill (``cli.backfill_time_entry_source``).
    TIME_ENTRY_SOURCE_BACKFILL = 0x5E56
    #: The agent work session backfill (``agent_work_session_backfill``).
    AGENT_SESSION_BACKFILL = 0x5E57
    #: A project's glossary writes, matching and extraction stores (``concept_store.lock_project``).
    GLOSSARY = 672_001
    #: Superseding decisions in a project (``decision_relations``).
    DECISION_SUPERSEDE = 679_001
    #: The embedding backfill of one model (``tasks.embeddings``, the second key is the model id).
    EMBEDDING_BACKFILL = 0x5E59
    #: A group of table partitions (``core.partitioning``, the second key is a hash of the group).
    TABLE_PARTITIONS = 0x5350_0001
    #: A vector partition (``core.vector_partitions``, the second key is a hash of table and model).
    VECTOR_PARTITIONS = 0x5350_0002
    #: Folding the AI usage deltas into the daily rollup, and its rebuild (``ai_usage_rollup``).
    AI_USAGE_ROLLUP = 0x5350_0003
    #: Changes to one issue tree's nested set (``nested_set_service``, the second key is the root issue id).
    ISSUE_TREE = 0x5350_0004
    #: Adding journals to one issue (``journal_service``, the second key is the issue id).
    JOURNAL_ISSUE = 0x5350_0005
    #: The agent sessions read model's tree writes of one account (``agent_work_session_service``,
    #: the second key is the user id).
    AGENT_WORK_SESSION_ACCOUNT = 0x5350_0006
    #: The final quota check of a meeting recording upload (``meeting_media_limits``, the second key is
    #: the project id).
    MEETING_MEDIA_QUOTA = 0x5350_0007
    #: Every write to the settings table (``settings_service.lock_settings_writes``, the second key is 0): writers
    #: queue here before they lock any setting row, so two transactions never lock rows in opposite orders.
    SETTINGS_WRITE = 0x5350_0008
    #: The external image copy quota check and the write that follows it (``external_image_copies``, the second key
    #: is 0: one quota for the instance).
    EXTERNAL_IMAGE_COPY_QUOTA = 0x5350_0009
    #: The incoming mail storage quota check and the store that follows it (``inbound_mail.sources.delivery``,
    #: the second key is 0: one quota for the instance).
    MAIL_IN_STORAGE_QUOTA = 0x5350_0020
    #: One poll of one IMAP mail source (``inbound_mail.sources.imap``, the second key is the source id):
    #: two workers, or a worker and the ``poll`` command, never read the same mailbox at once.
    MAIL_IN_SOURCE_POLL = 0x5350_0021
    #: Serializes workers purging the same project.
    PROJECT_PURGE = 0x5350_0022
    #: The job that erases people from conversations (``tasks.conversations``, the second key is 0): one at a time.
    CONVERSATION_ERASURE = 0x5350_0023
    #: The job that imports older history into chats (``tasks.conversations``, the second key is 0): one at a time.
    CHAT_HISTORY_IMPORT = 0x5350_0024


__all__ = ["LockNamespace"]
