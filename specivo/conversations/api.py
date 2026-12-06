"""The facade of conversations: what core code may use (with :mod:`specivo.conversations.schemas`).

Import-linter holds the boundary (``pyproject.toml``): core imports this
module and the schemas, never the package's models, services or policy
modules; the package itself never imports a core service or a core model
other than the shared base, and asks core through
:mod:`~specivo.conversations.ports`, whose implementations core registers
here (:func:`register_ports`).

- **Containers** (:mod:`~specivo.conversations.services.conversation_service`):
  create, get, lock, delete, purge a project's, keep the members.
- **Transcripts**: import, review, redaction, speakers, history.
- **What core reads of passages** (:mod:`~specivo.conversations.services.passage_reads`):
  by number or id, the text of a range, the latest time, the people mapped,
  and the parts of the allowed cross-schema statements
  (:mod:`~specivo.conversations.cross_schema_allowlist`).
- **Hooks** core fills in: passage links follow edits, the link check of a
  replace import, the series memory of speakers (read before matching,
  written on every hand mapping).
- **Policies** of the kinds register here.
- **The orphan sweep** (:func:`sweep_orphans`).
- **Partitions** of the passage tables per kind
  (:mod:`~specivo.conversations.services.partitions`): the sibling groups
  for the registry, create ahead, drop a past month, the health check's
  missing months, the dashboard overview.
"""

from __future__ import annotations

from specivo.conversations.models.conversation import (
    ACCESS_MEMBERS,
    ACCESS_PROJECT,
    KIND_MEETING,
    ORIGIN_MEETING_ROSTER,
    ROLE_MEMBER,
    ROLE_OWNER,
    Conversation,
)
from specivo.conversations.models.passage import REDACTED_PLACEHOLDER
from specivo.conversations.policy import (
    EVENT_SPEAKER_MAPPED,
    EVENT_TRANSCRIPT_IMPORTED,
    EVENT_TRANSCRIPT_REDACTED,
    EVENT_TRANSCRIPT_UNVERIFIED,
    EVENT_TRANSCRIPT_VERIFIED,
    ConversationPolicy,
    ExpectedAccess,
    TranscriptOwner,
    policy_for,
    register_policy,
)
from specivo.conversations.ports import (
    Candidate,
    People,
    PersonKey,
    Principal,
    ProjectAccess,
    ProjectFact,
    ProjectFacts,
    RosterClause,
    TargetItem,
    Targets,
    mark_core_loaded,
)
from specivo.conversations.ports import register as register_ports
from specivo.conversations.services.conversation_service import (
    create,
    delete_conversation,
    forget_user_statements,
    get,
    ids_of_project,
    lock,
    lock_project,
    members,
    purge_project,
    replace_members,
)
from specivo.conversations.services.orphan_sweep import ACCESS_REPAIRED as FINDING_ACCESS_REPAIRED
from specivo.conversations.services.orphan_sweep import PROJECT_GONE as FINDING_PROJECT_GONE
from specivo.conversations.services.orphan_sweep import Finding
from specivo.conversations.services.orphan_sweep import sweep as sweep_orphans
from specivo.conversations.services.orphan_sweep import sweep_batch as sweep_orphans_batch
from specivo.conversations.services.partitions import FIXED_PARTITIONED_TABLES, KindPartitions
from specivo.conversations.services.partitions import MONTHS_AHEAD as PARTITION_MONTHS_AHEAD
from specivo.conversations.services.partitions import drop_month as drop_partition_month
from specivo.conversations.services.partitions import ensure as ensure_partitions
from specivo.conversations.services.partitions import groups as partition_groups
from specivo.conversations.services.partitions import missing_next_month as missing_partitions_next_month
from specivo.conversations.services.partitions import overview as partition_overview
from specivo.conversations.services.passage_hooks import (
    PassageLinkHooks,
    register_imported,
    register_link_hooks,
    register_reindex,
)
from specivo.conversations.services.passage_reads import (
    PassageRef,
    last_passage_ms,
    mapped_external_ids,
    passage_by_number,
    passage_homes,
    passage_times_by_number,
    passages_by_ids,
    quote_columns,
    reading_order,
    scan_texts,
    speakers_naming,
    texts_between,
)
from specivo.conversations.services.passage_revisions import RevisionReader
from specivo.conversations.services.speaker_service import (
    MappingListener,
    OnMapped,
    SeriesMemory,
    SpeakerService,
    names_of_speakers,
    register_mapping_listener,
    register_series_memory,
)
from specivo.conversations.services.transcript_redaction import can_see_redacted, has_redactions
from specivo.conversations.services.transcript_redaction import list_for_reader as redactions_for_reader
from specivo.conversations.services.transcript_review import CODE_HAS_LINKS as PASSAGE_HAS_LINKS
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import (
    PassageFilters,
    TranscriptService,
    TranscriptUpload,
    register_forced_clear_check,
    register_link_check,
    release_connection,
    transcript_has_links,
)
from specivo.conversations.services.transcript_text import (
    BadSpanError,
    BadSplitPointError,
    redaction_span,
    remap_spans,
    safe_split_point,
)

