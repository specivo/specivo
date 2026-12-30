"""Centralized security audit logging service.

Async code writes events with :meth:`SecurityAuditService.log_event`. Code
that cannot await (the SSO event functions, the session revocation primitive)
calls :func:`record_event`, which appends the event to the audit buffer of
the current request: :class:`specivo.core.audit_batch.AuditBatchMiddleware`
binds that buffer (:func:`bind_audit_context`) and flushes it after the
response. Outside a request, :func:`audit_scope` binds a buffer and writes it
through a DB session.

The log holds security and administrative events and everything agents do;
people's ordinary edits live in issue and wiki history instead. What an
event's ``details`` may hold is set out in ADR-0004 §18: ids, keys, slugs,
enum values, counts, account logins, group names and capped search text,
never tokens, secrets, password material, body text or claim sets.

Client-sent values are cut to their columns by :func:`_bounded` on every
write path, so an oversized ``X-Request-ID`` or ``User-Agent`` loses no event.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from fastapi import Request
from sqlalchemy import ColumnElement, Text, and_, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.client_ip import get_client_ip
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.audit_log_paging import AuditPage, capped_page, page_statement

if TYPE_CHECKING:
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.services.audit_throttle import HeldEvent

logger = logging.getLogger(__name__)


class AuditEvent(StrEnum):
    """All valid audit event types stored in SecurityAuditLog.event_type."""

    LOGIN_SUCCESS = "login_success"
    LOGIN_FAILURE = "login_failure"
    SEARCH_QUERY = "search_query"
    MEMBER_CHANGE = "member_change"
    GROUP_CHANGE = "group_change"
    # A role was created, edited or deleted in Administration -> Roles.
    ROLE_CREATED = "role_created"
    ROLE_UPDATED = "role_updated"
    ROLE_DELETED = "role_deleted"
    ACCESS_GRANTED = "access_granted"
    ACCESS_DENIED = "access_denied"
    AUTH_FAILURE = "auth_failure"
    RESOURCE_ACCESS = "resource_access"
    ATTACHMENT_UPLOADED = "attachment_uploaded"
    ATTACHMENT_DELETED = "attachment_deleted"
    ATTACHMENT_UPDATED = "attachment_description_updated"
    PROJECT_KEY_RENAMED = "project_key_renamed"
    PROJECT_DELETE_STARTED = "project_delete_started"
    PROJECT_DELETED = "project_deleted"
    # A connected repository moved to another forge: new hook URL, new secret.
    REPOSITORY_PROVIDER_CHANGED = "repository_provider_changed"
    # Issue mirroring of a connected repository turned on or off (with the waiting deliveries dropped),
    # or its settings changed while on.
    ISSUE_MIRROR_ENABLED = "issue_mirror_enabled"
    ISSUE_MIRROR_DISABLED = "issue_mirror_disabled"
    ISSUE_MIRROR_SETTINGS_CHANGED = "issue_mirror_settings_changed"
    # The key for replaying open issues was made (``replaced``: another one stopped working) or removed; never the key.
    ISSUE_REPLAY_KEY_CREATED = "issue_replay_key_created"
    ISSUE_REPLAY_KEY_REMOVED = "issue_replay_key_removed"
    # A commit or pull request detached from an issue, or moved to another one, by a person.
    DEVELOPMENT_LINK_DETACHED = "development_link_detached"
    DEVELOPMENT_LINK_MOVED = "development_link_moved"
    ISSUE_CREATED = "issue_created"
    ISSUE_UPDATED = "issue_updated"
    ISSUE_READ = "issue_read"
    ISSUE_LISTED = "issue_listed"
    WIKI_READ = "wiki_read"
    WIKI_UPDATED = "wiki_updated"
    WIKI_LISTED = "wiki_listed"
    COMMENT_ADDED = "comment_added"
    PROJECTS_LISTED = "projects_listed"
    WIKI_CREATED = "wiki_created"
    WIKI_DELETED = "wiki_deleted"
    WIKI_RESTORED = "wiki_restored"
    MEMBERS_LISTED = "members_listed"
    LOOKUPS_READ = "lookups_read"
    # Refs checked for whether the caller may still open them (``resolve_refs``).
    REFS_RESOLVED = "refs_resolved"
    TIME_LOGGED = "time_logged"
    TIMER_STARTED = "timer_started"
    TIMER_DISCARDED = "timer_discarded"
    # An MCP client recorded its own session id, its parent's or its working
    # issue on its agent session (details: ``external_session_id``,
    # ``parent_external_session_id``, ``issue`` as a key only).
    AGENT_SESSION_LINKED = "agent_session_linked"
    # An MCP client marked its own notifications read or done (details: ``op``,
    # ``ids``, ``issue_ref`` or ``project_key``, and ``updated``, the rows changed).
    NOTIFICATIONS_UPDATED = "notifications_updated"
    VERSIONS_LISTED = "versions_listed"
    VERSION_CREATED = "version_created"
    VERSION_UPDATED = "version_updated"
    VERSION_DELETED = "version_deleted"
    # A sprint was started or completed. Details hold the sprint's name and
    # issue counts (and, on completion, where unfinished issues went); never
    # issue subjects.
    SPRINT_CREATED = "sprint_created"
    SPRINT_UPDATED = "sprint_updated"
    SPRINT_STARTED = "sprint_started"
    SPRINT_COMPLETED = "sprint_completed"
    # A scheduling cascade was applied (``SchedulingService.apply``): ``mode``, ``moved`` (the
    # count), ``requested`` (issue ids), and ``on_behalf_of`` (a person's id) or ``autonomous``
    # for an agent; never issue subjects.
    SCHEDULE_APPLIED = "schedule_applied"
    # A meeting was created, changed or deleted. Details hold its ``number``, ``visibility``,
    # the names of the ``changed`` fields and, through a key, ``on_behalf_of`` (a person's id)
    # or ``autonomous``; never its title or any text of it.
    # A decision of the decision log was recorded, changed, superseded or deleted. Details hold its
    # ``number``, the ``changed`` field names (``links`` for a link added or removed, with ``link_type``
    # and ``target`` as ``issue:<id>`` / ``wiki_page:<id>``), ``by`` (the superseding number),
    # ``source`` (``api``, ``mcp`` or ``web``) and, through a key, ``on_behalf_of`` or ``autonomous``;
    # never its title, statement or a decider's name.
    DECISION_CREATED = "decision_created"
    DECISION_UPDATED = "decision_updated"
    DECISION_SUPERSEDED = "decision_superseded"
    DECISION_DELETED = "decision_deleted"
    # A glossary concept was created, changed (fields or aliases), archived or restored (``archived``
    # true/false), merged into another (``into``, the concept that remains) or promoted from an extracted
    # one. Details hold the concept id, the ``changed`` field names, ``source`` (``api``, ``mcp`` or ``web``)
    # and, through a key, ``agent_session`` and ``on_behalf_of`` or ``autonomous``; never a name or alias.
    GLOSSARY_CONCEPT_CREATED = "glossary_concept_created"
    GLOSSARY_CONCEPT_UPDATED = "glossary_concept_updated"
    GLOSSARY_CONCEPT_ARCHIVED = "glossary_concept_archived"
    GLOSSARY_CONCEPT_MERGED = "glossary_concept_merged"
    GLOSSARY_CONCEPT_PROMOTED = "glossary_concept_promoted"
    MEETING_CREATED = "meeting_created"
    MEETING_UPDATED = "meeting_updated"
    MEETING_DELETED = "meeting_deleted"
    # A meeting series was created, changed or deleted. Details hold the ``series_id``,
    # ``visibility``, the names of the ``changed`` fields and, through a key, ``on_behalf_of`` or
    # ``autonomous``; never its name, title or any text of it.
    MEETING_SERIES_CREATED = "meeting_series_created"
    MEETING_SERIES_UPDATED = "meeting_series_updated"
    MEETING_SERIES_DELETED = "meeting_series_deleted"
    MEETING_TRANSCRIPT_IMPORTED = "meeting_transcript_imported"
    # A transcript import into a meeting with redactions refused because the principal may not undo a
    # redaction (only an instance administrator in a browser may; ``transcript_redactions_forbidden``):
    # ``number``, ``code``, ``mode``, the flags sent (``force_links``, ``force_redactions``), ``api_key_id``
    # and ``on_behalf_of`` / ``autonomous``; never the file, its name or any text. Throttled per actor,
    # key, meeting and code (``audit_throttle``).
    MEETING_TRANSCRIPT_IMPORT_REFUSED = "meeting_transcript_import_refused"
    MEETING_SPEAKER_MAPPED = "meeting_speaker_mapped"
    # A transcript was marked verified, or stopped being so (``reason``: ``request`` or ``edited``).
    MEETING_TRANSCRIPT_VERIFIED = "meeting_transcript_verified"
    MEETING_TRANSCRIPT_UNVERIFIED = "meeting_transcript_unverified"
    # Transcript text was redacted: ``number``, ``passage_number``, ``revision_id`` (the ``redact`` row),
    # ``redaction_id``, ``whole`` / ``history_only`` and ``hidden_revisions`` (a count); never the text.
    MEETING_TRANSCRIPT_REDACTED = "meeting_transcript_redacted"
    # A redaction's hidden text was deleted for good by a signed-in administrator: ``number``,
    # ``passage_number``, ``redaction_id``, ``revision_id`` (the ``redact`` row) and ``purged_revisions``
    # (a count of history rows whose kept originals were emptied); never the text, an offset or a length.
    MEETING_TRANSCRIPT_REDACTION_PURGED = "meeting_transcript_redaction_purged"
    # A redaction was undone by a signed-in instance administrator: ``number``, ``passage_number``,
    # ``redaction_id``, ``revision_id`` (the ``redact`` row), ``unredact_revision_id``, the counts
    # ``restored_revisions`` and ``kept_revisions``, ``span_placed`` and ``unplaced`` (where unplaced words
    # went); never the text, an offset or a length.
    MEETING_TRANSCRIPT_REDACTION_UNDONE = "meeting_transcript_redaction_undone"
    # A chat was created, changed or deleted: ``kind``, ``number``, ``access``, ``status``, the names of
    # the ``changed`` fields and, through a key, the key, its agent session and ``on_behalf_of`` or
    # ``autonomous``; never its title.
    CONVERSATION_CONNECTED = "conversation_connected"
    CONVERSATION_UPDATED = "conversation_updated"
    CONVERSATION_DELETED = "conversation_deleted"
    # A legal hold was set on a chat or a meeting's conversation, or cleared: ``kind`` and ``number``.
    CONVERSATION_LEGAL_HOLD_SET = "conversation_legal_hold_set"
    CONVERSATION_LEGAL_HOLD_CLEARED = "conversation_legal_hold_cleared"
    # The members of a chat changed: the user ids ``added``, ``removed`` and ``role_changed``, and the
    # ``origin`` of the added ones; never a name.
    CONVERSATION_MEMBERS_CHANGED = "conversation_members_changed"
    # A speaker of a chat was mapped by hand: ``number``, ``speaker_id``, ``target`` (``user``, ``external``
    # or ``none``), ``target_id`` and ``mapped_by``; never a name or the account's id at the source.
    CONVERSATION_SPEAKER_MAPPED = "conversation_speaker_mapped"
    # A client was made, changed (also brought back or linked to projects) or archived: project ids and the
    # names of the ``changed`` fields, and ``home_project_id`` when it is new; never its name or notes.
    CLIENT_CREATED = "client_created"
    CLIENT_UPDATED = "client_updated"
    CLIENT_ARCHIVED = "client_archived"
    # An account of a source was verified to be a user's, or stopped being so: the source, ``identity_id``,
    # ``user_id`` and ``by`` (``code``, ``user`` or ``administrator``); never a name, a code or the
    # account's id at the source.
    CHAT_ACCOUNT_LINKED = "chat_account_linked"
    CHAT_ACCOUNT_UNLINKED = "chat_account_unlinked"
    # A bot service asked whose a link code is, before linking: ``user_id``; never a name, the code or the
    # account's id at the source.
    CHAT_LINK_CODE_CHECKED = "chat_link_code_checked"
    # Whether an account of a chat source is recorded changed: ``identity_id``, ``do_not_record`` and ``by``
    # (``user``: the person told the bot, or ``administrator``); never the account's id at the source.
    CHAT_ACCOUNT_DO_NOT_RECORD_CHANGED = "chat_account_do_not_record_changed"
    # An administrator confirmed the erasure of a person's data, and it ended (``status``: ``done`` or
    # ``failed``, with ``error``): how many accounts, the ids of external participants, ``block`` and counts;
    # never a name, an account's id or text.
    CONVERSATION_ERASURE_REQUESTED = "conversation_erasure_requested"
    # An administrator asked what an erasure would change, which names the person to them: as the other two.
    CONVERSATION_ERASURE_PREVIEWED = "conversation_erasure_previewed"
    CONVERSATION_ERASURE_COMPLETED = "conversation_erasure_completed"
    # A chat message was redacted: as ``meeting_transcript_redacted``; never the text, an offset or a length.
    CONVERSATION_PASSAGE_REDACTED = "conversation_passage_redacted"
    # Chat messages were deleted, by a person here (``origin`` ``person``) or in the chat (``source``, with
    # ``source_id``): ``numbers``, and ``mode``: ``purge`` (the text is gone) or ``hide``; never the text.
    CONVERSATION_PASSAGE_DELETED = "conversation_passage_deleted"
    # A request of a client in a chat was dismissed, opened again, or got an issue made from it: ``request_id``,
    # and ``issue_id``; never the reason or a message.
    CONVERSATION_REQUEST_DISMISSED = "conversation_request_dismissed"
    CONVERSATION_REQUEST_REOPENED = "conversation_request_reopened"
    CONVERSATION_REQUEST_ISSUE_CREATED = "conversation_request_issue_created"
    # Somebody had the latest messages of a chat sent to the project's AI provider for suggestions.
    CONVERSATION_REQUEST_SUGGESTIONS_ASKED = "conversation_request_suggestions_asked"
    # A suggestion of an agent or the project's model about requests was accepted or rejected: ``suggestion_id``,
    # ``suggestion`` (its kind), ``decision`` and ``request_id``; never a message.
    CONVERSATION_REQUEST_SUGGESTION_DECIDED = "conversation_request_suggestion_decided"
    # People were told that requests of a chat wait too long, by a task (``autonomous``): ``requests``, the new
    # level of each by its id, and how many people were ``notified``; not who.
    CONVERSATION_REQUEST_REMINDED = "conversation_request_reminded"
    # A source edited messages with hidden text, and the edits were not taken: ``source_id`` and
    # ``numbers``. At most one row a minute for the same messages.
    CONVERSATION_EDIT_SUPPRESSED = "conversation_edit_suppressed"
    # An administrator set up a source of chats, changed or paused it: ``kind``, ``status``,
    # ``service_account_id`` and the names of the ``changed`` fields; never its name.
    CONVERSATION_SOURCE_CREATED = "conversation_source_created"
    CONVERSATION_SOURCE_UPDATED = "conversation_source_updated"
    CONVERSATION_SOURCE_PAUSED = "conversation_source_paused"
    # Somebody made a code that connects a chat to the project: ``connect_code_id`` and ``access``; never the code.
    CONVERSATION_CONNECT_CODE_CREATED = "conversation_connect_code_created"
    # A bot service sent messages: ``source_id``, ``number``, ``mode``, how this call's events ended, and
    # ``totals``, the same counts since the chat was connected. At most one row a minute per source and
    # chat (``suppressed``: the calls left out before it), so two rows' totals tell what came between.
    CONVERSATION_INGESTED = "conversation_ingested"
    # An import of a chat's older history from an export file ended: ``import_id``, ``state`` (``done``, ``failed``
    # or ``cancelled``), ``error`` (a code), ``counts`` and the range of the file (``first_at``, ``last_at``).
    CONVERSATION_HISTORY_IMPORTED = "conversation_history_imported"
    # A call for a source was refused: ``source_id``, ``code`` (why) and, when it named a known chat, its
    # ``number``. Throttled alike.
    CONVERSATION_INGEST_REFUSED = "conversation_ingest_refused"
    # The recording notice changed: ``language`` and ``version`` of a new text, or the names of the changed
    # ``settings`` (the texts that use them get rows of their own); never the text or a value.
    CONVERSATION_NOTICE_CHANGED = "conversation_notice_changed"
    # A bot service reported the notice it posted in a chat, or that it is pinned now or no longer:
    # ``source_id``, ``number``, ``language``, ``version``, ``pinned``, ``posted_at``, ``first_notice_at`` and
    # ``reported`` (language, version and time of each notice new to the chat). A change of ``pinned`` alone
    # is throttled.
    CONVERSATION_NOTICE_POSTED = "conversation_notice_posted"
    # A passage delete or a transcript replace removed held passage links whose target is dead (a wiki
    # page in the trash, an item of a project whose module is off), which nobody could unlink: the
    # meeting's ``number`` and ``conversation_id``, ``trigger`` (``delete`` or ``replace``), ``links``
    # (each link's ``id``, the target's ``kind``, ``target_id`` and ``project_id``; at most 200 a row,
    # more rows for more) and ``on_behalf_of`` / ``autonomous``. Never in the passage revision: meeting
    # readers see that, and it would tell them hidden targets exist.
    MEETING_PASSAGE_LINKS_DROPPED = "meeting_passage_links_dropped"
    # The issue-key rule linked passages to issues of other projects than the meeting's, on the rights of
    # the person or agent whose import or edit queued the run (the row's user): the meeting's ``number``
    # and ``conversation_id``, ``links`` (each link's ``id``, ``issue_id`` and ``project_id``; at most 200
    # a row) and ``on_behalf_of`` / ``autonomous``. Keys it could not link are never named.
    MEETING_PASSAGE_RULE_LINKS_ADDED = "meeting_passage_rule_links_added"
    # A meeting proposal was accepted or rejected: the meeting's ``number``, ``proposal_id``, ``kind``,
    # ``decision`` (``accepted`` or ``rejected``), the proposal's ``origin``, for an accept ``edited`` and
    # the id of what it made (``decision_id``, ``issue_id``, ``action_item_id``, ``passage_link_id``), the
    # deciding ``api_key_id`` and ``on_behalf_of`` / ``autonomous``; never the proposed text.
    MEETING_PROPOSAL_DECIDED = "meeting_proposal_decided"
    # A meeting's recording was uploaded (``replaced``), deleted by hand, or deleted by the
    # project's retention (``retention_days``, no user). ``number``, ``content_type``,
    # ``filesize`` and ``on_behalf_of`` / ``autonomous``; never the file name.
    MEETING_MEDIA_UPLOADED = "meeting_media_uploaded"
    MEETING_MEDIA_DELETED = "meeting_media_deleted"
    MEETING_MEDIA_EXPIRED = "meeting_media_expired"
    MEETING_MEDIA_REJECTED = "meeting_media_rejected"
    # A meeting's recording was played (once per caller, recording, address and hour; throttled) or
    # downloaded (once per download: the request answered with the file's first byte; other ranges of the
    # download route once an hour with ``partial``; repeats counted). ``number``, ``attachment_id``,
    # ``api_key_id`` and ``on_behalf_of`` / ``autonomous``; never the file name.
    MEETING_MEDIA_PLAYED = "meeting_media_played"
    MEETING_MEDIA_DOWNLOADED = "meeting_media_downloaded"
    # An administrator (or the command line: no user, ``cli``) asked to probe recordings again whose
    # metadata probe ended for good (``meeting_media_reprobe``): ``scope`` (``all`` or ``meeting``),
    # ``count`` (reset to pending), ``queued`` (queued at once; the sweep takes the rest), and for one
    # meeting ``meeting_id`` and ``number``.
    MEETING_MEDIA_REPROBE_REQUESTED = "meeting_media_reprobe_requested"
    # A recording kept download only (its probe crashed ffprobe and it was probed again, or it has the bytes
    # of one that did) probed fine, so it plays inline again (no user: the media worker's verdict):
    # ``number``, ``attachment_id``.
    MEETING_MEDIA_DOWNLOAD_ONLY_LIFTED = "meeting_media_download_only_lifted"
    # An uploaded recording has the bytes (``content_hash``) of a recording anywhere on the instance whose
    # probe crashed ffprobe or that is kept download only, so it is kept download only from the start: the
    # uploader, ``number``, ``attachment_id``, ``matched_meeting_id`` and ``matched_attachment_id`` (the match
    # may be another project's: this log is for instance administrators only).
    MEETING_MEDIA_DOWNLOAD_ONLY_INHERITED = "meeting_media_download_only_inherited"
    RECURRING_PATTERNS_LISTED = "recurring_patterns_listed"
    RECURRING_PATTERN_CREATED = "recurring_pattern_created"
    RECURRING_PATTERN_UPDATED = "recurring_pattern_updated"
    RECURRING_PATTERN_DELETED = "recurring_pattern_deleted"
    RECURRENCE_OCCURRENCE_SKIPPED = "recurrence_occurrence_skipped"
    RECURRENCE_OCCURRENCES_LISTED = "recurrence_occurrences_listed"
    METADATA_SCHEMA_CREATED = "metadata_schema_created"
    METADATA_SCHEMA_UPDATED = "metadata_schema_updated"
    METADATA_SCHEMA_DELETED = "metadata_schema_deleted"
    TAGS_LISTED = "tags_listed"
    TAG_CREATED = "tag_created"
    TAG_UPDATED = "tag_updated"
    TAG_DELETED = "tag_deleted"
    TAG_ADDED = "tag_added"
    TAG_REMOVED = "tag_removed"
    RELATION_LISTED = "relation_listed"
    RELATION_ADDED = "relation_added"
    RELATION_REMOVED = "relation_removed"
    LINK_SUGGESTION_ACCEPTED = "link_suggestion_accepted"
    LINK_SUGGESTION_DISMISSED = "link_suggestion_dismissed"
    # A typed link (documents, implements, ...) added or removed by hand (details: edge, ref, other_ref,
    # link_type, source = web, api or mcp, the key and person).
    TYPED_LINK_ADDED = "typed_link_added"
    TYPED_LINK_REMOVED = "typed_link_removed"
    # A rule's or model's link confirmed or rejected (details: edge, the new confirmation, the key and person).
    LINK_CONFIRMED = "link_confirmed"
    LINK_REJECTED = "link_rejected"
    # A project's ``ai_agent_confirm`` switched (details: ``project_key``, ``old``, ``new``).
    PROJECT_AGENT_CONFIRM_CHANGED = "project_agent_confirm_changed"
    # A project's ``graph_people_edges`` changed (details: ``project_key``, ``old``, ``new``).
    PROJECT_PEOPLE_EDGES_CHANGED = "project_people_edges_changed"
    CROSS_PROJECT_SUGGESTIONS_CHANGED = "cross_project_suggestions_changed"
    # A project's ``search_impressions`` choice changed (details: ``project_key``, ``old``, ``new``, ``effective``).
    PROJECT_SEARCH_IMPRESSIONS_CHANGED = "project_search_impressions_changed"
    PROJECT_REPLY_BY_EMAIL_CHANGED = "project_reply_by_email_changed"
    # A project's ``conversation_retention_days`` changed (details: ``project_key``, ``old``, ``new``; null
    # follows the instance).
    PROJECT_CONVERSATION_RETENTION_CHANGED = "project_conversation_retention_changed"
    # A project's ``conversation_suggestions_auto`` switched (details: ``project_key``, ``old``, ``new``).
    PROJECT_CONVERSATION_SUGGESTIONS_CHANGED = "project_conversation_suggestions_changed"
    PASSWORD_RESET_REQUESTED = "password_reset_requested"  # noqa: S105
    PASSWORD_RESET_COMPLETED = "password_reset_completed"  # noqa: S105
    PASSWORD_RESET_FAILED = "password_reset_failed"  # noqa: S105
    PASSWORD_CHANGED = "password_changed"  # noqa: S105
    PASSWORD_CHANGE_FAILED = "password_change_failed"  # noqa: S105
    PASSWORD_HASH_UPGRADED = "password_hash_upgraded"  # noqa: S105
    # Self-service email change: requested (details: the new address and
    # whether another account uses it), refused (``reason``), and done, by the
    # person or by an administrator (old and new address, ``by``).
    EMAIL_CHANGE_REQUESTED = "email_change_requested"
    EMAIL_CHANGE_FAILED = "email_change_failed"
    EMAIL_CHANGED = "email_changed"
    MAIL_REPLY_ADDRESSES_REVOKED = "mail_reply_addresses_revoked"
    MAIL_REPLY_ACCEPTED = "mail_reply_accepted"
    MAIL_REPLY_REJECTED = "mail_reply_rejected"
    PROJECT_ANONYMOUS_PERMISSIONS_CHANGED = "project_anonymous_permissions_changed"
    ANONYMOUS_ACCESS_SWITCH_CHANGED = "anonymous_access_switch_changed"
    # Single sign-on. Details hold the provider slug, the issuer, the hashed
    # subject (``sub_hash``), ids and counts; never tokens, codes or secrets.
    SSO_LOGIN_SUCCESS = "sso_login_success"
    SSO_LOGIN_FAILURE = "sso_login_failure"
    SSO_USER_PROVISIONED = "sso_user_provisioned"
    SSO_ACCOUNT_LINKED = "sso_account_linked"
    SSO_ACCOUNT_UNLINKED = "sso_account_unlinked"
    SSO_ROLES_SYNCED = "sso_roles_synced"
    SSO_GROUPS_OVERAGE = "sso_groups_overage"
    SSO_LOGOUT = "sso_logout"
    SSO_BACKCHANNEL_LOGOUT = "sso_backchannel_logout"
    # The IdP refused a session's refresh token (or could not be asked, with
    # ``idp_check_failure=deny``), so the session ended.
    SSO_SESSION_REJECTED = "sso_session_rejected"
    SSO_PROVIDER_CREATED = "sso_provider_created"
    SSO_PROVIDER_UPDATED = "sso_provider_updated"
    SSO_PROVIDER_DELETED = "sso_provider_deleted"
    SSO_PROVIDER_SECRET_CHANGED = "sso_provider_secret_changed"  # noqa: S105
    USER_DEPROVISIONED = "user_deprovisioned"
    # SCIM provisioning. The actor is nobody (the IdP); details name the
    # provider (``source: scim``), the SCIM id, the Specivo id and an action.
    SCIM_USER_CREATED = "scim_user_created"
    SCIM_USER_UPDATED = "scim_user_updated"
    SCIM_USER_DEPROVISIONED = "scim_user_deprovisioned"
    SCIM_GROUP_CREATED = "scim_group_created"
    SCIM_GROUP_UPDATED = "scim_group_updated"
    SCIM_GROUP_DELETED = "scim_group_deleted"
    # A SCIM change Specivo refused for a reason worth auditing (the last admin).
    SCIM_REQUEST_REFUSED = "scim_request_refused"
    # The admin generated, rotated or revoked a provider's SCIM token, or switched SCIM.
    SCIM_CONFIG_CHANGED = "scim_config_changed"
    SESSIONS_REVOKED = "sessions_revoked"
    # An administrator's log shipper read a page of the audit export feed (details: ``after``, the
    # cursor it read from, or ``since``; ``next_cursor``; ``count``; ``profile``). Written only for a page
    # that held other events, so polling an idle instance adds nothing.
    AUDIT_EXPORT_READ = "audit_export_read"
    # Money. A currency switched on or off for pickers (details: ``code``,
    # ``is_active``); the instance or a project reporting currency changed
    # (``scope`` instance/project, ``project_key``, ``old``, ``new``; a
    # project's ``None`` means it follows the instance setting).
    CURRENCY_TOGGLED = "currency_toggled"
    REPORTING_CURRENCY_CHANGED = "reporting_currency_changed"
    # Exchange rates. A rate added, edited or deleted by hand (details:
    # ``rate_id``, ``rate_date``, ``base``, ``quote``, ``rate``, ``source``;
    # an edit adds ``changes``); a CSV import applied (``rows``, ``created``,
    # ``updated``, ``unchanged``, ``date_from``, ``date_to``); the optional
    # rate fetch switched on or off (``enabled``, ``url``); the pivot, maximum
    # age or fetch URL changed (``changes``: ``{key: {old, new}}``).
    EXCHANGE_RATE_CREATED = "exchange_rate_created"
    EXCHANGE_RATE_UPDATED = "exchange_rate_updated"
    EXCHANGE_RATE_DELETED = "exchange_rate_deleted"
    EXCHANGE_RATES_IMPORTED = "exchange_rates_imported"
    EXCHANGE_RATES_FETCH_TOGGLED = "exchange_rates_fetch_toggled"
    EXCHANGE_RATE_SETTINGS_CHANGED = "exchange_rate_settings_changed"
    # AI model prices. A price period added by an administrator (details:
    # ``price_id``, ``provider``, ``model``, ``currency``, ``effective_from``,
    # ``effective_to``, ``source``, ``prices``; ``closed_price_id`` when it
    # closed the open period); a period changed in place (the same plus
    # ``changes``: ``{field: {old, new}}``, only ``effective_to``,
    # ``is_active``, ``aliases`` and ``note`` can change); a period deleted;
    # the bundled seed loaded with changes (``as_of``, ``inserted``,
    # ``closed``, ``history_inserted``, ``aliases_updated``, ``unchanged``,
    # ``skipped``).
    AI_MODEL_PRICE_CREATED = "ai_model_price_created"
    AI_MODEL_PRICE_UPDATED = "ai_model_price_updated"
    AI_MODEL_PRICE_DELETED = "ai_model_price_deleted"
    AI_MODEL_PRICES_SEEDED = "ai_model_prices_seeded"
    # AI subscriptions. An administrator added, changed or deleted another
    # user's subscription (details: ``subscription_id``, ``target_user_id``,
    # ``target_login``, ``provider``, ``plan_key``, ``plan_name``,
    # ``tool_slugs``, ``amount``, ``currency``, ``billing_period``,
    # ``starts_on``, ``ends_on``; a change adds ``changes``: ``{field: {old,
    # new}}``, the notes only as ``{"notes": {"changed": true}}``). People's
    # changes to their own subscriptions are not audited. Self-service
    # switched on or off (``enabled``).
    AI_SUBSCRIPTION_CREATED = "ai_subscription_created"
    AI_SUBSCRIPTION_UPDATED = "ai_subscription_updated"
    AI_SUBSCRIPTION_DELETED = "ai_subscription_deleted"
    # Company seat plans: the three events above, always (administrators
    # manage them; ``target_login`` is ``None`` and ``seat_count`` is added),
    # and a member added, changed (their days) or removed (details:
    # ``subscription_id``, ``plan_name``, ``member_id``, ``target_user_id``,
    # ``target_login``, ``starts_on``, ``ends_on``; a change adds ``changes``).
    AI_SUBSCRIPTION_MEMBER_ADDED = "ai_subscription_member_added"
    AI_SUBSCRIPTION_MEMBER_UPDATED = "ai_subscription_member_updated"
    AI_SUBSCRIPTION_MEMBER_REMOVED = "ai_subscription_member_removed"
    AI_SUBSCRIPTIONS_SELF_SERVICE_TOGGLED = "ai_subscriptions_self_service_toggled"
    # MCP tool calls that change AI subscriptions (``specivo_ai_subscriptions``
    # add, update, end, delete; every MCP call is audited): ``op``,
    # ``subscription_ids``, ``target_login`` and, for a change, ``fields``.
    AI_SUBSCRIPTIONS_CHANGED = "ai_subscriptions_changed"
    # AI billing accounts. An instance account added, changed or deactivated
    # (always: administrators manage them), or an administrator's change to
    # somebody else's personal account (details: ``account_id``, ``slug``,
    # ``name``, ``kind``, ``owner`` = ``instance`` or the owner's login,
    # ``owner_user_id``, ``payer``, ``reimburse_share``, ``route_patterns``,
    # ``tool_slugs``, ``default_cost_type``, ``is_active``; a change adds
    # ``changes``: ``{field: {old, new}}``). People's changes to their own
    # accounts are not audited. A project's AI usage payer default changed
    # (``project_key``, ``old``, ``new``; ``none`` when unset), with the
    # number of entries re-resolved (``entries``, ``changed``).
    AI_BILLING_ACCOUNT_CREATED = "ai_billing_account_created"
    AI_BILLING_ACCOUNT_UPDATED = "ai_billing_account_updated"
    AI_BILLING_ACCOUNT_DEACTIVATED = "ai_billing_account_deactivated"
    AI_EMPLOYER_TAX_DEFAULT_CHANGED = "ai_employer_tax_default_changed"
    AI_USAGE_PAYER_DEFAULT_CHANGED = "ai_usage_payer_default_changed"
    # A project's AI provider set or removed by an instance administrator (details: ``op``
    # ``set`` / ``removed``, ``project_key``, ``provider``, ``model``, ``host`` of the base URL,
    # ``api_key`` ``set`` / ``kept`` / ``removed``; never the key itself).
    PROJECT_AI_PROVIDER_CHANGED = "project_ai_provider_changed"
    # MCP tool calls that change AI billing accounts (``specivo_ai_billing_accounts``
    # create, update, deactivate; every MCP call is audited): ``op``,
    # ``account_ids``, ``owner`` and, for a change, ``fields``.
    AI_BILLING_ACCOUNTS_CHANGED = "ai_billing_accounts_changed"
    # AI reimbursement claims, written by ``AiReimbursementClaimService`` in the
    # transaction of the change (details: ``claim_id``, ``holder_user_id``,
    # ``holder_login``, ``month`` as ``YYYY-MM``, ``currency``, ``total`` at the
    # currency's minor units, ``entries``, ``status_from``, ``status_to``). A
    # claim submitted, withdrawn to draft, approved (adds ``changed_entries``:
    # entries edited, re-priced or removed since the snapshot), rejected (adds
    # ``reason_given``; the reason is free text and never logged) or marked
    # paid; a claim exported as CSV (``format``, no status change).
    AI_REIMBURSEMENT_CLAIM_SUBMITTED = "ai_reimbursement_claim_submitted"
    AI_REIMBURSEMENT_CLAIM_WITHDRAWN = "ai_reimbursement_claim_withdrawn"
    AI_REIMBURSEMENT_CLAIM_APPROVED = "ai_reimbursement_claim_approved"
    AI_REIMBURSEMENT_CLAIM_REJECTED = "ai_reimbursement_claim_rejected"
    AI_REIMBURSEMENT_CLAIM_PAID = "ai_reimbursement_claim_paid"
    AI_REIMBURSEMENT_CLAIM_EXPORTED = "ai_reimbursement_claim_exported"
    # MCP tool calls that change AI reimbursement claims
    # (``specivo_ai_reimbursement_claims`` create, refresh, submit, withdraw,
    # approve, reject, paid, delete): ``op``, ``claim_ids``, ``holder``.
    AI_REIMBURSEMENT_CLAIMS_CHANGED = "ai_reimbursement_claims_changed"
    # AI spend budgets, written by ``AiSpendBudgetService`` in the transaction
    # of the change, for budgets on instance accounts and on a payer, and for
    # an administrator's change to a budget on somebody else's personal
    # account (details: ``budget_id``, ``target`` = ``billing_account`` or
    # ``payer``, ``account_id``, ``account_slug``, ``owner`` = ``instance`` or
    # the owner's login, ``payer``, ``amount`` at the currency's minor units,
    # ``currency``, ``thresholds``, ``is_active``; a change adds ``changes``).
    # A threshold reached in a month (``_alert_sent``, written by the check,
    # no user): the same plus ``month`` as ``YYYY-MM``, ``thresholds`` reached,
    # ``spend`` and ``recipients``.
    AI_SPEND_BUDGET_CREATED = "ai_spend_budget_created"
    AI_SPEND_BUDGET_UPDATED = "ai_spend_budget_updated"
    AI_SPEND_BUDGET_DELETED = "ai_spend_budget_deleted"
    AI_SPEND_BUDGET_ALERT_SENT = "ai_spend_budget_alert_sent"
    # MCP tool calls that change AI spend budgets (``specivo_ai_spend_budgets``
    # create, update, delete): ``op``, ``budget_ids``, ``target``.
    AI_SPEND_BUDGETS_CHANGED = "ai_spend_budgets_changed"
    # AI usage entries. Logged in another user's name (details: ``entry_id``,
    # ``target_user_id``, ``target_login``, ``source``, ``tool``,
    # ``provider``, ``model``, ``usage_date``, ``reporter_api_key_id``,
    # ``project_key``, ``issue``; a replay that changes the bucket adds
    # ``status: "updated"`` and ``revision``); changed by someone other than the entry's
    # user (the same plus ``changes``: ``{field: {old, new}}``, comments only
    # as ``{"changed": true}``); its billing override set or cleared, by
    # anyone (the same plus ``override`` = ``set`` / ``cleared``, ``changes``
    # of ``billing_method``, ``billing_account_id``, ``payer`` and
    # ``cost_type``, and ``billing_account`` ``{old, new}`` slugs); excluded
    # from reports, or included again; deleted. Costs recomputed for a range (``provider``, ``models``,
    # ``from``, ``to``, ``entries``, ``changed``, and ``before`` / ``after``
    # totals per currency of ``marginal`` and ``api_equivalent``). Never
    # comments, prompts or code.
    AI_USAGE_LOGGED_FOR_OTHER = "ai_usage_logged_for_other"
    AI_USAGE_UPDATED_BY_OTHER = "ai_usage_updated_by_other"
    AI_USAGE_BILLING_OVERRIDDEN = "ai_usage_billing_overridden"
    AI_USAGE_EXCLUDED = "ai_usage_excluded"
    AI_USAGE_INCLUDED = "ai_usage_included"
    AI_USAGE_DELETED = "ai_usage_deleted"
    AI_USAGE_COSTS_RECOMPUTED = "ai_usage_costs_recomputed"
    # An agent work activity summary stored or changed through the activity
    # ingest for someone else (``on_behalf_of``): ``resource_type``
    # ``agent_work_activity``, the anchor entry's project, and in ``details``
    # the activity and anchor entry ids, the target, tool, usage date, level,
    # thread kind and revision. Never the summary's content.
    AI_USAGE_ACTIVITY_REPORTED_FOR_OTHER = "agent_activity_reported_for_other"
    # The daily purge deleted agent work activity past ``AGENT_ACTIVITY_RETENTION_DAYS``: one row
    # per run that deleted any, no user, and in ``details`` the ``cutoff`` (first day kept),
    # ``retention_days``, ``deleted`` and whether the run ``stopped_early`` (the next run goes on).
    AGENT_ACTIVITY_PURGED = "agent_activity_purged"
    # The daily purge deleted credential audit rows past ``CREDENTIAL_AUDIT_RETENTION_MONTHS``: one row
    # per run that deleted any, no user, and in ``details`` the ``cutoff`` (first day kept),
    # ``retention_months``, ``deleted`` and whether the run ``stopped_early`` (the next run goes on).
    CREDENTIAL_AUDIT_PURGED = "credential_audit_purged"
    # The daily purge deleted search impressions past ``SEARCH_IMPRESSION_RETENTION_DAYS``: one row per
    # run that deleted any, no user, and in ``details`` the ``cutoff`` (first instant kept),
    # ``retention_days``, ``deleted`` and whether the run ``stopped_early`` (the next run goes on).
    SEARCH_IMPRESSIONS_PURGED = "search_impressions_purged"
    # MCP tool calls on AI usage (every MCP call is audited): logging, and editing, excluding or including.
    AI_USAGE_LOGGED = "ai_usage_logged"
    AI_USAGE_CHANGED = "ai_usage_changed"
    # Hermes Agent activity received through a Hermes event receiver: one row per
    # accepted event, ``user_id`` = the receiver's account, ``agent_session_id``
    # set, ``details.source = "hermes"`` and ``details.delivery_id``. Metadata
    # only (tool name, status, durations, ids, approval pattern keys, subagent
    # role and status); never tool arguments, results, commands or goals.
    AGENT_SESSION_STARTED = "agent_session_started"
    AGENT_TOOL_CALLED = "agent_tool_called"
    AGENT_APPROVAL_REQUESTED = "agent_approval_requested"
    AGENT_APPROVAL_RESOLVED = "agent_approval_resolved"
    AGENT_SUBAGENT_STARTED = "agent_subagent_started"
    AGENT_SUBAGENT_STOPPED = "agent_subagent_stopped"
    AGENT_SESSION_ENDED = "agent_session_ended"
    # Hermes event receivers created, changed (``changes``: field names;
    # ``secret_rotated``) or deleted (details: ``receiver_id``, ``name``,
    # ``target_user_id``, ``target_login``); never the token or the secret.
    HERMES_RECEIVER_CREATED = "hermes_receiver_created"
    HERMES_RECEIVER_UPDATED = "hermes_receiver_updated"
    HERMES_RECEIVER_DELETED = "hermes_receiver_deleted"
    # External system lifecycle (details: ``system_id``, ``name``, ``system_type``).
    EXTERNAL_SYSTEM_REGISTERED = "external_system_registered"
    EXTERNAL_SYSTEM_DELETED = "external_system_deleted"
    EXTERNAL_SYSTEM_DEACTIVATED = "external_system_deactivated"
    EXTERNAL_SYSTEM_REACTIVATED = "external_system_reactivated"
    # A brokered credential issued to an agent, or revoked, by ``user_id`` (details: ``credential_id``,
    # ``system_id``, ``system_name``, ``agent_user_id``; issued adds ``ttl_minutes`` and ``expires_at``;
    # through a key, ``api_key_id``). Never the token or the scope's values.
    CREDENTIAL_ISSUED = "credential_issued"
    CREDENTIAL_REVOKED = "credential_revoked"
    # The embedding model lifecycle (``specivo.services.embedding_model_lifecycle``): a model registered
    # (``building``), activated (made the default; ``previous_model_id``), retired (the model it replaced;
    # ``replaced_by``) or rebuilt (a retired model made ``building`` again). Details: ``model_id``,
    # ``model_name``, ``fingerprint`` and, through a key, ``api_key_id`` with ``agent_session`` and
    # ``on_behalf_of`` / ``autonomous``; from the command line ``cli``.
    EMBEDDING_MODEL_REGISTERED = "embedding_model_registered"
    EMBEDDING_MODEL_ACTIVATED = "embedding_model_activated"
    EMBEDDING_MODEL_RETIRED = "embedding_model_retired"
    EMBEDDING_MODEL_REBUILT = "embedding_model_rebuilt"
    # Someone asked to drop (delete) an embedding model, and how the drop task ended
    # (``specivo.services.embedding_model_drop``). Details: ``model_id``, ``model_name``, ``task_id``,
    # ``restarted`` (a failed or stale drop started again), ``reason`` (``requested`` or ``grace_period``)
    # and, through a key, ``api_key_id`` with
    # ``agent_session`` and ``on_behalf_of`` / ``autonomous``; the outcome rows add ``requested_by`` (the
    # administrator's id), ``dropped`` (the partitions) or ``error`` (the error's name and code only).
    EMBEDDING_MODEL_DROP_REQUESTED = "embedding_model_drop_requested"
    EMBEDDING_MODEL_DROPPED = "embedding_model_dropped"
    EMBEDDING_MODEL_DROP_FAILED = "embedding_model_drop_failed"
    # An administrator started a background embedding backfill of a model: ``model_id``, ``model_name``,
    # ``task_id``, ``restart`` and the key's principal as above.
    EMBEDDING_BACKFILL_STARTED = "embedding_backfill_started"
    # Someone asked for a full-text reindex or a link graph rebuild (``job`` fts_reindex or link_rebuild,
    # ``scope`` instance or project:<id>, ``task_id``, ``restart``, ``force`` for a rebuild, and the key's
    # principal as above). The job row records the same person (``maintenance_jobs.requested_by_id``).
    MAINTENANCE_RUN_REQUESTED = "maintenance_run_requested"
    # The audit log's own retention (``specivo.services.audit_retention``), written as the system: a month
    # dropped (``partition``, ``bounds``, ``rows_estimate``, ``retention_months``, ``cutoff``), old rows
    # deleted from the default partition (``rows``, ``cutoff``), a run that failed something (``failures``
    # with each target's error class and SQLSTATE, ``consecutive_failures``), and the first clean run after.
    AUDIT_PARTITION_DROPPED = "audit_partition_dropped"
    AUDIT_ROWS_PRUNED = "audit_rows_pruned"
    AUDIT_RETENTION_FAILED = "audit_retention_failed"
    AUDIT_RETENTION_RECOVERED = "audit_retention_recovered"
    # The nightly conversations orphan sweep (``specivo.tasks.conversations``).
    CONVERSATION_ORPHAN_FOUND = "conversation_orphan_found"
    CONVERSATION_ACCESS_REPAIRED = "conversation_access_repaired"
    # The daily partition task created month partitions of a conversation kind (details: ``kind``,
    # ``created``: the partition names, ``autonomous``). Rows moved out of the default partition are logged.
    CONVERSATION_PARTITIONS_CREATED = "conversation_partitions_created"
    # The daily retention run deleted conversations' text, or could not: the months dropped, held and blocked,
    # the ids of conversations that lost messages one by one, counts, ``failures`` (an error's class), and
    # ``autonomous``.
    CONVERSATION_RETENTION_APPLIED = "conversation_retention_applied"
    # An event a receiver refused (``reason``: ``unknown_receiver``,
    # ``missing_signature``, ``invalid_signature``, ``secret_unreadable``,
    # ``stale``; ``receiver_id`` when the receiver is known). Unknown receivers
    # are written at most once a minute per client address.
    HERMES_EVENT_REJECTED = "hermes_event_rejected"
    # The speech service connection was saved or its webhook registered again by a global administrator
    # (``action``: ``saved`` or ``webhook_registered``; ``changed``: the names of the fields that changed;
    # ``enabled``, ``receiver_mode``, ``service_host``, ``api_key_changed``, ``webhook_registered``,
    # ``check_ok`` and ``check_error_code`` when the capabilities check failed). Never the key or the secret.
    SPEECH_CONNECTION_CHANGED = "speech_connection_changed"
    # A delivery the speech webhook receiver refused (``reason``: ``not_configured``, ``secret_unreadable``,
    # ``missing_headers``, ``invalid_signature``, ``stale``, ``invalid_payload``). Anyone can send these, so
    # written at most once a minute per client address and reason, the rest counted.
    SPEECH_WEBHOOK_REJECTED = "speech_webhook_rejected"
    # A mail source was created, changed (``changes``: the fields; ``is_active`` when switched), had its
    # secret rotated, or was deleted by an administrator (``source_id``, ``name``, ``kind``). Never the
    # URL token or the secret.
    MAIL_SOURCE_CREATED = "mail_source_created"
    MAIL_SOURCE_UPDATED = "mail_source_updated"
    MAIL_SOURCE_SECRET_ROTATED = "mail_source_secret_rotated"  # noqa: S105 - an event name, not a secret
    MAIL_SOURCE_DELETED = "mail_source_deleted"
    # A delivery the HTTP mail source refused (``reason``: ``disabled``, ``unknown_source``,
    # ``inactive_source``, ``missing_secret``, ``invalid_secret``, ``secret_unreadable``; ``source_id``
    # when the source is known). Anyone can send these, so written at most once a minute per client
    # address and reason (and source), the rest counted.
    MAIL_IN_SOURCE_REJECTED = "mail_in_source_rejected"
    # An administrator saved the incoming mail settings (``changes``: ``{key: {"old", "new"}}`` for each
    # ``mail_in.*`` key that changed; the values are settings, never a token or a reply address).
    MAIL_IN_SETTINGS_CHANGED = "mail_in_settings_changed"
    # An administrator removed the stored raw mail of one source (``source_id``, ``name``, ``files``).
    MAIL_SOURCE_RAW_PURGED = "mail_source_raw_purged"
    # An administrator downloaded a stored raw message (``inbound_message_id``, ``source_id``), or had a
    # failed message processed again (``inbound_message_id``, ``previous_reason``).
    INBOUND_MESSAGE_RAW_READ = "inbound_message_raw_read"
    INBOUND_MESSAGE_REPROCESSED = "inbound_message_reprocessed"
    # The daily inbound mail purge removed something: one row per run that did, no user, and in
    # ``details`` the counts (``raw_files``, ``orphan_files``, ``rows``, ``tombstones_kept``,
    # ``tombstones_dropped``) and the retention days in force.
    INBOUND_MAIL_PURGED = "inbound_mail_purged"
    # A meeting's recording was sent to the speech service (``kind`` transcribe or convert, ``job_id``,
    # ``number``, ``media_sent_external``: true, ``size_bytes``, ``duration_ms``, ``service_host``,
    # ``automatic`` for an upload's auto transcription, and who asked for whom).
    SPEECH_JOB_SUBMITTED = "speech_job_submitted"
    # A speech job ended well (``kind``, ``job_id``, ``number``, ``result``: imported, pending or stored).
    SPEECH_JOB_SUCCEEDED = "speech_job_succeeded"
    # A speech job failed or was cancelled (``kind``, ``job_id``, ``number``, ``error_code``).
    SPEECH_JOB_FAILED = "speech_job_failed"
    # A speech transcript was imported as passages (``job_id``, ``number``, ``mode``, ``imported``,
    # ``automatic``: true when it went in without anyone's preview, the meeting having no passages).
    SPEECH_RESULT_IMPORTED = "speech_result_imported"
    # Specivo deleted a job or a file at the speech service after taking its result (``job_id``, ``what``:
    # job or file, ``receipt_id``: the service's deletion receipt).
    SPEECH_SERVICE_DELETED = "speech_service_deleted"
    # The project's speech settings changed (``project_key``, ``old``, ``new``).
    PROJECT_SPEECH_SETTINGS_CHANGED = "project_speech_settings_changed"
    # A write by a service account refused because the person it works for may
    # not make it, or is not active (``reason``: ``on_behalf_of_not_permitted``,
    # ``on_behalf_of_inactive``; ``on_behalf_of``: that person's id;
    # ``api_key_id``). The permission is in ``permission``; the items are never named.
    # The recurring generator also writes it with ``on_behalf_of_reassigned`` (no permission) when
    # the agent that authored or last saved a pattern now works for another person than the one it
    # saved it for (``on_behalf_of``); ``works_for`` is the person it works for now.
    ON_BEHALF_OF_REFUSED = "on_behalf_of_refused"
    # A run of the recurring generator created nothing for a pattern because its author is not
    # active or lacks a permission in the project; written once per run that skipped occurrences.
    # ``user_id`` is the author, ``resource_id`` the pattern, ``permission`` the one lacking for
    # ``author_not_permitted`` (``add_issues`` or ``set_issues_private``); ``details``: ``reason``
    # (``author_inactive``, ``author_not_permitted``) and ``skipped`` (how many occurrences this run
    # recorded as skipped).
    RECURRING_AUTHOR_REFUSED = "recurring_author_refused"
    # Someone made themselves a recurring pattern's author (REST or MCP take-over): ``user_id`` the new
    # author, ``resource_id`` the pattern; ``details``: ``previous_author_id``, ``previous_author_person_id``.
    # Also written when an agent author updates its series for another person than the recorded one.
    RECURRING_PATTERN_TAKEN_OVER = "recurring_pattern_taken_over"
    # Someone other than a recurring pattern's author wrote it: an update, an occurrence override or skip,
    # a split (the old series is cut; ``new_pattern_id`` names the new one) or a delete. ``user_id`` the
    # writer, ``resource_id`` the pattern; ``details``: ``action`` (``update``, ``override``, ``skip``,
    # ``split``, ``delete``), ``author_id``, ``author_person_id``, ``on_behalf_of`` (the writer's person,
    # for an agent).
    RECURRING_PATTERN_WRITTEN_BY_OTHER = "recurring_pattern_written_by_other"
    # An upgrade (migration 0136) dropped fields of a stored occurrence override that no longer pass
    # the override checks: no ``user_id``; ``resource_type`` ``recurrence_exception``, ``resource_id``
    # the exception; ``details``: ``pattern_id``, ``occurrence_at``, ``dropped`` (field names, and
    # ``metadata.<key>`` for metadata keys; never values), ``reason``, ``migration``.
    RECURRING_OVERRIDE_CLEANED = "recurring_override_cleaned"
    # A write (POST, PUT, PATCH, DELETE) made through the REST API with an API key or a
    # bearer token, refused ones included: ``method``, the route template (never the raw
    # path or query), ``status``, the key's id and name. Written by
    # :mod:`specivo.core.api_audit`.
    API_REQUEST = "api_request"
    # The reads (GET, HEAD) a key or token made in one five-minute window, as one row:
    # ``reads`` and the ``routes`` it read, with how often.
    API_KEY_USED = "api_key_used"
    # A calendar feed (a secret ICS URL, a long-lived read credential) was created, given a new URL, or
    # revoked by its owner: ``user_id`` the owner, ``resource_id`` the feed, ``project_id`` for a project
    # feed; ``details``: ``scope`` and ``token_prefix`` (the first 8 characters, never the token).
    CALENDAR_FEED_CREATED = "calendar_feed_created"
    CALENDAR_FEED_ROTATED = "calendar_feed_rotated"
    CALENDAR_FEED_REVOKED = "calendar_feed_revoked"
    # An administrator revoked every calendar feed of another person: ``user_id`` the administrator,
    # ``resource_type`` ``user`` and ``resource_id`` the person; ``details``: ``reason`` (``admin``),
    # ``target_user_id``, ``target_login`` and ``count`` (never a token). Feeds revoked with an
    # account's other credentials are counted in that path's own entry (``calendar_feeds_revoked``).
    CALENDAR_FEEDS_REVOKED = "calendar_feeds_revoked"
    # The instance switch ``calendar_feeds_enabled`` turned on or off: ``user_id`` the administrator;
    # ``details``: ``setting``, ``old``, ``new`` and ``active_feeds`` (the feeds whose URLs it affects).
    CALENDAR_FEEDS_SWITCH_CHANGED = "calendar_feeds_switch_changed"
    # The external images policy (``external_images``) changed: ``user_id`` the administrator;
    # ``details``: ``setting``, ``old_mode``, ``new_mode``, ``old_sites`` and ``new_sites``.
    EXTERNAL_IMAGES_POLICY_CHANGED = "external_images_policy_changed"
    # An image from another site could not be copied into Specivo (copy mode) and is not shown:
    # ``resource_id`` the external_image_copies row; ``details``: ``host``, ``status``, ``attempts``.
    EXTERNAL_IMAGE_COPY_FAILED = "external_image_copy_failed"


_VALID_EVENTS = frozenset(e.value for e in AuditEvent)

#: The events a Hermes event receiver writes for accepted activity.
_HERMES_ACTIVITY_EVENTS = frozenset(
    {
        AuditEvent.AGENT_SESSION_STARTED,
        AuditEvent.AGENT_TOOL_CALLED,
        AuditEvent.AGENT_APPROVAL_REQUESTED,
        AuditEvent.AGENT_APPROVAL_RESOLVED,
        AuditEvent.AGENT_SUBAGENT_STARTED,
        AuditEvent.AGENT_SUBAGENT_STOPPED,
        AuditEvent.AGENT_SESSION_ENDED,
    }
)

_EXCHANGE_RATE_ROW_EVENTS = frozenset(
    {
        AuditEvent.EXCHANGE_RATE_CREATED,
        AuditEvent.EXCHANGE_RATE_UPDATED,
        AuditEvent.EXCHANGE_RATE_DELETED,
        AuditEvent.EXCHANGE_RATES_IMPORTED,
    }
)
_EXCHANGE_RATE_EVENTS = _EXCHANGE_RATE_ROW_EVENTS | {
    AuditEvent.EXCHANGE_RATES_FETCH_TOGGLED,
    AuditEvent.EXCHANGE_RATE_SETTINGS_CHANGED,
}

_AI_MODEL_PRICE_EVENTS = frozenset(
    {
        AuditEvent.AI_MODEL_PRICE_CREATED,
        AuditEvent.AI_MODEL_PRICE_UPDATED,
        AuditEvent.AI_MODEL_PRICE_DELETED,
        AuditEvent.AI_MODEL_PRICES_SEEDED,
    }
)


_AI_SUBSCRIPTION_ROW_EVENTS = frozenset(
    {
        AuditEvent.AI_SUBSCRIPTION_CREATED,
        AuditEvent.AI_SUBSCRIPTION_UPDATED,
        AuditEvent.AI_SUBSCRIPTION_DELETED,
        AuditEvent.AI_SUBSCRIPTION_MEMBER_ADDED,
        AuditEvent.AI_SUBSCRIPTION_MEMBER_UPDATED,
        AuditEvent.AI_SUBSCRIPTION_MEMBER_REMOVED,
    }
)
_AI_SUBSCRIPTION_EVENTS = _AI_SUBSCRIPTION_ROW_EVENTS | {AuditEvent.AI_SUBSCRIPTIONS_SELF_SERVICE_TOGGLED}

_AI_BILLING_ACCOUNT_ROW_EVENTS = frozenset(
    {
        AuditEvent.AI_BILLING_ACCOUNT_CREATED,
        AuditEvent.AI_BILLING_ACCOUNT_UPDATED,
        AuditEvent.AI_BILLING_ACCOUNT_DEACTIVATED,
    }
)
_AI_REIMBURSEMENT_CLAIM_EVENTS = frozenset(
    {
        AuditEvent.AI_REIMBURSEMENT_CLAIM_SUBMITTED,
        AuditEvent.AI_REIMBURSEMENT_CLAIM_WITHDRAWN,
        AuditEvent.AI_REIMBURSEMENT_CLAIM_APPROVED,
        AuditEvent.AI_REIMBURSEMENT_CLAIM_REJECTED,
        AuditEvent.AI_REIMBURSEMENT_CLAIM_PAID,
        AuditEvent.AI_REIMBURSEMENT_CLAIM_EXPORTED,
    }
)
_AI_SPEND_BUDGET_EVENTS = frozenset(
    {
        AuditEvent.AI_SPEND_BUDGET_CREATED,
        AuditEvent.AI_SPEND_BUDGET_UPDATED,
        AuditEvent.AI_SPEND_BUDGET_DELETED,
        AuditEvent.AI_SPEND_BUDGET_ALERT_SENT,
    }
)
_AI_BILLING_EVENTS = (
    _AI_BILLING_ACCOUNT_ROW_EVENTS
    | {AuditEvent.AI_USAGE_PAYER_DEFAULT_CHANGED, AuditEvent.AI_EMPLOYER_TAX_DEFAULT_CHANGED}
    | _AI_REIMBURSEMENT_CLAIM_EVENTS
    | _AI_SPEND_BUDGET_EVENTS
)

_AI_USAGE_EVENTS = frozenset(
    {
        AuditEvent.AI_USAGE_LOGGED_FOR_OTHER,
        AuditEvent.AI_USAGE_UPDATED_BY_OTHER,
        AuditEvent.AI_USAGE_BILLING_OVERRIDDEN,
        AuditEvent.AI_USAGE_EXCLUDED,
        AuditEvent.AI_USAGE_INCLUDED,
        AuditEvent.AI_USAGE_DELETED,
        AuditEvent.AI_USAGE_COSTS_RECOMPUTED,
        AuditEvent.AI_USAGE_ACTIVITY_REPORTED_FOR_OTHER,
    }
)


class AuditCategory(StrEnum):
    """The groups the admin viewer filters by; every :class:`AuditEvent` belongs to one."""

    SIGN_IN = "sign_in"
    ACCESS = "access"
    AGENTS = "agents"
    ISSUES_AND_WIKI = "issues_and_wiki"
    ADMINISTRATION = "administration"
    SSO = "sso"
    PROVISIONING = "provisioning"
    SESSIONS = "sessions"
    AI_USAGE = "ai_usage"
    API_REQUESTS = "api_requests"


#: The category of each event. "Agents" holds the events only MCP tools and the
#: Hermes event receiver write;
#: what agents do through actions people can take as well (tags, wiki deletes,
#: timers) sits in that action's category, with ``details.source = "mcp"``.
EVENT_CATEGORIES: dict[AuditEvent, AuditCategory] = {
    **dict.fromkeys(
        [
            AuditEvent.LOGIN_SUCCESS,
            AuditEvent.LOGIN_FAILURE,
            AuditEvent.AUTH_FAILURE,
            AuditEvent.PASSWORD_RESET_REQUESTED,
            AuditEvent.PASSWORD_RESET_COMPLETED,
            AuditEvent.PASSWORD_RESET_FAILED,
            AuditEvent.PASSWORD_CHANGED,
            AuditEvent.PASSWORD_CHANGE_FAILED,
            AuditEvent.PASSWORD_HASH_UPGRADED,
            AuditEvent.EMAIL_CHANGE_REQUESTED,
            AuditEvent.EMAIL_CHANGE_FAILED,
            AuditEvent.EMAIL_CHANGED,
            AuditEvent.MAIL_REPLY_ADDRESSES_REVOKED,
            AuditEvent.MAIL_REPLY_ACCEPTED,
            AuditEvent.MAIL_REPLY_REJECTED,
        ],
        AuditCategory.SIGN_IN,
    ),
    **dict.fromkeys(
        [
            AuditEvent.ACCESS_GRANTED,
            AuditEvent.ACCESS_DENIED,
            AuditEvent.RECURRING_AUTHOR_REFUSED,
            AuditEvent.MEETING_TRANSCRIPT_IMPORT_REFUSED,
            AuditEvent.RESOURCE_ACCESS,
            AuditEvent.SEARCH_QUERY,
            AuditEvent.MEMBER_CHANGE,
            AuditEvent.GROUP_CHANGE,
            AuditEvent.ROLE_CREATED,
            AuditEvent.ROLE_UPDATED,
            AuditEvent.ROLE_DELETED,
            AuditEvent.PROJECT_ANONYMOUS_PERMISSIONS_CHANGED,
            AuditEvent.PROJECT_PEOPLE_EDGES_CHANGED,
            AuditEvent.CROSS_PROJECT_SUGGESTIONS_CHANGED,
            AuditEvent.PROJECT_SEARCH_IMPRESSIONS_CHANGED,
            AuditEvent.PROJECT_REPLY_BY_EMAIL_CHANGED,
            AuditEvent.PROJECT_CONVERSATION_RETENTION_CHANGED,
            AuditEvent.PROJECT_CONVERSATION_SUGGESTIONS_CHANGED,
            AuditEvent.PROJECT_SPEECH_SETTINGS_CHANGED,
            AuditEvent.ANONYMOUS_ACCESS_SWITCH_CHANGED,
            AuditEvent.CALENDAR_FEED_CREATED,
            AuditEvent.CALENDAR_FEED_ROTATED,
            AuditEvent.CALENDAR_FEED_REVOKED,
            AuditEvent.CALENDAR_FEEDS_REVOKED,
            AuditEvent.CALENDAR_FEEDS_SWITCH_CHANGED,
            AuditEvent.EXTERNAL_IMAGES_POLICY_CHANGED,
            AuditEvent.EXTERNAL_IMAGE_COPY_FAILED,
            AuditEvent.CREDENTIAL_ISSUED,
            AuditEvent.CREDENTIAL_REVOKED,
        ],
        AuditCategory.ACCESS,
    ),
    **dict.fromkeys(
        [
            AuditEvent.ISSUE_CREATED,
            AuditEvent.ISSUE_UPDATED,
            AuditEvent.ISSUE_READ,
            AuditEvent.ISSUE_LISTED,
            AuditEvent.WIKI_READ,
            AuditEvent.WIKI_UPDATED,
            AuditEvent.WIKI_LISTED,
            AuditEvent.WIKI_CREATED,
            AuditEvent.COMMENT_ADDED,
            AuditEvent.PROJECTS_LISTED,
            AuditEvent.MEMBERS_LISTED,
            AuditEvent.LOOKUPS_READ,
            AuditEvent.REFS_RESOLVED,
            AuditEvent.TIME_LOGGED,
            AuditEvent.TIMER_STARTED,
            AuditEvent.AGENT_SESSION_LINKED,
            AuditEvent.NOTIFICATIONS_UPDATED,
            AuditEvent.VERSIONS_LISTED,
            AuditEvent.VERSION_CREATED,
            AuditEvent.VERSION_UPDATED,
            AuditEvent.VERSION_DELETED,
            AuditEvent.RECURRING_PATTERNS_LISTED,
            AuditEvent.RECURRING_PATTERN_CREATED,
            AuditEvent.RECURRING_PATTERN_UPDATED,
            AuditEvent.RECURRING_PATTERN_DELETED,
            AuditEvent.RECURRENCE_OCCURRENCE_SKIPPED,
            AuditEvent.RECURRENCE_OCCURRENCES_LISTED,
            AuditEvent.TAGS_LISTED,
            AuditEvent.RELATION_LISTED,
            AuditEvent.RELATION_ADDED,
            AuditEvent.RELATION_REMOVED,
            AuditEvent.LINK_SUGGESTION_ACCEPTED,
            AuditEvent.LINK_SUGGESTION_DISMISSED,
            AuditEvent.LINK_CONFIRMED,
            AuditEvent.LINK_REJECTED,
            AuditEvent.PROJECT_AGENT_CONFIRM_CHANGED,
            AuditEvent.AI_SUBSCRIPTIONS_CHANGED,
            AuditEvent.AI_BILLING_ACCOUNTS_CHANGED,
            AuditEvent.AI_REIMBURSEMENT_CLAIMS_CHANGED,
            AuditEvent.AI_SPEND_BUDGETS_CHANGED,
            AuditEvent.AGENT_SESSION_STARTED,
            AuditEvent.AGENT_TOOL_CALLED,
            AuditEvent.AGENT_APPROVAL_REQUESTED,
            AuditEvent.AGENT_APPROVAL_RESOLVED,
            AuditEvent.AGENT_SUBAGENT_STARTED,
            AuditEvent.AGENT_SUBAGENT_STOPPED,
            AuditEvent.AGENT_SESSION_ENDED,
            AuditEvent.HERMES_EVENT_REJECTED,
            AuditEvent.ON_BEHALF_OF_REFUSED,
        ],
        AuditCategory.AGENTS,
    ),
    **dict.fromkeys(
        [
            AuditEvent.ATTACHMENT_UPLOADED,
            AuditEvent.ATTACHMENT_DELETED,
            AuditEvent.ATTACHMENT_UPDATED,
            AuditEvent.WIKI_DELETED,
            AuditEvent.WIKI_RESTORED,
            AuditEvent.TIMER_DISCARDED,
            AuditEvent.SPRINT_CREATED,
            AuditEvent.SPRINT_UPDATED,
            AuditEvent.SPRINT_STARTED,
            AuditEvent.SPRINT_COMPLETED,
            AuditEvent.SCHEDULE_APPLIED,
            AuditEvent.DECISION_CREATED,
            AuditEvent.DECISION_UPDATED,
            AuditEvent.DECISION_SUPERSEDED,
            AuditEvent.DECISION_DELETED,
            AuditEvent.GLOSSARY_CONCEPT_CREATED,
            AuditEvent.GLOSSARY_CONCEPT_UPDATED,
            AuditEvent.GLOSSARY_CONCEPT_ARCHIVED,
            AuditEvent.GLOSSARY_CONCEPT_MERGED,
            AuditEvent.GLOSSARY_CONCEPT_PROMOTED,
            AuditEvent.MEETING_CREATED,
            AuditEvent.MEETING_UPDATED,
            AuditEvent.MEETING_DELETED,
            AuditEvent.MEETING_SERIES_CREATED,
            AuditEvent.MEETING_SERIES_UPDATED,
            AuditEvent.MEETING_SERIES_DELETED,
            AuditEvent.MEETING_TRANSCRIPT_IMPORTED,
            AuditEvent.MEETING_SPEAKER_MAPPED,
            AuditEvent.MEETING_TRANSCRIPT_VERIFIED,
            AuditEvent.MEETING_TRANSCRIPT_UNVERIFIED,
            AuditEvent.MEETING_TRANSCRIPT_REDACTED,
            AuditEvent.MEETING_TRANSCRIPT_REDACTION_PURGED,
            AuditEvent.MEETING_TRANSCRIPT_REDACTION_UNDONE,
            AuditEvent.CLIENT_CREATED,
            AuditEvent.CLIENT_UPDATED,
            AuditEvent.CLIENT_ARCHIVED,
            AuditEvent.CONVERSATION_CONNECTED,
            AuditEvent.CONVERSATION_UPDATED,
            AuditEvent.CONVERSATION_DELETED,
            AuditEvent.CONVERSATION_LEGAL_HOLD_SET,
            AuditEvent.CONVERSATION_LEGAL_HOLD_CLEARED,
            AuditEvent.CONVERSATION_MEMBERS_CHANGED,
            AuditEvent.CONVERSATION_SPEAKER_MAPPED,
            AuditEvent.CHAT_ACCOUNT_LINKED,
            AuditEvent.CHAT_ACCOUNT_UNLINKED,
            AuditEvent.CHAT_LINK_CODE_CHECKED,
            AuditEvent.CHAT_ACCOUNT_DO_NOT_RECORD_CHANGED,
            AuditEvent.CONVERSATION_ERASURE_PREVIEWED,
            AuditEvent.CONVERSATION_ERASURE_REQUESTED,
            AuditEvent.CONVERSATION_ERASURE_COMPLETED,
            AuditEvent.CONVERSATION_PASSAGE_REDACTED,
            AuditEvent.CONVERSATION_PASSAGE_DELETED,
            AuditEvent.CONVERSATION_REQUEST_DISMISSED,
            AuditEvent.CONVERSATION_REQUEST_REOPENED,
            AuditEvent.CONVERSATION_REQUEST_REMINDED,
            AuditEvent.CONVERSATION_REQUEST_ISSUE_CREATED,
            AuditEvent.CONVERSATION_REQUEST_SUGGESTIONS_ASKED,
            AuditEvent.CONVERSATION_REQUEST_SUGGESTION_DECIDED,
            AuditEvent.CONVERSATION_EDIT_SUPPRESSED,
            AuditEvent.CONVERSATION_SOURCE_CREATED,
            AuditEvent.CONVERSATION_SOURCE_UPDATED,
            AuditEvent.CONVERSATION_SOURCE_PAUSED,
            AuditEvent.CONVERSATION_CONNECT_CODE_CREATED,
            AuditEvent.CONVERSATION_INGESTED,
            AuditEvent.CONVERSATION_HISTORY_IMPORTED,
            AuditEvent.CONVERSATION_INGEST_REFUSED,
            AuditEvent.CONVERSATION_NOTICE_CHANGED,
            AuditEvent.CONVERSATION_NOTICE_POSTED,
            AuditEvent.MEETING_PASSAGE_LINKS_DROPPED,
            AuditEvent.MEETING_PASSAGE_RULE_LINKS_ADDED,
            AuditEvent.MEETING_PROPOSAL_DECIDED,
            AuditEvent.MEETING_MEDIA_UPLOADED,
            AuditEvent.MEETING_MEDIA_DELETED,
            AuditEvent.MEETING_MEDIA_EXPIRED,
            AuditEvent.MEETING_MEDIA_REJECTED,
            AuditEvent.MEETING_MEDIA_DOWNLOAD_ONLY_INHERITED,
            AuditEvent.MEETING_MEDIA_PLAYED,
            AuditEvent.MEETING_MEDIA_DOWNLOADED,
            AuditEvent.SPEECH_JOB_SUBMITTED,
            AuditEvent.SPEECH_JOB_SUCCEEDED,
            AuditEvent.SPEECH_JOB_FAILED,
            AuditEvent.SPEECH_RESULT_IMPORTED,
            AuditEvent.SPEECH_SERVICE_DELETED,
            AuditEvent.TAG_CREATED,
            AuditEvent.TAG_UPDATED,
            AuditEvent.TAG_DELETED,
            AuditEvent.TAG_ADDED,
            AuditEvent.TAG_REMOVED,
            AuditEvent.TYPED_LINK_ADDED,
            AuditEvent.TYPED_LINK_REMOVED,
            AuditEvent.DEVELOPMENT_LINK_DETACHED,
            AuditEvent.DEVELOPMENT_LINK_MOVED,
            AuditEvent.RECURRING_PATTERN_TAKEN_OVER,
            AuditEvent.RECURRING_PATTERN_WRITTEN_BY_OTHER,
            AuditEvent.RECURRING_OVERRIDE_CLEANED,
        ],
        AuditCategory.ISSUES_AND_WIKI,
    ),
    **dict.fromkeys(
        [
            AuditEvent.PROJECT_KEY_RENAMED,
            AuditEvent.PROJECT_DELETE_STARTED,
            AuditEvent.PROJECT_DELETED,
            AuditEvent.REPOSITORY_PROVIDER_CHANGED,
            AuditEvent.ISSUE_MIRROR_ENABLED,
            AuditEvent.ISSUE_MIRROR_DISABLED,
            AuditEvent.ISSUE_MIRROR_SETTINGS_CHANGED,
            AuditEvent.ISSUE_REPLAY_KEY_CREATED,
            AuditEvent.ISSUE_REPLAY_KEY_REMOVED,
            AuditEvent.METADATA_SCHEMA_CREATED,
            AuditEvent.METADATA_SCHEMA_UPDATED,
            AuditEvent.METADATA_SCHEMA_DELETED,
            AuditEvent.USER_DEPROVISIONED,
            AuditEvent.CURRENCY_TOGGLED,
            AuditEvent.REPORTING_CURRENCY_CHANGED,
            AuditEvent.EXCHANGE_RATE_CREATED,
            AuditEvent.EXCHANGE_RATE_UPDATED,
            AuditEvent.EXCHANGE_RATE_DELETED,
            AuditEvent.EXCHANGE_RATES_IMPORTED,
            AuditEvent.EXCHANGE_RATES_FETCH_TOGGLED,
            AuditEvent.EXCHANGE_RATE_SETTINGS_CHANGED,
            AuditEvent.AI_MODEL_PRICE_CREATED,
            AuditEvent.AI_MODEL_PRICE_UPDATED,
            AuditEvent.AI_MODEL_PRICE_DELETED,
            AuditEvent.AI_MODEL_PRICES_SEEDED,
            AuditEvent.AI_SUBSCRIPTION_CREATED,
            AuditEvent.AI_SUBSCRIPTION_UPDATED,
            AuditEvent.AI_SUBSCRIPTION_DELETED,
            AuditEvent.AI_SUBSCRIPTION_MEMBER_ADDED,
            AuditEvent.AI_SUBSCRIPTION_MEMBER_UPDATED,
            AuditEvent.AI_SUBSCRIPTION_MEMBER_REMOVED,
            AuditEvent.AI_SUBSCRIPTIONS_SELF_SERVICE_TOGGLED,
            AuditEvent.AI_BILLING_ACCOUNT_CREATED,
            AuditEvent.AI_BILLING_ACCOUNT_UPDATED,
            AuditEvent.AI_BILLING_ACCOUNT_DEACTIVATED,
            AuditEvent.AI_USAGE_PAYER_DEFAULT_CHANGED,
            AuditEvent.AI_EMPLOYER_TAX_DEFAULT_CHANGED,
            AuditEvent.PROJECT_AI_PROVIDER_CHANGED,
            AuditEvent.AI_SPEND_BUDGET_CREATED,
            AuditEvent.AI_SPEND_BUDGET_UPDATED,
            AuditEvent.AI_SPEND_BUDGET_DELETED,
            AuditEvent.HERMES_RECEIVER_CREATED,
            AuditEvent.HERMES_RECEIVER_UPDATED,
            AuditEvent.HERMES_RECEIVER_DELETED,
            AuditEvent.EXTERNAL_SYSTEM_REGISTERED,
            AuditEvent.EXTERNAL_SYSTEM_DELETED,
            AuditEvent.EXTERNAL_SYSTEM_DEACTIVATED,
            AuditEvent.EXTERNAL_SYSTEM_REACTIVATED,
            AuditEvent.CREDENTIAL_AUDIT_PURGED,
            AuditEvent.SEARCH_IMPRESSIONS_PURGED,
            AuditEvent.CONVERSATION_ORPHAN_FOUND,
            AuditEvent.CONVERSATION_ACCESS_REPAIRED,
            AuditEvent.CONVERSATION_PARTITIONS_CREATED,
            AuditEvent.CONVERSATION_RETENTION_APPLIED,
            AuditEvent.EMBEDDING_MODEL_REGISTERED,
            AuditEvent.EMBEDDING_MODEL_ACTIVATED,
            AuditEvent.EMBEDDING_MODEL_RETIRED,
            AuditEvent.EMBEDDING_MODEL_REBUILT,
            AuditEvent.EMBEDDING_MODEL_DROP_REQUESTED,
            AuditEvent.EMBEDDING_MODEL_DROPPED,
            AuditEvent.EMBEDDING_MODEL_DROP_FAILED,
            AuditEvent.EMBEDDING_BACKFILL_STARTED,
            AuditEvent.MAINTENANCE_RUN_REQUESTED,
            AuditEvent.MEETING_MEDIA_REPROBE_REQUESTED,
            AuditEvent.MEETING_MEDIA_DOWNLOAD_ONLY_LIFTED,
            AuditEvent.SPEECH_CONNECTION_CHANGED,
            AuditEvent.SPEECH_WEBHOOK_REJECTED,
            AuditEvent.MAIL_SOURCE_CREATED,
            AuditEvent.MAIL_SOURCE_UPDATED,
            AuditEvent.MAIL_SOURCE_SECRET_ROTATED,
            AuditEvent.MAIL_SOURCE_DELETED,
            AuditEvent.MAIL_IN_SOURCE_REJECTED,
            AuditEvent.MAIL_IN_SETTINGS_CHANGED,
            AuditEvent.MAIL_SOURCE_RAW_PURGED,
            AuditEvent.INBOUND_MESSAGE_RAW_READ,
            AuditEvent.INBOUND_MESSAGE_REPROCESSED,
            AuditEvent.INBOUND_MAIL_PURGED,
            AuditEvent.AUDIT_PARTITION_DROPPED,
            AuditEvent.AUDIT_ROWS_PRUNED,
            AuditEvent.AUDIT_RETENTION_FAILED,
            AuditEvent.AUDIT_RETENTION_RECOVERED,
            AuditEvent.AUDIT_EXPORT_READ,
        ],
        AuditCategory.ADMINISTRATION,
    ),
    **dict.fromkeys(
        [
            AuditEvent.SSO_LOGIN_SUCCESS,
            AuditEvent.SSO_LOGIN_FAILURE,
            AuditEvent.SSO_USER_PROVISIONED,
            AuditEvent.SSO_ACCOUNT_LINKED,
            AuditEvent.SSO_ACCOUNT_UNLINKED,
            AuditEvent.SSO_ROLES_SYNCED,
            AuditEvent.SSO_GROUPS_OVERAGE,
            AuditEvent.SSO_PROVIDER_CREATED,
            AuditEvent.SSO_PROVIDER_UPDATED,
            AuditEvent.SSO_PROVIDER_DELETED,
            AuditEvent.SSO_PROVIDER_SECRET_CHANGED,
        ],
        AuditCategory.SSO,
    ),
    **dict.fromkeys(
        [
            AuditEvent.SCIM_USER_CREATED,
            AuditEvent.SCIM_USER_UPDATED,
            AuditEvent.SCIM_USER_DEPROVISIONED,
            AuditEvent.SCIM_GROUP_CREATED,
            AuditEvent.SCIM_GROUP_UPDATED,
            AuditEvent.SCIM_GROUP_DELETED,
            AuditEvent.SCIM_REQUEST_REFUSED,
            AuditEvent.SCIM_CONFIG_CHANGED,
        ],
        AuditCategory.PROVISIONING,
    ),
    **dict.fromkeys(
        [
            AuditEvent.SESSIONS_REVOKED,
            AuditEvent.SSO_LOGOUT,
            AuditEvent.SSO_BACKCHANNEL_LOGOUT,
            AuditEvent.SSO_SESSION_REJECTED,
        ],
        AuditCategory.SESSIONS,
    ),
    **dict.fromkeys(
        [
            AuditEvent.AI_USAGE_LOGGED_FOR_OTHER,
            AuditEvent.AI_USAGE_UPDATED_BY_OTHER,
            AuditEvent.AI_USAGE_BILLING_OVERRIDDEN,
            AuditEvent.AI_USAGE_EXCLUDED,
            AuditEvent.AI_USAGE_INCLUDED,
            AuditEvent.AI_USAGE_DELETED,
            AuditEvent.AI_USAGE_COSTS_RECOMPUTED,
            AuditEvent.AI_USAGE_ACTIVITY_REPORTED_FOR_OTHER,
            AuditEvent.AGENT_ACTIVITY_PURGED,
            AuditEvent.AI_USAGE_LOGGED,
            AuditEvent.AI_USAGE_CHANGED,
            *_AI_REIMBURSEMENT_CLAIM_EVENTS,
            AuditEvent.AI_SPEND_BUDGET_ALERT_SENT,
        ],
        AuditCategory.AI_USAGE,
    ),
    **dict.fromkeys(
        [
            AuditEvent.API_REQUEST,
            AuditEvent.API_KEY_USED,
        ],
        AuditCategory.API_REQUESTS,
    ),
}


def events_in(category: AuditCategory) -> list[str]:
    """The event type values of *category*, in declaration order."""
    return [event.value for event, cat in EVENT_CATEGORIES.items() if cat is category]


def is_audit_event(value: str) -> bool:
    """Whether *value* is an :class:`AuditEvent` value."""
    return value in _VALID_EVENTS


def matching_events(query: str = "", category: AuditCategory | None = None) -> list[AuditEvent]:
    """The event types containing *query* (case-insensitive), sorted, optionally of one *category* only."""
    needle = query.strip().lower().replace(" ", "_")
    return sorted(
        (
            event
            for event in AuditEvent
            if needle in event.value and (category is None or EVENT_CATEGORIES.get(event) is category)
        ),
        key=lambda event: event.value,
    )


#: The version of each event type's ``details`` shape, for the export feed's ``schema_version``. Every
#: type starts at 1 (not listed); raise a type's number when its details change in a way a receiver
#: must know about (a key renamed, removed or given another meaning), and say so in the guide.
EVENT_SCHEMA_VERSIONS: dict[AuditEvent, int] = {}


def schema_version_of(event_type: str) -> int:
    """The ``details`` schema version of *event_type* (1 unless :data:`EVENT_SCHEMA_VERSIONS` says otherwise)."""
    return EVENT_SCHEMA_VERSIONS.get(AuditEvent(event_type), 1) if event_type in _VALID_EVENTS else 1


#: Widths of the ``security_audit_logs`` columns a client's headers end up in.
_REQUEST_ID_MAX = 36
_USER_AGENT_MAX = 512
_IP_ADDRESS_MAX = 45
#: The longest search text kept in ``details.query``.
SEARCH_QUERY_MAX = 500


def _cut(value: Any, width: int) -> str | None:
    return str(value).replace("\x00", "")[:width] if value else None


def _without_nul(value: Any) -> Any:
    """*value* with NUL characters removed from every string in it; JSONB refuses them."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_without_nul(k): _without_nul(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_without_nul(v) for v in value]
    return value


