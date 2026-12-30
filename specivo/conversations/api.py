"""The facade of conversations: what core code may use (with :mod:`specivo.conversations.schemas`).

Import-linter holds the boundary (``pyproject.toml``): core imports this
module and the schemas, never the package's models, services or policy
modules; the package itself never imports a core service or a core model
other than the shared base, and asks core through
:mod:`~specivo.conversations.ports`, whose implementations core registers
here (:func:`register_ports`).

- **Containers** (:mod:`~specivo.conversations.services.conversation_service`):
  create, get, lock, delete, purge a project's, keep the members.
- **Who may open one** (:mod:`~specivo.conversations.access`): the one
  visibility clause, refs, and the checks of a write.
- **Chats** (:mod:`~specivo.conversations.services.chat_service`,
  :mod:`~specivo.conversations.services.message_list`): the list, create,
  change, members, delete; messages by time or number, a page's window of
  them, and their redaction; what a chat's page says about it
  (:mod:`~specivo.conversations.services.chat_facts`).
- **Ingest**: sources and connect codes
  (:mod:`~specivo.conversations.services.source_service`,
  :mod:`~specivo.conversations.services.connect_codes`), a source's chats and
  cursors (:mod:`~specivo.conversations.services.source_chats`), batches of
  messages (:mod:`~specivo.conversations.services.ingest`) and the hooks after
  one (:func:`register_after_ingest`, :func:`register_after_change`); how many
  chats a source feeds (:mod:`~specivo.conversations.services.source_facts`).
- **The recording notice** (:mod:`~specivo.conversations.services.notice_texts`):
  its texts, the one a bot posts (:func:`notice_for_source`), and how many chats
  were told what (:mod:`~specivo.conversations.services.notice_counts`).
- **Transcripts**: import, review, redaction, speakers, history.
- **What core reads of passages** (:mod:`~specivo.conversations.services.passage_reads`):
  by number or id, the text of a range, the latest time, the people mapped,
  and the parts of the allowed cross-schema statements
  (:mod:`~specivo.conversations.cross_schema_allowlist`).
- **Excerpts** (:mod:`~specivo.conversations.services.excerpts`): the
  citable selections of a conversation (one or more parts in time order):
  make, change, read, remove, their quotes, and the reading order of the
  core rows that name them (the allowed join ``passage_link_order``).
- **Hooks** core fills in: what core keeps on excerpts goes with them
  (``register_excerpts_removed``), passage links follow edits, the link check of a
  replace import, the memory of speakers (read before matching, written on
  every hand mapping).
- **People of chats**: the speakers of a chat and mapping them
  (:mod:`~specivo.conversations.services.chat_people`), staff, client or bot
  (:func:`speaker_roles`), whose the accounts of a source are
  (:mod:`~specivo.conversations.services.chat_accounts`).
- **Requests** of clients in chats: what people do with them
  (:mod:`~specivo.conversations.services.requests`), the lists
  (:mod:`~specivo.conversations.services.request_list`), the report
  (:mod:`~specivo.conversations.services.request_report`), who is told that
  one waits too long
  (:mod:`~specivo.conversations.services.request_reminders`), and the excerpts of
  whole messages that link them to issues
  (:mod:`~specivo.conversations.services.chat_excerpts`). Suggestions about
  them (:mod:`~specivo.conversations.services.request_suggestions`), and what a
  model reads for one (:func:`suggestion_material`).
- **Chats for the link graph**: the ones a reader may open, their quotes and
  who wrote in them (:mod:`~specivo.conversations.services.graph_reads`).
- **What was said** in the chats of clients, in numbers
  (:mod:`~specivo.conversations.services.activity`).
- **Policies** of the kinds register here; core hears of a chat that is
  deleted by itself (:func:`register_deleted`).
- **Soft references**: what a core delete of a user, an API key, an agent
  session, an external participant or an issue does in ``conv``
  (:func:`forget_statements`, run by core's delete listeners).
- **Reschedules**: :func:`shift_passage_times` keeps the passages' times on
  the owner's new start.
- **The orphan sweep** (:func:`sweep_orphans`).
- **Search** (:mod:`~specivo.conversations.search`): ranked lists of what was
  said, by words and by meaning, and the rows of a page of hits. Its index
  (:mod:`~specivo.conversations.services.index`) follows every change by
  itself; :func:`remove_from_search` takes messages, a person's words or a
  month out of it, :func:`rebuild_search_index` cuts a conversation again.
- **Embeddings** of its chunks (:mod:`~specivo.conversations.services.vector_store`):
  what lacks a vector, storing them, the index of a model, forgetting one.
- **Retention** (:mod:`~specivo.conversations.services.retention`): how long
  conversations are kept, what the next run deletes, the run itself
  (:func:`apply_retention`), what core clears with a transcript
  (:func:`register_expired`), and legal holds (:func:`set_legal_hold`,
  :func:`conversations_on_hold`).
- **Erasure** of a person (:mod:`~specivo.conversations.services.erasure`,
  :mod:`~specivo.conversations.services.erasure_subject`): the request, the
  steps of its job, and who is not recorded again; what it would touch
  (:mod:`~specivo.conversations.services.erasure_findings`); the requests and accounts to pick
  from (:mod:`~specivo.conversations.services.erasure_reads`).
- **Older history** of a chat from an export file
  (:mod:`~specivo.conversations.services.history_import`): the preview, the
  import and the steps of its job.
- **Partitions** of the passage tables per kind
  (:mod:`~specivo.conversations.services.partitions`): the sibling groups
  for the registry, create ahead, drop a past month, the health check's
  missing months, the dashboard overview.
"""

