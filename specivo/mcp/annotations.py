"""Behaviour hints for every MCP tool: ``readOnlyHint``, ``destructiveHint``, ``idempotentHint``.

MCP clients use these hints to decide what they may do without asking. Hermes, for
example, replays only read-only tools after a dropped Streamable HTTP session, asks for
approval before any other tool of an untrusted server, and refuses them in cron jobs.
A client treats anything but an explicit ``readOnlyHint: true`` as a write, so a read
tool without hints costs an approval.

The table is the one place the classification lives. Each ``@mcp.tool`` in
``specivo.mcp.register`` passes ``annotations=TOOL_ANNOTATIONS["<name>"]``, and
``tests/unit/test_mcp_tool_annotations.py`` fails when a registered tool has no entry.

Rules:

- **read-only**: the tool never changes state (lists, shows, reads, search, reports).
- **destructive**: the tool can delete or irreversibly change existing data.
- **idempotent**: calling it again with the same arguments has no further effect
  (set or update by key, deletes, transitions that are refused when repeated).
- Tools with an ``op`` argument get the hints of their most dangerous op, since hints
  are static and cannot depend on arguments.
- ``openWorldHint`` is false everywhere: every tool acts on this instance only.
"""

from __future__ import annotations

from mcp.types import ToolAnnotations


def _read() -> ToolAnnotations:
    return ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    )


def _write(*, destructive: bool = False, idempotent: bool = False) -> ToolAnnotations:
    return ToolAnnotations(
        read_only_hint=False,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=False,
    )


_READ_ONLY = (
    "specivo_whoami",
    "specivo_agenda",
    "specivo_setup_guide",
    "specivo_list_projects",
    "specivo_list_issues",
    "specivo_list_lookups",
    "specivo_list_members",
    "specivo_list_comments",
    "specivo_list_relations",
    "specivo_list_tags",
    "specivo_list_versions",
    "specivo_list_version_issues",
    "specivo_list_sprints",
    "specivo_list_sprint_issues",
    "specivo_list_wiki_pages",
    "specivo_list_metadata_schemas",
    "specivo_list_recurring_patterns",
    "specivo_list_recurrence_occurrences",
    "specivo_show_issue",
    "specivo_issue_development",
    "specivo_search",
    "specivo_get_links",
    "specivo_context_pack",
    "specivo_resolve_refs",
    "specivo_who_knows",
    "specivo_knowledge_report",
    "specivo_read_wiki",
    "specivo_read_wiki_section",
    "specivo_ai_usage_report",
    "specivo_list_meetings",
    "specivo_show_meeting",
    "specivo_read_transcript",
    "specivo_list_conversations",
    "specivo_read_conversation",
    "specivo_conversation_report",
)

# Deletes, and changes that cannot be undone through the tools. Repeating one has no
# further effect (the second call finds nothing to delete or is refused).
_DESTRUCTIVE = (
    "specivo_delete_wiki",
    "specivo_delete_metadata_schema",
    "specivo_delete_version",
    "specivo_delete_tag",
    "specivo_delete_recurring_pattern",
    "specivo_remove_relation",
    # Ops add, remove, confirm, reject: a repeated add answers "already linked", a repeated remove finds
    # nothing, confirming or rejecting again changes nothing; remove deletes a link.
    "specivo_link",
    # Ops list, get, create, update, archive, restore, promote, merge: merge removes the merged concept for good.
    "specivo_glossary",
    "specivo_complete_sprint",
    # Removes an untouched issue already generated for the skipped occurrence.
    "specivo_skip_recurrence_occurrence",
    # Ops list, forget: forget deletes a remembered speaker label (a later hand mapping remembers it anew);
    # forgetting it again finds nothing.
    "specivo_series_speakers",
    # A delete event removes a message's text for good; the same events again are duplicates.
    "specivo_ingest_messages",
)