def _bounded(event: dict[str, Any]) -> dict[str, Any]:
    """``event`` with the client-sent columns cut to their widths, search text capped and NUL removed.

    Applied on every write path: a longer value or a NUL would fail the INSERT,
    and with it every other event of the batch (or the transaction it shares).
    """
    details = _without_nul(event.get("details") or {})
    query = details.get("query")
    if isinstance(query, str) and len(query) > SEARCH_QUERY_MAX:
        details = {**details, "query": query[:SEARCH_QUERY_MAX]}
    return {
        **event,
        # Made when the event is recorded (the first time it passes here), kept on later passes.
        "event_id": event.get("event_id") or uuid.uuid7(),
        "schema_version": event.get("schema_version") or schema_version_of(str(event.get("event_type") or "")),
        "request_id": _cut(event.get("request_id"), _REQUEST_ID_MAX),
        "user_agent": _cut(event.get("user_agent"), _USER_AGENT_MAX),
        "ip_address": _cut(event.get("ip_address"), _IP_ADDRESS_MAX),
        "details": details,
    }


def bounded_log(event: dict[str, Any]) -> SecurityAuditLog:
    """A :class:`SecurityAuditLog` for the event dict, client-sent columns cut to fit."""
    return SecurityAuditLog(**_bounded(event))