from __future__ import annotations

from specivo.conversations import chat_policy  # noqa: F401  (registers the chat policy)
from specivo.conversations.access import DELETE as PERMISSION_DELETE
from specivo.conversations.access import MANAGE as PERMISSION_MANAGE
from specivo.conversations.access import (
    MODULE,
    ConversationKey,
    audit_hidden_write,
    chats_of_client,
    conversation_not_found,
    format_ref,
    may_write,
    parse_ref,
    visible_conversations_clause,
    visible_ids_of_client,
)
from specivo.conversations.access import find as find_for_reader
from specivo.conversations.access import is_visible as is_conversation_visible
from specivo.conversations.access import reader_ids as conversation_reader_ids
from specivo.conversations.access import visible_by_ids as visible_conversations
from specivo.conversations.access import visible_ids as visible_conversation_ids
from specivo.conversations.models.conversation import (
    ACCESS_MEMBERS,
    ACCESS_PROJECT,
    KIND_CHAT,
    KIND_EMAIL,
    KIND_MEETING,
    ORIGIN_MEETING_ROSTER,
    ROLE_MEMBER,
    ROLE_OWNER,
    Conversation,
)
from specivo.conversations.models.erasure import ErasureConversation, ErasureRequest
from specivo.conversations.models.excerpt import MAX_PARTS as EXCERPT_MAX_PARTS
from specivo.conversations.models.excerpt import TITLE_MAX as EXCERPT_TITLE_MAX
from specivo.conversations.models.history_import import HistoryImport
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import ERASED_PERSON, ERASED_PLACEHOLDER, REDACTED_PLACEHOLDER
from specivo.conversations.models.request import REASON_MAX as REQUEST_REASON_MAX
from specivo.conversations.models.request import Request as ChatRequest
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.conversations.models.source import MODE_BACKFILL
from specivo.conversations.models.source import Source as ChatSource
from specivo.conversations.policy import (
    EVENT_SPEAKER_MAPPED,
    EVENT_TRANSCRIPT_IMPORT_REFUSED,
    EVENT_TRANSCRIPT_IMPORTED,
    EVENT_TRANSCRIPT_REDACTED,
    EVENT_TRANSCRIPT_REDACTION_PURGED,
    EVENT_TRANSCRIPT_REDACTION_UNDONE,
    EVENT_TRANSCRIPT_UNVERIFIED,
    EVENT_TRANSCRIPT_VERIFIED,
    ConversationPolicy,
    ExpectedAccess,
    TranscriptOwner,
    policy_for,
    register_policy,
)
from specivo.conversations.ports import (
    Audience,
    Candidate,
    ClientAttendance,
    ConversationRef,
    Grant,
    Journal,
    People,
    PersonKey,
    Principal,
    ProjectAccess,
    ProjectFact,
    ProjectFacts,
    RequestRules,
    RosterClause,
    TargetItem,
    TargetRef,
    Targets,
    mark_core_loaded,
)
from specivo.conversations.ports import register as register_ports
from specivo.conversations.search import DEFAULT_WINDOW as SEARCH_DEFAULT_WINDOW
from specivo.conversations.search import Filters as SearchFilters
from specivo.conversations.search import Hit as SearchHit
from specivo.conversations.search import HitDetails as SearchHitDetails
from specivo.conversations.search import Language as SearchLanguage
from specivo.conversations.search import Limits as SearchLimits
from specivo.conversations.search import Meaning as SearchMeaning
from specivo.conversations.search import Ranked as SearchRanked
from specivo.conversations.search import Scope as SearchScope
from specivo.conversations.search import Words as SearchWords
from specivo.conversations.search import by_meaning as search_by_meaning
from specivo.conversations.search import by_words as search_by_words
from specivo.conversations.search import details as search_hit_details
from specivo.conversations.search import resolve as resolve_search
from specivo.conversations.services import activity as chat_activity
from specivo.conversations.services import (
    chat_accounts,
    chat_excerpts,
    chat_facts,
    chat_people,
    erasure,
    erasure_findings,
    erasure_reads,
    erasure_subject,
    file_messages,
    history_import,
    history_import_rows,
    index_hooks,  # noqa: F401  (registers the hooks that keep the search index)
    notice_counts,
    notice_texts,
    request_calendar,
    request_suggestions,
    retention,
    source_facts,
)
from specivo.conversations.services import graph_reads as chat_graph
from specivo.conversations.services import request_list as chat_request_list
from specivo.conversations.services import request_reminders as chat_reminders
from specivo.conversations.services import request_report as chat_request_report
from specivo.conversations.services import requests as chat_requests
from specivo.conversations.services.chat_service import ConversationFilters, ConversationService
from specivo.conversations.services.connect_codes import create as create_connect_code
from specivo.conversations.services.connect_codes import state_of as connect_code_state
from specivo.conversations.services.conversation_service import by_ids as conversations_by_ids
from specivo.conversations.services.conversation_service import (
    create,
    delete_conversation,
    get,
    ids_of_project,
    lock,
    lock_project,
    members,
    project_conversation_ids,
    project_purge_batches,
    project_purge_blocker,
    register_deleted,
    replace_members,
    shift_passage_times,
)
from specivo.conversations.services.excerpt_hooks import TRIGGER_DELETE as EXCERPTS_GONE_BY_DELETE
from specivo.conversations.services.excerpt_hooks import TRIGGER_REPLACE as EXCERPTS_GONE_BY_REPLACE
from specivo.conversations.services.excerpt_hooks import ExcerptsRemoved, register_excerpts_removed
from specivo.conversations.services.excerpt_reads import ExcerptRef, QuotePart, QuotePassage, cut_quote
from specivo.conversations.services.excerpt_reads import PartRef as ExcerptPartRef
from specivo.conversations.services.excerpt_reads import Quote as ExcerptQuote
from specivo.conversations.services.excerpt_reads import by_ids as excerpts_by_ids
from specivo.conversations.services.excerpt_reads import homes as excerpt_homes
from specivo.conversations.services.excerpt_reads import ids_covering as excerpts_covering
from specivo.conversations.services.excerpt_reads import ids_ending_on as excerpts_ending_on
from specivo.conversations.services.excerpt_reads import ids_of_passages as excerpts_of_passages
from specivo.conversations.services.excerpt_reads import of_conversation as excerpts_of_conversation
from specivo.conversations.services.excerpt_reads import order_columns as excerpt_order
from specivo.conversations.services.excerpt_reads import part_positions as excerpt_part_positions
from specivo.conversations.services.excerpt_reads import passage_numbers as excerpt_passage_numbers
from specivo.conversations.services.excerpt_reads import quotes as excerpt_quotes
from specivo.conversations.services.excerpts import PartIn as ExcerptPartIn
from specivo.conversations.services.excerpts import create as create_excerpt
from specivo.conversations.services.excerpts import create_whole_passages as create_passage_excerpts
from specivo.conversations.services.excerpts import delete_excerpts
from specivo.conversations.services.excerpts import move_to_passage as move_excerpt_to_passage
from specivo.conversations.services.excerpts import update as update_excerpt
from specivo.conversations.services.index import Messages as IndexedMessages
from specivo.conversations.services.index import Month as IndexedMonth
from specivo.conversations.services.index import SpokenBy as IndexedSpeakers
from specivo.conversations.services.index import rebuild as rebuild_search_index
from specivo.conversations.services.index import reindex_language as reindex_search_language
from specivo.conversations.services.index import remove as remove_from_search
from specivo.conversations.services.index import unindexed as unindexed_conversations
from specivo.conversations.services.ingest import ingest as ingest_events
from specivo.conversations.services.ingest import open_for_events as open_chat_for_events
from specivo.conversations.services.ingest_access import open_source as open_source_for_sender
from specivo.conversations.services.ingest_hooks import (
    AfterChange,
    AfterIngest,
    IngestedMessage,
    register_after_change,
    register_after_ingest,
)
from specivo.conversations.services.legal_hold import PERMISSION as PERMISSION_LEGAL_HOLD
from specivo.conversations.services.legal_hold import held as conversations_on_hold
from specivo.conversations.services.legal_hold import set_hold as set_legal_hold
from specivo.conversations.services.link_codes import create as create_link_code
from specivo.conversations.services.message_deletion import delete_message, hidden_numbers
from specivo.conversations.services.message_list import (
    MessageFilters,
    MessageWindow,
    WindowAsk,
    list_messages,
    read_window,
    speaker_labels,
)
from specivo.conversations.services.message_list import redact as redact_message
from specivo.conversations.services.orphan_sweep import ACCESS_REPAIRED as FINDING_ACCESS_REPAIRED
from specivo.conversations.services.orphan_sweep import PROJECT_GONE as FINDING_PROJECT_GONE
from specivo.conversations.services.orphan_sweep import Finding
from specivo.conversations.services.orphan_sweep import sweep as sweep_orphans
from specivo.conversations.services.orphan_sweep import sweep_batch as sweep_orphans_batch
from specivo.conversations.services.partitions import FIXED_PARTITIONED_TABLES, KindPartitions
from specivo.conversations.services.partitions import MONTHS_AHEAD as PARTITION_MONTHS_AHEAD
from specivo.conversations.services.partitions import batch_group as ingest_batch_group
from specivo.conversations.services.partitions import blocked_months as blocked_partition_months
from specivo.conversations.services.partitions import drop_month as drop_partition_month
from specivo.conversations.services.partitions import ensure as ensure_partitions
from specivo.conversations.services.partitions import groups as partition_groups
from specivo.conversations.services.partitions import kinds_in_use as partition_kinds_in_use
from specivo.conversations.services.partitions import missing_next_month as missing_partitions_next_month
from specivo.conversations.services.partitions import overview as partition_overview
from specivo.conversations.services.passage_hooks import (
    PassageLinkHooks,
    Written,
    register_imported,
    register_link_hooks,
    register_purged,
    register_reindex,
)
from specivo.conversations.services.passage_reads import (
    PassageRef,
    chat_speakers_naming,
    conversations_spoken_in,
    last_passage_ms,
    mapped_external_ids,
    passage_by_number,
    passage_homes,
    passage_times_by_number,
    passages_by_ids,
    passages_by_numbers,
    scan_texts,
    speakers_naming,
    texts_between,
    user_speaker_counts,
)
from specivo.conversations.services.passage_revisions import RevisionReader, transcript_changed_at
from specivo.conversations.services.redaction_undo import can_undo as can_undo_redaction
from specivo.conversations.services.request_suggestion_reads import Material as SuggestionMaterial
from specivo.conversations.services.request_suggestion_reads import material as suggestion_material
from specivo.conversations.services.request_suggestion_reads import request_vector
from specivo.conversations.services.request_suggestions import Proposed as SuggestedRequest
from specivo.conversations.services.retention import MonthPlan
from specivo.conversations.services.retention_run import Failure as RetentionFailure
from specivo.conversations.services.retention_run import Result as RetentionResult
from specivo.conversations.services.retention_run import apply as apply_retention
from specivo.conversations.services.retention_run import register_expired
from specivo.conversations.services.soft_references import AGENT_SESSION as REF_AGENT_SESSION
from specivo.conversations.services.soft_references import API_KEY as REF_API_KEY
from specivo.conversations.services.soft_references import EXTERNAL_PARTICIPANT as REF_EXTERNAL_PARTICIPANT
from specivo.conversations.services.soft_references import ISSUE as REF_ISSUE
from specivo.conversations.services.soft_references import USER as REF_USER
from specivo.conversations.services.soft_references import forget_statements
from specivo.conversations.services.source_chats import list_chats as list_source_chats
from specivo.conversations.services.source_chats import notice_for_source, read_cursor, store_cursor
from specivo.conversations.services.source_chats import upsert_chat as upsert_source_chat
from specivo.conversations.services.source_service import SourceService
from specivo.conversations.services.speaker_memory import register_memory
from specivo.conversations.services.speaker_names import names_of_speakers
from specivo.conversations.services.speaker_roles import speaker_roles
from specivo.conversations.services.speaker_service import (
    MappingListener,
    OnMapped,
    SpeakerService,
    register_mapping_listener,
)
from specivo.conversations.services.transcript_redaction import (
    can_see_redacted,
    has_purged_redactions,
    has_redactions,
    redacted_numbers,
    withholds_recording,
)
from specivo.conversations.services.transcript_redaction import lineage_of as passage_lineage
from specivo.conversations.services.transcript_redaction import list_for_reader as redactions_for_reader
from specivo.conversations.services.transcript_review import CODE_HAS_LINKS as PASSAGE_HAS_LINKS
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import (
    CODE_PURGED_REDACTIONS,
    CODE_REDACTIONS_FORBIDDEN,
    PassageFilters,
    TranscriptService,
    TranscriptUpload,
    register_forced_clear_check,
    register_link_check,
    release_connection,
    transcript_has_links,
)
from specivo.conversations.services.transcript_service import (
    refuse_purged as refuse_purged_import,
)
from specivo.conversations.services.transcript_text import (
    BadSpanError,
    BadSplitPointError,
    redaction_span,
    remap_spans,
    safe_split_point,
)
from specivo.conversations.services.vector_store import TABLE as EMBEDDINGS_TABLE
from specivo.conversations.services.vector_store import ChunkKey
from specivo.conversations.services.vector_store import analyze as analyze_search_tables
from specivo.conversations.services.vector_store import count_lacking as count_chunks_to_embed
from specivo.conversations.services.vector_store import ensure_index as ensure_vector_index
from specivo.conversations.services.vector_store import forget_model as forget_embedding_model
from specivo.conversations.services.vector_store import lacking as chunks_to_embed
from specivo.conversations.services.vector_store import lacking_after as next_chunks_to_embed
from specivo.conversations.services.vector_store import store as store_embeddings
from specivo.conversations.transcripts import parse_speech_transcript
from specivo.conversations.transcripts.text import normalize as clean_name

