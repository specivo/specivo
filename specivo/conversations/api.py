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
  replace import, the series memory of speakers.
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
from specivo.conversations.services.partitions import FIXED_PARTITIONED_TABLES, KindPartitions, MonthUsage, kinds_in_use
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
    passages_by_ids,
    quote_columns,
    reading_order,
    scan_texts,
    speakers_naming,
    texts_between,
)
from specivo.conversations.services.passage_revisions import RevisionReader
from specivo.conversations.services.speaker_service import SpeakerService, names_of_speakers
from specivo.conversations.services.transcript_redaction import can_see_redacted, has_redactions
from specivo.conversations.services.transcript_redaction import list_for_reader as redactions_for_reader
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import (
    PassageFilters,
    TranscriptService,
    TranscriptUpload,
    register_link_check,
    release_connection,
)
from specivo.conversations.services.transcript_text import (
    BadSpanError,
    BadSplitPointError,
    redaction_span,
    safe_split_point,
)

__all__ = [
    "partition_overview",
    "missing_partitions_next_month",
    "kinds_in_use",
    "partition_groups",
    "ensure_partitions",
    "drop_partition_month",
    "PARTITION_MONTHS_AHEAD",
    "MonthUsage",
    "KindPartitions",
    "FIXED_PARTITIONED_TABLES",
    "ACCESS_MEMBERS",
    "ACCESS_PROJECT",
    "EVENT_SPEAKER_MAPPED",
    "EVENT_TRANSCRIPT_IMPORTED",
    "EVENT_TRANSCRIPT_REDACTED",
    "EVENT_TRANSCRIPT_UNVERIFIED",
    "EVENT_TRANSCRIPT_VERIFIED",
    "KIND_MEETING",
    "ORIGIN_MEETING_ROSTER",
    "ROLE_MEMBER",
    "ROLE_OWNER",
    "BadSpanError",
    "BadSplitPointError",
    "Candidate",
    "Conversation",
    "ConversationPolicy",
    "ExpectedAccess",
    "FINDING_ACCESS_REPAIRED",
    "FINDING_PROJECT_GONE",
    "Finding",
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
    "names_of_speakers",
    "passage_by_number",
    "passages_by_ids",
    "policy_for",
    "purge_project",
    "quote_columns",
    "reading_order",
    "redactions_for_reader",
    "redaction_span",
    "register_imported",
    "register_link_check",
    "register_link_hooks",
    "register_policy",
    "register_ports",
    "register_reindex",
    "release_connection",
    "replace_members",
    "safe_split_point",
    "scan_texts",
    "speakers_naming",
    "sweep_orphans",
    "sweep_orphans_batch",
    "texts_between",
]