@dataclass(slots=True)
class _AuditContext:
    """The audit buffer of one request (or one :func:`audit_scope`) and who made the request."""

    events: list[dict[str, Any]]
    ip_address: str | None = None
    user_agent: str | None = None
    # The ASGI scope state: the request id is set there by an inner middleware,
    # so it is read when an event is recorded, not when the context is bound.
    state: Mapping[str, Any] = field(default_factory=dict)
    # Throttled events kept back until the request is done, ``(key, event, policy)``; None when nothing
    # writes them after the work (``audit_scope``, or the request is done): written at once then.
    held: list[HeldEvent] | None = None

    @property
    def request_id(self) -> str | None:
        return _cut(self.state.get("request_id"), _REQUEST_ID_MAX)


_audit_context: ContextVar[_AuditContext | None] = ContextVar("security_audit_context", default=None)


def bind_audit_context(
    events: list[dict[str, Any]],
    *,
    ip_address: str | None = None,
    user_agent: str | None = None,
    state: Mapping[str, Any] | None = None,
    hold_throttled: bool = False,
) -> Token[_AuditContext | None]:
    """Make ``events`` the buffer :func:`record_event` appends to in this context.

    With *hold_throttled* (a request, whose buffer is written after the
    response) throttled events are kept back too, for :func:`release_audit_context`.
    Returns the token for :func:`reset_audit_context`.
    """
    return _audit_context.set(
        _AuditContext(
            events=events,
            ip_address=ip_address,
            user_agent=_cut(user_agent, _USER_AGENT_MAX),
            state=state if state is not None else {},
            held=[] if hold_throttled else None,
        )
    )