__all__ = [
    "ChatIdentity",
    "ERASED_PERSON",
    "ErasureConversation",
    "ErasureRequest",
    "ERASED_PLACEHOLDER",
    "erasure",
    "erasure_findings",
    "erasure_reads",
    "erasure_subject",
    "notice_counts",
    "source_facts",
    "conversations_on_hold",
    "HistoryImport",
    "history_import",
    "history_import_rows",
    "ClientAttendance",
    "EMBEDDINGS_TABLE",
    "SEARCH_DEFAULT_WINDOW",
    "ChunkKey",
    "IndexedMessages",
    "IndexedMonth",
    "IndexedSpeakers",
    "SearchFilters",
    "SearchHit",
    "SearchHitDetails",
    "SearchLanguage",
    "SearchLimits",
    "SearchMeaning",
    "SearchRanked",
    "SearchScope",
    "SearchWords",
    "chunks_to_embed",
    "count_chunks_to_embed",
    "ensure_vector_index",
    "analyze_search_tables",
    "forget_embedding_model",
    "next_chunks_to_embed",
    "rebuild_search_index",
    "reindex_search_language",
    "remove_from_search",
    "resolve_search",
    "search_by_meaning",
    "search_by_words",
    "search_hit_details",
    "store_embeddings",
    "unindexed_conversations",
    "chat_reminders",
    "request_calendar",
    "conversations_by_ids",
    "visible_conversations",
    "ACCESS_MEMBERS",
    "ACCESS_PROJECT",
    "EVENT_SPEAKER_MAPPED",
    "CODE_PURGED_REDACTIONS",
    "CODE_REDACTIONS_FORBIDDEN",
    "EVENT_TRANSCRIPT_IMPORT_REFUSED",
    "EVENT_TRANSCRIPT_IMPORTED",
    "EVENT_TRANSCRIPT_REDACTED",
    "EVENT_TRANSCRIPT_REDACTION_PURGED",
    "EVENT_TRANSCRIPT_REDACTION_UNDONE",
    "EVENT_TRANSCRIPT_UNVERIFIED",
    "EVENT_TRANSCRIPT_VERIFIED",
    "FINDING_ACCESS_REPAIRED",
    "FINDING_PROJECT_GONE",
    "FIXED_PARTITIONED_TABLES",
    "KIND_CHAT",
    "KIND_EMAIL",
    "KIND_MEETING",
    "MODULE",
    "MonthPlan",
    "RetentionFailure",
    "RetentionResult",
    "may_write",
    "apply_retention",
    "register_expired",
    "retention",
    "set_legal_hold",
    "PERMISSION_DELETE",
    "PERMISSION_LEGAL_HOLD",
    "PERMISSION_MANAGE",
    "AfterChange",
    "AfterIngest",
    "Audience",
    "IngestedMessage",
    "MODE_BACKFILL",
    "ChatSource",
    "SourceService",
    "connect_code_state",
    "create_connect_code",
    "ingest_batch_group",
    "ingest_events",
    "list_source_chats",
    "open_chat_for_events",
    "open_source_for_sender",
    "read_cursor",
    "register_after_change",
    "register_after_ingest",
    "store_cursor",
    "upsert_source_chat",
    "ConversationFilters",
    "ConversationKey",
    "ConversationRef",
    "ConversationService",
    "Grant",
    "Journal",
    "MessageFilters",
    "MessageWindow",
    "WindowAsk",
    "read_window",
    "audit_hidden_write",
    "conversation_not_found",
    "conversation_reader_ids",
    "find_for_reader",
    "format_ref",
    "is_conversation_visible",
    "delete_message",
    "hidden_numbers",
    "list_messages",
    "parse_ref",
    "redact_message",
    "visible_conversation_ids",
    "visible_conversations_clause",
    "visible_ids_of_client",
    "chats_of_client",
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
    "SpeakerService",
    "TargetItem",
    "Targets",
    "TranscriptOwner",
    "TranscriptReviewService",
    "TranscriptService",
    "TranscriptUpload",
    "can_see_redacted",
    "can_undo_redaction",
    "conversations_spoken_in",
    "create",
    "delete_conversation",
    "blocked_partition_months",
    "drop_partition_month",
    "ensure_partitions",
    "forget_statements",
    "REF_AGENT_SESSION",
    "REF_API_KEY",
    "REF_EXTERNAL_PARTICIPANT",
    "REF_ISSUE",
    "REF_USER",
    "get",
    "has_purged_redactions",
    "has_redactions",
    "withholds_recording",
    "ids_of_project",
    "last_passage_ms",
    "lock",
    "lock_project",
    "mapped_external_ids",
    "mark_core_loaded",
    "members",
    "missing_partitions_next_month",
    "names_of_speakers",
    "parse_speech_transcript",
    "partition_groups",
    "partition_kinds_in_use",
    "partition_overview",
    "passage_by_number",
    "passage_homes",
    "passage_lineage",
    "passage_times_by_number",
    "passages_by_ids",
    "passages_by_numbers",
    "policy_for",
    "project_conversation_ids",
    "project_purge_blocker",
    "project_purge_batches",
    "redaction_span",
    "redacted_numbers",
    "refuse_purged_import",
    "redactions_for_reader",
    "register_forced_clear_check",
    "register_imported",
    "register_purged",
    "register_link_check",
    "register_link_hooks",
    "register_mapping_listener",
    "register_policy",
    "register_ports",
    "register_reindex",
    "Written",
    "register_memory",
    "speaker_labels",
    "speaker_roles",
    "chat_accounts",
    "chat_activity",
    "clean_name",
    "notice_for_source",
    "notice_texts",
    "chat_excerpts",
    "chat_facts",
    "file_messages",
    "chat_graph",
    "chat_people",
    "chat_request_list",
    "chat_request_report",
    "chat_requests",
    "ChatRequest",
    "RequestSuggestion",
    "SuggestedRequest",
    "SuggestionMaterial",
    "request_suggestions",
    "request_vector",
    "suggestion_material",
    "RequestRules",
    "TargetRef",
    "register_deleted",
    "chat_speakers_naming",
    "create_link_code",
    "remap_spans",
    "release_connection",
    "replace_members",
    "shift_passage_times",
    "safe_split_point",
    "scan_texts",
    "speakers_naming",
    "sweep_orphans",
    "sweep_orphans_batch",
    "texts_between",
    "transcript_changed_at",
    "transcript_has_links",
    "user_speaker_counts",
    "EXCERPT_MAX_PARTS",
    "REQUEST_REASON_MAX",
    "EXCERPT_TITLE_MAX",
    "EXCERPTS_GONE_BY_DELETE",
    "EXCERPTS_GONE_BY_REPLACE",
    "ExcerptPartIn",
    "ExcerptPartRef",
    "ExcerptQuote",
    "ExcerptRef",
    "ExcerptsRemoved",
    "QuotePart",
    "QuotePassage",
    "create_excerpt",
    "create_passage_excerpts",
    "cut_quote",
    "delete_excerpts",
    "excerpt_homes",
    "excerpt_order",
    "excerpt_part_positions",
    "excerpt_passage_numbers",
    "excerpt_quotes",
    "excerpts_by_ids",
    "excerpts_covering",
    "excerpts_ending_on",
    "excerpts_of_conversation",
    "excerpts_of_passages",
    "move_excerpt_to_passage",
    "register_excerpts_removed",
    "update_excerpt",
]