__all__ = [
    "ACCESS_MEMBERS",
    "ACCESS_PROJECT",
    "EVENT_SPEAKER_MAPPED",
    "EVENT_TRANSCRIPT_IMPORTED",
    "EVENT_TRANSCRIPT_REDACTED",
    "EVENT_TRANSCRIPT_UNVERIFIED",
    "EVENT_TRANSCRIPT_VERIFIED",
    "FINDING_ACCESS_REPAIRED",
    "FINDING_PROJECT_GONE",
    "FIXED_PARTITIONED_TABLES",
    "KIND_MEETING",
    "ORIGIN_MEETING_ROSTER",
    "PARTITION_MONTHS_AHEAD",
    "PASSAGE_HAS_LINKS",
    "REDACTED_PLACEHOLDER",
    "ROLE_MEMBER",
    "ROLE_OWNER",
    "BadSpanError",
    "BadSplitPointError",
    "Candidate",
    "Conversation",
    "ConversationPolicy",
    "ExpectedAccess",
    "Finding",
    "KindPartitions",
    "MappingListener",
    "OnMapped",
    "PassageFilters",
    "PassageLinkHooks",
    "PassageRef",
    "People",
    "PersonKey",
    "Principal",
    "ProjectAccess",
    "ProjectFact",
    "ProjectFacts",
    "RevisionReader",
    "RosterClause",
    "SeriesMemory",
    "SpeakerService",
    "TargetItem",
    "Targets",
    "TranscriptOwner",
    "TranscriptReviewService",
    "TranscriptService",
    "TranscriptUpload",
    "can_see_redacted",
    "create",
    "delete_conversation",
    "drop_partition_month",
    "ensure_partitions",
    "forget_user_statements",
    "get",
    "has_redactions",
    "ids_of_project",
    "last_passage_ms",
    "lock",
    "lock_project",
    "mapped_external_ids",
    "mark_core_loaded",
    "members",
    "missing_partitions_next_month",
    "names_of_speakers",
    "partition_groups",
    "partition_overview",
    "passage_by_number",
    "passage_homes",
    "passage_times_by_number",
    "passages_by_ids",
    "policy_for",
    "purge_project",
    "quote_columns",
    "reading_order",
    "redaction_span",
    "redactions_for_reader",
    "register_forced_clear_check",
    "register_imported",
    "register_link_check",
    "register_link_hooks",
    "register_mapping_listener",
    "register_policy",
    "register_ports",
    "register_reindex",
    "register_series_memory",
    "remap_spans",
    "release_connection",
    "replace_members",
    "safe_split_point",
    "scan_texts",
    "speakers_naming",
    "sweep_orphans",
    "sweep_orphans_batch",
    "texts_between",
    "transcript_has_links",
]