def reset_audit_context(token: Token[_AuditContext | None]) -> None:
    """Undo :func:`bind_audit_context`."""
    _audit_context.reset(token)


def release_audit_context(token: Token[_AuditContext | None]) -> list[HeldEvent]:
    """Undo :func:`bind_audit_context` and return the throttled events held back in it.

    The context then holds nothing more: a task that still runs in it (a tool
    call answered on another stream) has its throttled events written at once.
    """
    context = _audit_context.get()
    held = context.held if context is not None else None
    if context is not None:
        context.held = None
    _audit_context.reset(token)
    return held or []


def held_throttled_events() -> list[HeldEvent] | None:
    """Where this request holds throttled events back (``specivo.services.audit_throttle``); None outside one."""
    context = _audit_context.get()
    return context.held if context is not None else None


def current_request_id() -> str | None:
    """The id of the request being handled, when an audit context is bound."""
    context = _audit_context.get()
    return context.request_id if context is not None else None


def current_request_info() -> dict[str, str | None]:
    """Where the request being handled came from: ``ip_address``, ``request_id``, ``user_agent``.

    All ``None`` when no audit context is bound (a CLI command, a job, or a
    call the request's context does not reach).
    """
    context = _audit_context.get()
    if context is None:
        return {"ip_address": None, "request_id": None, "user_agent": None}
    return {"ip_address": context.ip_address, "request_id": context.request_id, "user_agent": context.user_agent}