# Writes that leave the same state when repeated with the same arguments.
_IDEMPOTENT = (
    "specivo_update_issue",
    "specivo_move_issue",
    "specivo_replace_wiki_section",
    "specivo_update_wiki_metadata",
    "specivo_restore_wiki",
    "specivo_update_version",
    "specivo_update_tag",
    "specivo_update_sprint",
    "specivo_start_sprint",
    "specivo_update_recurring_pattern",
    "specivo_take_over_recurring_pattern",
    "specivo_update_metadata_schema",
    "specivo_add_relation",
    # Ops accept, dismiss: a decided suggestion is refused when decided again.
    "specivo_link_suggestion",
    # Ops get, add, remove, set: adding a tag twice or removing it twice changes nothing.
    "specivo_tag",
    # Ops list, get, update, exclude, include: none of them adds or deletes entries.
    "specivo_ai_usage",
    # Ops set, get: setting (or clearing) the same external id, parent and issue again changes nothing.
    "specivo_agent_session",
    # Ops list, count, read, done, read_all: marking read or done again changes nothing more.
    "specivo_notifications",
    "specivo_update_meeting",
    # Ops list, map: mapping a label to the same person again changes nothing.
    "specivo_meeting_speakers",
    # Ops list, map: as above.
    "specivo_conversation_people",
    # Dismissing the same finding again stores the same fingerprint (only the time moves).
    "specivo_dismiss_finding",
)

# Writes that add something or apply a relative change each time they run.
_ADDITIVE = (
    "specivo_create_issue",
    "specivo_create_wiki",
    "specivo_create_tag",
    "specivo_create_version",
    "specivo_create_sprint",
    "specivo_create_metadata_schema",
    "specivo_create_recurring_pattern",
    "specivo_create_meeting",
    # Ops list, get, create, update, supersede, link, unlink: create adds a decision every time; an
    # unlinked link can be made again and a superseded decision set back, so nothing is lost for good.
    "specivo_decisions",
    # Ops link, unlink, create_issue, decision, action_item: a repeated link answers "already
    # linked", but create_issue adds an issue every time. An unlinked link can be made again.
    "specivo_link_passage",
    # Ops list, mark, link, create_issue, assign, dismiss, reopen: create_issue adds an issue every time;
    # a dismissed request can be reopened. suggest adds suggestions, accept_suggestion marks or dismisses.
    "specivo_conversation_requests",
    # Ops list, propose, accept, reject: propose adds proposals every time; accept creates an object
    # once (a repeat is already_decided); nothing is deleted.
    "specivo_meeting_proposals",
    "specivo_add_comment",
    "specivo_append_wiki",
    # dry_run=false moves issues by a plan; a repeat finds the dates changed and is refused (plan_changed).
    "specivo_reschedule",
    # Search-and-replace of the first occurrence: a repeat can hit the next one.
    "specivo_edit_description",
    "specivo_edit_wiki",
    "specivo_log_time",
    "specivo_log_ai_usage",
    # Ops get, start, stop, discard: start and stop log time.
    "specivo_timer",
    # Ops get, set, delete, append, remove: append grows the list on every call. A
    # deleted key can be set again, so the tool is not destructive.
    "specivo_metadata",
    # Ops list, create, update, deactivate: create adds an account; nothing is ever
    # deleted (a deactivated account is switched on again with update).
    "specivo_ai_billing_accounts",
)

# Ops list, presets, add, update, end, delete, members, add_member, end_member,
# remove_member: add and add_member are not idempotent, and delete and
# remove_member remove a plan or a seat for good, together with its share of past
# spend reports.
# Ops list, get, create, refresh, submit, withdraw, approve, reject, paid, delete, export:
# create adds a claim, and delete removes a draft or rejected one for good.
# Ops list, create, update, delete: create sets a budget, and delete removes it with its
# alert history for good.
# A transcript import (dry_run=false) adds passages; mode='replace' deletes the transcript it replaces.
# Ops edit, split, merge, delete: a split adds a passage each time, and delete and merge
# remove one (its text stays only in the transcript's history).
# Ops status, transcribe, convert: each start sends the recording again; a conversion with
# replace_original deletes the original recording once its copy is stored.
_ADDITIVE_AND_DESTRUCTIVE = (
    "specivo_import_transcript",
    "specivo_meeting_speech",
    "specivo_edit_passage",
    "specivo_ai_subscriptions",
    "specivo_ai_reimbursement_claims",
    "specivo_ai_spend_budgets",
)


TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    **{name: _read() for name in _READ_ONLY},
    **{name: _write(destructive=True, idempotent=True) for name in _DESTRUCTIVE},
    **{name: _write(idempotent=True) for name in _IDEMPOTENT},
    **{name: _write() for name in _ADDITIVE},
    **{name: _write(destructive=True) for name in _ADDITIVE_AND_DESTRUCTIVE},
}