def record_event(
    event_type: AuditEvent,
    *,
    user_id: int | None = None,
    details: dict[str, Any] | None = None,
    resource_type: str | None = None,
    resource_id: int | None = None,
    project_id: int | None = None,
    permission: str | None = None,
    agent_session_id: int | None = None,
) -> bool:
    """Append an event to the bound audit buffer; ``True`` when it was buffered.

    Synchronous, for code that cannot await. Nothing is buffered when no
    buffer is bound (the caller's log line is then the only trail). Raises
    ``ValueError`` for a value that is not an :class:`AuditEvent`.
    """
    if str(event_type) not in _VALID_EVENTS:
        raise ValueError(f"Unknown audit event type: {event_type!r}. Use AuditEvent enum.")
    context = _audit_context.get()
    if context is None:
        return False
    context.events.append(
        {
            "event_id": uuid.uuid7(),
            "event_type": str(event_type),
            "user_id": user_id,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "project_id": project_id,
            "permission": permission,
            "agent_session_id": agent_session_id,
            "ip_address": context.ip_address,
            "request_id": context.request_id,
            "user_agent": context.user_agent,
            "details": details or {},
        }
    )
    return True


@asynccontextmanager
async def audit_scope(session: AsyncSession) -> AsyncIterator[None]:
    """Collect :func:`record_event` calls outside an HTTP request and write them on success.

    For CLI commands and background jobs. Inside a request the request's
    buffer is already bound and is used as is. The write goes through a
    savepoint and never raises: a failing audit write is logged, the caller's
    work stands.
    """
    if _audit_context.get() is not None:
        yield
        return
    events: list[dict[str, Any]] = []
    token = bind_audit_context(events)
    try:
        yield
    finally:
        reset_audit_context(token)
    if not events:
        return
    try:
        async with session.begin_nested():
            session.add_all(bounded_log(event) for event in events)
    except Exception:
        logger.warning("Security audit write failed for %d event(s)", len(events), exc_info=True)


class MemberAction(StrEnum):
    """Valid actions for member_change audit events (details.action)."""

    ADDED = "added"
    REMOVED = "removed"
    ROLES_CHANGED = "roles_changed"
    PERMISSION_DENIED = "permission_denied"


class GroupAction(StrEnum):
    """Valid actions for group_change audit events (details.action).

    A user group is a membership principal, so changing one changes who can
    reach which projects — the same class of event as a member change, but
    not project-scoped, which is why it has its own event type.
    """

    CREATED = "created"
    RENAMED = "renamed"
    DELETED = "deleted"
    USER_ADDED = "user_added"
    USER_REMOVED = "user_removed"


def project_rows_clause(
    project_id: int,
    projectless_tools: Sequence[str] | None = None,
    projectless_sources: Sequence[str] | None = None,
) -> ColumnElement[bool]:
    """The audit rows of *project_id*, plus the project-less rows of the tools and sources listed.

    See ``SecurityAuditService.list_events`` for why only those project-less rows may be shown.
    """
    in_project = SecurityAuditLog.project_id == project_id
    extra: list[ColumnElement[bool]] = []
    if projectless_tools:
        extra.append(SecurityAuditLog.details["tool"].astext.in_(list(projectless_tools)))
    if projectless_sources:
        extra.append(SecurityAuditLog.details["source"].astext.in_(list(projectless_sources)))
    if not extra:
        return in_project
    return or_(in_project, and_(SecurityAuditLog.project_id.is_(None), or_(*extra)))


def _details_text(key: str) -> ColumnElement[str]:
    """``details ->> 'key'`` with the key written into the SQL, never a bound parameter.

    The expression indexes name the key as a constant. With a parameter
    (``details ->> $1``) a generic plan, which asyncpg's prepared statements
    get after a few runs, cannot match them, and the lookup reads every row.
    """
    if not key.isidentifier():
        raise ValueError(f"not a details key: {key!r}")
    return SecurityAuditLog.details.op("->>", return_type=Text)(literal_column(f"'{key}'"))


def _target_login_clause(login: str) -> ColumnElement[bool]:
    """The rows whose details name *login* (case-insensitive) as an admin action's target.

    Same expression as ``ix_security_audit_target_login`` (a partial index on
    the rows that carry a ``target_login``): keep the two the same, or the
    lookup reads the whole table.
    """
    return func.lower(_details_text("target_login")) == login.strip().lower()


def _login_hint_clause(login: str) -> ColumnElement[bool]:
    """The failed sign-ins that named *login* (case-insensitive).

    ``login_hint`` is only written on ``login_failure`` rows. Same expression
    and predicate as ``ix_security_audit_login_hint``; the event type is
    written into the SQL too, so a generic plan can prove the index's
    ``WHERE event_type = 'login_failure'``.
    """
    return and_(
        SecurityAuditLog.event_type == literal_column(f"'{AuditEvent.LOGIN_FAILURE.value}'"),
        func.lower(_details_text("login_hint")) == login.strip().lower(),
    )


def _names_login_clause(login: str) -> ColumnElement[bool]:
    """The rows whose details name *login* (case-insensitive): an admin action's target or a failed sign-in."""
    return or_(_target_login_clause(login), _login_hint_clause(login))


class SecurityAuditService:
    """Stateless service for security audit event logging and querying."""

    # ------------------------------------------------------------------
    # Core INSERT
    # ------------------------------------------------------------------

    @staticmethod
    async def _persist(session: AsyncSession, *, savepoint: bool = False, **fields: Any) -> SecurityAuditLog:
        """Write one event now, in the caller's transaction.

        With *savepoint* the insert runs in a savepoint, so a failing audit
        write cannot poison the transaction of the work it records.
        """
        fields.setdefault("details", {})
        log = bounded_log(fields)
        if savepoint:
            async with session.begin_nested():  # flushes the work pending in the session first
                session.add(log)
        else:
            # The work this event records goes in first: the insert trigger resolves the issue keys the
            # details name (``issue_ids``), so an issue created in the same session must exist by then.
            await session.flush()
            session.add(log)
            await session.flush()
        return log

    async def log_event(  # noqa: PLR0913
        self,
        session: AsyncSession,
        event_type: str | AuditEvent,
        user_id: int | None = None,
        resource_type: str | None = None,
        resource_id: int | None = None,
        project_id: int | None = None,
        permission: str | None = None,
        ip_address: str | None = None,
        request_id: str | None = None,
        user_agent: str | None = None,
        details: dict[str, Any] | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Persist a single audit log entry.

        If a ``request`` with an ``audit_events`` buffer on its state is provided,
        the event is appended to the buffer for batch INSERT by AuditBatchMiddleware.
        Otherwise, falls back to a direct INSERT (e.g. CLI or Celery contexts).

        ``ip_address``, ``request_id`` and ``user_agent`` not given are taken
        from ``request``, or else from the bound audit context.
        """
        if str(event_type) not in _VALID_EVENTS:
            raise ValueError(f"Unknown audit event type: {event_type!r}. Use AuditEvent enum.")
        origin = self.request_info(request) if request is not None else current_request_info()
        ip_address = ip_address or origin["ip_address"]
        request_id = request_id or origin["request_id"]
        user_agent = user_agent or origin["user_agent"]

        event_data = _bounded(
            {
                "event_type": str(event_type),
                "user_id": user_id,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "project_id": project_id,
                "permission": permission,
                "ip_address": ip_address,
                "request_id": request_id,
                "user_agent": user_agent,
                "details": details or {},
            }
        )

        # Batch mode: append to request buffer for later flush.
        # Check for list type specifically to avoid MagicMock false positives.
        if request is not None and isinstance(getattr(request.state, "audit_events", None), list):
            request.state.audit_events.append(event_data)
            # Return an unsaved model instance for callers that inspect the result
            return SecurityAuditLog(**event_data)

        # Direct INSERT fallback (no request context)
        return await self._persist(session, **event_data)

    @classmethod
    async def flush_events(cls, session: AsyncSession, events: list[dict[str, Any]]) -> list[SecurityAuditLog]:
        """Batch INSERT a list of event dicts into the database, after the work pending in *session*."""
        await session.flush()  # the issues the events name exist before the trigger resolves their keys
        logs = []
        for event_data in events:
            log = bounded_log(event_data)
            session.add(log)
            logs.append(log)
        await session.flush()
        return logs

    # ------------------------------------------------------------------
    # Convenience methods
    # ------------------------------------------------------------------

    @staticmethod
    def request_info(request: Request | None) -> dict[str, str | None]:
        """Where *request* came from: ``ip_address``, ``request_id``, ``user_agent``, cut to their columns."""
        if request is None:
            return {"ip_address": None, "request_id": None, "user_agent": None}
        # The id RequestIDMiddleware settled on (the client's or a new one), as on the response.
        request_id = getattr(request.state, "request_id", None) or request.headers.get("x-request-id")
        return {
            "ip_address": _cut(get_client_ip(request), _IP_ADDRESS_MAX),
            "request_id": _cut(request_id, _REQUEST_ID_MAX),
            "user_agent": _cut(request.headers.get("user-agent"), _USER_AGENT_MAX),
        }

    async def log_access_denied(
        self,
        session: AsyncSession,
        user_id: int,
        request: Request | None = None,
        resource: str | None = None,
        resource_id: int | None = None,
        project_id: int | None = None,
        permission: str | None = None,
    ) -> SecurityAuditLog:
        """Log an access denial.

        Successful checks are not logged (``access_granted`` is kept only so
        old rows stay readable): they say nothing a resource view or history
        does not, and would be one row per page view.
        """
        info = self.request_info(request)
        details: dict[str, Any] = {}
        if resource:
            details["resource"] = resource
        if resource_id is not None:
            details["resource_id"] = resource_id
        if permission:
            details["permission"] = permission
        return await self.log_event(
            session=session,
            event_type=AuditEvent.ACCESS_DENIED,
            user_id=user_id,
            resource_type=resource,
            resource_id=resource_id,
            project_id=project_id,
            permission=permission,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
            request=request,
        )

    async def log_login_success(
        self,
        session: AsyncSession,
        user_id: int,
        request: Request | None = None,
        details: dict[str, Any] | None = None,
    ) -> SecurityAuditLog:
        """Log a successful login. Core feature — always persisted."""
        info = self.request_info(request)
        merged: dict[str, Any] = {"method": "password"}
        if details:
            merged.update(details)
        return await self._persist(
            session,
            event_type=AuditEvent.LOGIN_SUCCESS,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=merged,
        )

    async def log_login_failure(
        self,
        session: AsyncSession,
        request: Request | None = None,
        login_hint: str | None = None,
        reason: str = "invalid_credentials",
    ) -> SecurityAuditLog:
        """Log a failed login attempt. Core feature — always persisted.

        *login_hint* is the login of the account the attempt named, and only
        that: what was typed is never stored, because a password typed into
        the login field would otherwise become readable by admins. Without one
        the row records ``login_known: false``.
        """
        info = self.request_info(request)
        details: dict[str, Any] = {"reason": reason}
        if login_hint:
            details["login_hint"] = login_hint
        else:
            details["login_known"] = False
        return await self._persist(
            session,
            event_type=AuditEvent.LOGIN_FAILURE,
            user_id=None,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_sso_login_success(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        provider_slug: str,
        issuer: str,
        sub_hash: str,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a single sign-on login. Core feature, always persisted (like :meth:`log_login_success`).

        ``sub_hash`` is the hashed subject, never the raw ``sub``.
        """
        return await self._log_sso_login(
            session,
            AuditEvent.SSO_LOGIN_SUCCESS,
            user_id=user_id,
            details={"method": "sso", "provider": provider_slug, "iss": issuer, "sub_hash": sub_hash},
            request=request,
        )

    async def log_sso_login_failure(
        self,
        session: AsyncSession,
        *,
        provider_slug: str,
        issuer: str,
        reason: str,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a refused single sign-on login; ``reason`` is the ``sso_*`` error code. Core feature."""
        return await self._log_sso_login(
            session,
            AuditEvent.SSO_LOGIN_FAILURE,
            user_id=None,
            details={"method": "sso", "provider": provider_slug, "iss": issuer, "reason": reason},
            request=request,
        )

    async def _log_sso_login(
        self,
        session: AsyncSession,
        event: AuditEvent,
        *,
        user_id: int | None,
        details: dict[str, Any],
        request: Request | None,
    ) -> SecurityAuditLog:
        info = self.request_info(request)
        # A savepoint: a failed audit insert must not poison the login's transaction.
        return await self._persist(
            session,
            savepoint=True,
            event_type=event,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=current_request_id() or info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_member_change(
        self,
        session: AsyncSession,
        action: MemberAction,
        user_id: int,
        project_id: int,
        target_user_id: int | None = None,
        target_login: str | None = None,
        target_group_id: int | None = None,
        target_group_name: str | None = None,
        roles: list[str] | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a project member change. Core feature — always persisted.

        A membership is held by a user or by a user group, and granting a
        group roles on a project is the same class of event as granting them
        to a user: it changes who can reach this project.  Both therefore land
        here, as a project-scoped ``member_change`` row, rather than a group
        grant going to :meth:`log_group_change` — that one is about the group
        itself, leaves ``project_id`` NULL and so could not name the project
        whose access changed.

        ``details.principal_type`` says which kind the row is about, and the
        holder is named by ``target_user_id``/``target_login`` for a user or
        ``target_group_id``/``target_group_name`` for a group.
        """
        info = self.request_info(request)
        details: dict[str, Any] = {"action": str(action)}
        if target_group_id is not None:
            details["principal_type"] = "group"
            details["target_group_id"] = target_group_id
            details["target_group_name"] = target_group_name or ""
        else:
            details["principal_type"] = "user"
            details["target_user_id"] = target_user_id if target_user_id is not None else 0
            details["target_login"] = target_login or ""
        if roles:
            details["roles"] = roles
        return await self._persist(
            session,
            event_type=AuditEvent.MEMBER_CHANGE,
            user_id=user_id,
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_group_change(
        self,
        session: AsyncSession,
        action: GroupAction,
        user_id: int,
        group_id: int,
        group_name: str,
        target_user_id: int | None = None,
        target_login: str | None = None,
        extra: dict[str, Any] | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a user group change. Core feature — always persisted.

        Unlike :meth:`log_member_change` this is not project-scoped: a group
        exists outside any project and can grant access to several at once.
        ``project_id`` is therefore left NULL and the group is identified by
        ``resource_type``/``resource_id``.

        *target_user_id* / *target_login* identify the user moved in or out of
        the group, and are None for events about the group itself.  *extra*
        carries action-specific facts — the old name on a rename, and what the
        group was granting on a delete, which cannot be recovered afterwards.
        """
        info = self.request_info(request)
        details: dict[str, Any] = {
            "action": str(action),
            "group_id": group_id,
            "group_name": group_name,
        }
        if target_user_id is not None:
            details["target_user_id"] = target_user_id
        if target_login is not None:
            details["target_login"] = target_login
        if extra:
            details.update(extra)
        return await self._persist(
            session,
            event_type=AuditEvent.GROUP_CHANGE,
            user_id=user_id,
            resource_type="user_group",
            resource_id=group_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_role_change(
        self,
        session: AsyncSession,
        event: AuditEvent,
        user_id: int | None,
        role_id: int,
        role_name: str,
        details: dict[str, Any],
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a role created, edited or deleted. Core feature — always persisted.

        A role is global, so ``project_id`` is NULL and the role is
        identified by ``resource_type``/``resource_id``. *details* carries the
        event's facts (``RoleService`` returns them); ``role_name`` is always
        included. Written in the caller's transaction, in a savepoint, so a
        failed audit insert cannot undo the change.
        """
        if event not in (AuditEvent.ROLE_CREATED, AuditEvent.ROLE_UPDATED, AuditEvent.ROLE_DELETED):
            raise ValueError(f"Not a role event: {event!r}")
        info = self.request_info(request) if request is not None else current_request_info()
        return await self._persist(
            session,
            savepoint=True,
            event_type=event,
            user_id=user_id,
            resource_type="role",
            resource_id=role_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details={**details, "role_name": role_name},
        )

    async def log_search_query(
        self,
        session: AsyncSession,
        user_id: int,
        query: str,
        mode: str,
        scope: str | None = None,
        filters: dict[str, Any] | None = None,
        result_count: int = 0,
        type_counts: dict[str, int] | None = None,
        request: Request | None = None,
        event_id: uuid.UUID | None = None,
    ) -> SecurityAuditLog:
        """Log a search query. Core feature — always persisted.

        *event_id*, when given, is the search id its impression is stored under
        (``specivo.services.search_impressions``): the row that holds the query text.
        """
        from specivo.services.audit_search_text import typed_query

        info = self.request_info(request)
        details: dict[str, Any] = {
            **typed_query(query, user_id),
            "mode": mode,
            "result_count": result_count,
        }
        extra: dict[str, Any] = {"event_id": event_id} if event_id is not None else {}
        if scope:
            details["scope"] = scope
        if filters:
            details["filters"] = filters
        if type_counts:
            details["type_counts"] = type_counts
        return await self._persist(
            session,
            event_type=AuditEvent.SEARCH_QUERY,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
            **extra,
        )

    async def log_resource_viewed(
        self,
        session: AsyncSession,
        user_id: int,
        resource: str,
        resource_key: str,
        resource_id: int | None = None,
        project_id: int | None = None,
        request: Request | None = None,
        extra: dict[str, Any] | None = None,
    ) -> SecurityAuditLog:
        """Log a resource view (issue, wiki page); *extra* adds details (ids, never content)."""
        info = self.request_info(request)
        details: dict[str, Any] = {
            **(extra or {}),
            "resource": resource,
            "resource_key": resource_key,
        }
        return await self.log_event(
            session=session,
            event_type=AuditEvent.RESOURCE_ACCESS,
            user_id=user_id,
            resource_type=resource,
            resource_id=resource_id,
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_password_reset_requested(
        self,
        session: AsyncSession,
        user_id: int | None,
        request: Request | None = None,
        email_hint: str | None = None,
    ) -> SecurityAuditLog:
        """Log a password reset request. Core feature — always persisted.

        *user_id* is set when the email matched a real account, None otherwise.
        Text that matched no account is not stored: it may be anything, including
        a password typed into the wrong field.
        """
        info = self.request_info(request)
        details: dict[str, Any] = {}
        if user_id is None:
            details["email_known"] = False
        elif email_hint:
            details["email_hint"] = email_hint
        return await self._persist(
            session,
            event_type=AuditEvent.PASSWORD_RESET_REQUESTED,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_password_reset_completed(
        self,
        session: AsyncSession,
        user_id: int,
        request: Request | None = None,
        *,
        calendar_feeds_revoked: int = 0,
        email_changes_cancelled: int = 0,
    ) -> SecurityAuditLog:
        """Log a successful password reset, with the feeds and email-change links it ended. Always persisted."""
        info = self.request_info(request)
        return await self._persist(
            session,
            event_type=AuditEvent.PASSWORD_RESET_COMPLETED,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details={
                "calendar_feeds_revoked": calendar_feeds_revoked,
                "email_changes_cancelled": email_changes_cancelled,
            },
        )

    async def log_password_reset_failed(
        self,
        session: AsyncSession,
        reason: str,
        request: Request | None = None,
        user_id: int | None = None,
    ) -> SecurityAuditLog:
        """Log a failed password reset attempt. Core feature — always persisted."""
        info = self.request_info(request)
        details: dict[str, Any] = {"reason": reason}
        return await self._persist(
            session,
            event_type=AuditEvent.PASSWORD_RESET_FAILED,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_password_changed(
        self,
        session: AsyncSession,
        user_id: int,
        request: Request | None = None,
        revoked_sessions: int = 0,
        calendar_feeds_revoked: int | None = None,
    ) -> SecurityAuditLog:
        """Log a successful self-service password change. Core feature.

        *revoked_sessions* records how many of the user's other sessions were
        revoked as part of the change; *calendar_feeds_revoked*, given for a
        forced change, how many of their calendar feeds. No password material
        is ever recorded.
        """
        details: dict[str, Any] = {"revoked_sessions": revoked_sessions}
        if calendar_feeds_revoked is not None:
            details["calendar_feeds_revoked"] = calendar_feeds_revoked
        info = self.request_info(request)
        return await self._persist(
            session,
            event_type=AuditEvent.PASSWORD_CHANGED,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_password_hash_upgraded(
        self,
        session: AsyncSession,
        user_id: int,
        request: Request | None = None,
        from_algorithm: str = "unknown",
    ) -> SecurityAuditLog:
        """Log that a stored password hash was replaced with a native one. Core feature.

        Written when a sign-in (or a password change) verified a legacy or
        outdated hash and re-hashed it. *from_algorithm* is the id it was
        stored under; the hash itself is never recorded.
        """
        info = self.request_info(request)
        return await self._persist(
            session,
            event_type=AuditEvent.PASSWORD_HASH_UPGRADED,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details={"from_algorithm": from_algorithm},
        )

    async def log_password_change_failed(
        self,
        session: AsyncSession,
        reason: str,
        user_id: int | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a rejected self-service password change. Core feature.

        *reason* is the ``AppError`` code of the rejection — never the
        submitted password or any part of it.
        """
        info = self.request_info(request)
        return await self._persist(
            session,
            event_type=AuditEvent.PASSWORD_CHANGE_FAILED,
            user_id=user_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details={"reason": reason},
        )

    async def log_project_anonymous_permissions_change(
        self,
        session: AsyncSession,
        user_id: int | None,
        project_id: int,
        project_key: str,
        old: list[str],
        new: list[str],
        reason: str,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a change to what anonymous visitors may read in a project. Core feature.

        *reason* says what caused it: an administrator editing the list, the
        project being made private, or an import carrying the setting over. *user_id* is None only when the change
        was made outside a request by nobody in particular.
        """
        info = self.request_info(request)
        return await self._persist(
            session,
            event_type=AuditEvent.PROJECT_ANONYMOUS_PERMISSIONS_CHANGED,
            user_id=user_id,
            resource_type="project",
            resource_id=project_id,
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details={"project_key": project_key, "old": old, "new": new, "reason": str(reason)},
        )

    async def log_repository_provider_change(
        self,
        session: AsyncSession,
        user_id: int,
        project_id: int,
        integration_id: int,
        old_provider: str,
        new_provider: str,
        old_repository: str,
        new_repository: str,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a repository integration moving to another provider. Core feature.

        The change gives the integration a new hook URL and secret, so the old
        forge's webhook stops working at once; the row keeps which forge and
        repository it pointed at before and after. The secret is never logged.
        """
        info = self.request_info(request) if request is not None else current_request_info()
        return await self._persist(
            session,
            savepoint=True,
            event_type=AuditEvent.REPOSITORY_PROVIDER_CHANGED,
            user_id=user_id,
            resource_type="repository_integration",
            resource_id=integration_id,
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details={
                "old_provider": old_provider,
                "new_provider": new_provider,
                "old_repository": old_repository,
                "new_repository": new_repository,
                "secret_rotated": True,
            },
        )

    async def log_development_link_change(  # noqa: PLR0913
        self,
        session: AsyncSession,
        *,
        user_id: int,
        project_id: int,
        issue_id: int,
        issue_ref: str,
        item_type: str,
        item_id: int,
        item_ref: str,
        repository: str,
        target_issue_ref: str | None = None,
        target_project_id: int | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a commit or pull request detached from an issue, or moved to another. Core feature.

        ``development_link_moved`` when *target_issue_ref* is given, else
        ``development_link_detached``. The row names the source issue; details
        hold the item (``commit`` with its SHA, or ``pull_request`` with its
        number), the repository and, for a move, the target issue. Never the
        commit message or the request's title.
        """
        info = self.request_info(request) if request is not None else current_request_info()
        details: dict[str, Any] = {
            "issue": issue_ref,
            "item_type": item_type,
            "item_id": item_id,
            "item": item_ref,
            "repository": repository,
        }
        if target_issue_ref is not None:
            details["target_issue"] = target_issue_ref
            details["target_project_id"] = target_project_id
        return await self._persist(
            session,
            savepoint=True,
            event_type=(
                AuditEvent.DEVELOPMENT_LINK_MOVED
                if target_issue_ref is not None
                else AuditEvent.DEVELOPMENT_LINK_DETACHED
            ),
            user_id=user_id,
            resource_type="issue",
            resource_id=issue_id,
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_anonymous_access_switch_change(
        self,
        session: AsyncSession,
        user_id: int,
        setting_key: str,
        old: bool,
        new: bool,
        opted_in_projects: list[str],
        confirmed_projects: list[str] | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log the instance-wide anonymous access switch being turned on or off. Core feature.

        *opted_in_projects* records the keys of the projects carrying anonymous
        permissions at the moment of the change. *confirmed_projects* records
        the keys the administrator confirmed when turning the switch on, and is
        omitted when turning it off.
        """
        info = self.request_info(request)
        details: dict[str, Any] = {
            "setting": setting_key,
            "old": old,
            "new": new,
            "opted_in_projects": opted_in_projects,
        }
        if confirmed_projects is not None:
            details["confirmed_projects"] = confirmed_projects
        return await self._persist(
            session,
            event_type=AuditEvent.ANONYMOUS_ACCESS_SWITCH_CHANGED,
            user_id=user_id,
            resource_type="setting",
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_currency_change(
        self,
        session: AsyncSession,
        event_type: AuditEvent,
        user_id: int | None,
        details: dict[str, Any],
        project_id: int | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log a currency switched on or off, or a reporting currency change. Core feature.

        Written in the caller's transaction (in a savepoint, so a failed audit
        insert cannot undo the change), so the change and its record commit
        together.
        """
        if event_type not in (AuditEvent.CURRENCY_TOGGLED, AuditEvent.REPORTING_CURRENCY_CHANGED):
            raise ValueError(f"Not a currency event: {event_type!r}")
        info = self.request_info(request) if request is not None else current_request_info()
        return await self._persist(
            session,
            savepoint=True,
            event_type=event_type,
            user_id=user_id,
            resource_type="currency" if event_type is AuditEvent.CURRENCY_TOGGLED else "setting",
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_exchange_rate_change(
        self,
        session: AsyncSession,
        event_type: AuditEvent,
        user_id: int | None,
        details: dict[str, Any],
        resource_id: int | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log an exchange rate added, edited, deleted or imported, or a change of the rate settings.

        Written in the caller's transaction, in a savepoint, like
        :meth:`log_currency_change`.
        """
        if event_type not in _EXCHANGE_RATE_EVENTS:
            raise ValueError(f"Not an exchange rate event: {event_type!r}")
        info = self.request_info(request) if request is not None else current_request_info()
        return await self._persist(
            session,
            savepoint=True,
            event_type=event_type,
            user_id=user_id,
            resource_type="exchange_rate" if event_type in _EXCHANGE_RATE_ROW_EVENTS else "setting",
            resource_id=resource_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_ai_model_price_change(
        self,
        session: AsyncSession,
        event_type: AuditEvent,
        user_id: int | None,
        details: dict[str, Any],
        resource_id: int | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log an AI model price added, changed or deleted, or a seed load that changed prices.

        Written in the caller's transaction, in a savepoint, like
        :meth:`log_exchange_rate_change`.
        """
        if event_type not in _AI_MODEL_PRICE_EVENTS:
            raise ValueError(f"Not an AI model price event: {event_type!r}")
        info = self.request_info(request) if request is not None else current_request_info()
        return await self._persist(
            session,
            savepoint=True,
            event_type=event_type,
            user_id=user_id,
            resource_type="ai_model_price",
            resource_id=resource_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_ai_subscription_change(
        self,
        session: AsyncSession,
        event_type: AuditEvent,
        user_id: int | None,
        details: dict[str, Any],
        resource_id: int | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log an administrator's change to another user's AI subscription or to a company seat plan
        and its members, or the self-service switch.

        Written in the caller's transaction, in a savepoint, like
        :meth:`log_exchange_rate_change`.
        """
        if event_type not in _AI_SUBSCRIPTION_EVENTS:
            raise ValueError(f"Not an AI subscription event: {event_type!r}")
        info = self.request_info(request) if request is not None else current_request_info()
        return await self._persist(
            session,
            savepoint=True,
            event_type=event_type,
            user_id=user_id,
            resource_type="ai_subscription" if event_type in _AI_SUBSCRIPTION_ROW_EVENTS else "setting",
            resource_id=resource_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_ai_billing_change(
        self,
        session: AsyncSession,
        event_type: AuditEvent,
        user_id: int | None,
        details: dict[str, Any],
        resource_id: int | None = None,
        project_id: int | None = None,
        request: Request | None = None,
    ) -> SecurityAuditLog:
        """Log an AI billing account change, a payer or tax default change,
        an AI reimbursement claim step, or a spend budget change or alert.

        Written in the caller's transaction, in a savepoint, like
        :meth:`log_exchange_rate_change`.
        """
        if event_type not in _AI_BILLING_EVENTS:
            raise ValueError(f"Not an AI billing event: {event_type!r}")
        info = self.request_info(request) if request is not None else current_request_info()
        if event_type in _AI_BILLING_ACCOUNT_ROW_EVENTS:
            resource_type = "ai_billing_account"
        elif event_type in _AI_REIMBURSEMENT_CLAIM_EVENTS:
            resource_type = "ai_reimbursement_claim"
        elif event_type in _AI_SPEND_BUDGET_EVENTS:
            resource_type = "ai_spend_budget"
        else:
            resource_type = "setting"
        return await self._persist(
            session,
            savepoint=True,
            event_type=event_type,
            user_id=user_id,
            resource_type=resource_type,
            resource_id=resource_id,
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_ai_usage_change(
        self,
        session: AsyncSession,
        event_type: AuditEvent,
        user_id: int | None,
        details: dict[str, Any],
        resource_id: int | None = None,
        project_id: int | None = None,
        request: Request | None = None,
        resource_type: str = "ai_usage_entry",
    ) -> SecurityAuditLog:
        """Log an AI usage entry written for someone else, changed, excluded or deleted, or a cost recompute.

        Also an agent work activity reported for someone else (*resource_type* ``agent_work_activity``).

        Written in the caller's transaction, in a savepoint, like
        :meth:`log_exchange_rate_change`.
        """
        if event_type not in _AI_USAGE_EVENTS:
            raise ValueError(f"Not an AI usage event: {event_type!r}")
        info = self.request_info(request) if request is not None else current_request_info()
        return await self._persist(
            session,
            savepoint=True,
            event_type=event_type,
            user_id=user_id,
            resource_type=resource_type,
            resource_id=resource_id,
            project_id=project_id,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details=details,
        )

    async def log_hermes_event(
        self,
        session: AsyncSession,
        event_type: AuditEvent,
        *,
        user_id: int,
        agent_session_id: int,
        details: dict[str, Any],
        project_id: int | None = None,
    ) -> SecurityAuditLog:
        """Log one accepted Hermes event against its agent session.

        Written in the caller's transaction **without** a savepoint: the row
        is what the event is accepted for, so a failed write fails the request
        (5xx, which Hermes retries once) and takes the delivery record with it.
        """
        if event_type not in _HERMES_ACTIVITY_EVENTS:
            raise ValueError(f"Not a Hermes activity event: {event_type!r}")
        info = current_request_info()
        return await self._persist(
            session,
            event_type=event_type,
            user_id=user_id,
            project_id=project_id,
            agent_session_id=agent_session_id,
            details={"source": "hermes", **details},
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
        )

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    async def list_events(  # noqa: PLR0913
        self,
        session: AsyncSession,
        event_type: str | None = None,
        user_id: int | None = None,
        project_id: int | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        offset: int = 0,
        limit: int = 25,
        *,
        event_types: Sequence[str] | None = None,
        ip_address: str | None = None,
        agent_session_id: int | None = None,
        agent_session_ids: Sequence[int] | None = None,
        projectless_tools: Sequence[str] | None = None,
        projectless_sources: Sequence[str] | None = None,
        project_ids: Sequence[int] | None = None,
        names_login: str | None = None,
        user_ids: Sequence[int] | None = None,
        extra_conditions: Sequence[ColumnElement[bool]] = (),
    ) -> AuditPage:
        """Query audit logs with optional filters, newest first: one page and its capped count.

        The count stops one past ``max(AUDIT_LOG_COUNT_CAP, offset + limit)``
        (:func:`~specivo.services.audit_log_paging.capped_page`), so a page
        past the cap still has a next one.

        *extra_conditions* are added as they are (a caller's visibility rule).

        ``event_type`` and ``event_types`` both narrow the event type (a row
        must match each one given); an empty ``event_types`` matches nothing.
        ``after`` is inclusive and ``before`` exclusive; a time range lets
        PostgreSQL skip the partitions outside it. ``agent_session_id`` keeps
        the rows of one agent session, ``agent_session_ids`` those of any of
        several (an empty list matches nothing). With ``projectless_tools`` a
        ``project_id`` filter also keeps the rows that name no project, but
        only those of the MCP tools listed (``details.tool``): tools that act in
        no project at all, such as ``whoami``. Project-less rows of other tools
        can name issues or pages in projects the reader cannot see.
        ``projectless_sources`` keeps the project-less rows whose
        ``details.source`` is listed too: event receivers (``hermes``) whose
        rows hold metadata only and never name an issue or page.
        ``project_ids`` keeps the rows of any of several projects (an empty
        list matches nothing): a key a deleted or renamed project had.
        ``names_login`` keeps the rows whose details name that login
        (case-insensitive) as the target of an admin action or as the account
        a failed sign-in named: how a login no user has any more is found.
        ``user_ids`` widens ``names_login`` with the rows those users acted in
        (the account that had the login before a rename).
        """
        conditions: list[ColumnElement[bool]] = list(extra_conditions)
        if event_type is not None:
            conditions.append(SecurityAuditLog.event_type == event_type)
        if event_types is not None:
            conditions.append(SecurityAuditLog.event_type.in_(list(event_types)))
        if user_id is not None:
            conditions.append(SecurityAuditLog.user_id == user_id)
        if agent_session_id is not None:
            conditions.append(SecurityAuditLog.agent_session_id == agent_session_id)
        if agent_session_ids is not None:
            conditions.append(SecurityAuditLog.agent_session_id.in_(list(agent_session_ids)))
        if project_id is not None:
            conditions.append(project_rows_clause(project_id, projectless_tools, projectless_sources))
        if project_ids is not None:
            conditions.append(SecurityAuditLog.project_id.in_(list(project_ids)))
        if names_login is not None:
            named = _names_login_clause(names_login)
            conditions.append(or_(named, SecurityAuditLog.user_id.in_(list(user_ids))) if user_ids else named)
        if ip_address is not None:
            conditions.append(SecurityAuditLog.ip_address == ip_address)
        if after is not None:
            conditions.append(SecurityAuditLog.created_at >= after)
        if before is not None:
            conditions.append(SecurityAuditLog.created_at < before)

        stmt = page_statement(conditions, offset=offset, limit=limit)
        items = list((await session.execute(stmt)).scalars().all())
        return await capped_page(session, items, conditions, offset=offset, limit=limit)

    @staticmethod
    async def user_id_for_login(session: AsyncSession, login: str) -> int | None:
        """The id of the user with *login* (case-insensitive), or ``None``."""
        from specivo.models.user import User

        return await session.scalar(select(User.id).where(func.lower(User.login) == login.strip().lower()))

    @staticmethod
    async def user_for_login(session: AsyncSession, login: str) -> User | None:
        """The user with *login* (case-insensitive), or ``None``."""
        from specivo.models.user import User

        return await session.scalar(select(User).where(func.lower(User.login) == login.strip().lower()))

    @staticmethod
    async def project_for_key(session: AsyncSession, key: str) -> Project | None:
        """The project with *key* (case-insensitive), archived ones included, or ``None``."""
        from specivo.models.project import Project

        return await session.scalar(select(Project).where(func.upper(Project.key) == key.strip().upper()))

    @staticmethod
    async def login_is_named(session: AsyncSession, login: str) -> bool:
        """Whether any audit row names *login* in its details (see ``list_events``' ``names_login``).

        One query per half, each on its own index: with the two ORed under
        ``LIMIT 1`` PostgreSQL bets on finding a row early and reads the whole
        table when none names the login.
        """
        for clause in (_target_login_clause(login), _login_hint_clause(login)):
            if await session.scalar(select(SecurityAuditLog.id).where(clause).limit(1)) is not None:
                return True
        return False

    @staticmethod
    async def former_user_ids(session: AsyncSession, login: str) -> list[int]:
        """The ids of the accounts admin actions recorded under *login* (``target_user_id``), e.g. before a rename."""
        stmt = select(SecurityAuditLog.details["target_user_id"].astext).where(_target_login_clause(login)).distinct()
        ids = {int(v) for v in (await session.execute(stmt)).scalars().all() if v is not None and v.isdigit()}
        return sorted(ids)

    @staticmethod
    async def former_project_ids(session: AsyncSession, key: str) -> list[int]:
        """The ids of the projects that had *key* (case-insensitive) before they were deleted or renamed.

        Audit rows keep a project's id only, so a key no project has now is
        looked up in the deletion and key change events that recorded it.
        """
        wanted = key.strip().upper()
        stmt = (
            select(SecurityAuditLog.project_id)
            .where(
                SecurityAuditLog.project_id.is_not(None),
                or_(
                    and_(
                        SecurityAuditLog.event_type == AuditEvent.PROJECT_DELETED.value,
                        func.upper(SecurityAuditLog.details["project_key"].astext) == wanted,
                    ),
                    and_(
                        SecurityAuditLog.event_type == AuditEvent.PROJECT_KEY_RENAMED.value,
                        func.upper(SecurityAuditLog.details["old_key"].astext) == wanted,
                    ),
                ),
            )
            .distinct()
        )
        return sorted(pid for pid in (await session.execute(stmt)).scalars().all() if pid is not None)

    @staticmethod
    async def names_for(
        session: AsyncSession, logs: Sequence[SecurityAuditLog]
    ) -> tuple[dict[int, str], dict[int, str]]:
        """The logins of the users and the keys of the projects *logs* name, one query each.

        ``user_id`` and ``project_id`` are not foreign keys: a user or project
        deleted since is simply missing from the maps.
        """
        from specivo.models.project import Project
        from specivo.models.user import User

        user_ids = {log.user_id for log in logs if log.user_id is not None}
        project_ids = {log.project_id for log in logs if log.project_id is not None}
        logins: dict[int, str] = {}
        keys: dict[int, str] = {}
        if user_ids:
            rows = await session.execute(select(User.id, User.login).where(User.id.in_(user_ids)))
            logins = {row.id: row.login for row in rows}
        if project_ids:
            rows = await session.execute(select(Project.id, Project.key).where(Project.id.in_(project_ids)))
            keys = {row.id: row.key for row in rows}
        return logins, keys
