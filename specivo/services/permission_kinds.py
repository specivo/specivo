"""What each project permission is for: reading, writing, or writing and gating a read too.

An agent working for a person never exceeds that person
(``acting_principal.read_binding``). How the person is checked depends on
what the permission is for, so every ``Permission`` is classified here by
hand, and ``tests/unit/test_permission_kinds.py`` fails when a new one is
added without a kind:

- ``READ``: it lets its holder see something. ``check_permission`` and
  ``projects_granting`` grant it to an agent only while its person holds it
  too, wherever it is checked (``permission_service._person_reads``).
- ``WRITE``: it lets its holder change something, and no read is gated on
  it. Every write path checks the person (``acting_principal.require``,
  ``agent_write_guard``), with its own audited 403.
- ``WRITE_GATING_READS``: a write permission that some reads are gated on
  as well (a project's webhooks, repository integrations, agent sessions,
  search and link graph status, metadata schemas; the wiki trash; why a
  recurring occurrence was skipped; the similar issues of the new issue
  form; the speech service's details of a meeting's jobs). Its writes are checked like ``WRITE``; each of its reads
  checks the person through ``agent_read_guard``. A read may only be gated
  on a ``READ`` or ``WRITE_GATING_READS`` permission: ``agent_read_guard``
  refuses a ``WRITE`` one outright, so gating a new read on a write
  permission means moving it here, where a review sees it.

A flag that marks what its reader may change (the timeline's draggable rows,
the scheduling preview, on ``edit_issues``) is not such a read: it shows
nothing more, and it checks the person by hand as the write it prepares will.
Those permissions stay ``WRITE`` (ADR 0004).

The kind is about what a permission grants, not about its name: a
permission called ``view_*`` that also gated a write, or a read permission
named otherwise, is classified by what the code does with it.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from specivo.services.permission_service import Permission


class PermissionKind(StrEnum):
    """What a permission is for (module docstring)."""

    READ = "read"
    WRITE = "write"
    WRITE_GATING_READS = "write_gating_reads"


P = Permission
R = PermissionKind.READ
W = PermissionKind.WRITE
WR = PermissionKind.WRITE_GATING_READS

#: Every permission and its kind, reviewed one by one. The reads a
#: ``WRITE_GATING_READS`` permission gates are named in its comment.
PERMISSION_KINDS: Mapping[Permission, PermissionKind] = MappingProxyType(
    {
        # --- Issues ---
        P.VIEW_ISSUES: R,
        # The similar issues of the new issue form (REST), together with view_issues on each issue.
        P.ADD_ISSUES: WR,
        P.EDIT_ISSUES: W,
        P.DELETE_ISSUES: W,
        P.ADD_ISSUE_NOTES: W,
        P.EDIT_OWN_NOTES: W,
        P.EDIT_NOTES: W,
        P.DELETE_OWN_NOTES: W,
        P.DELETE_NOTES: W,
        P.MANAGE_ISSUE_RELATIONS: W,
        P.MANAGE_SUBTASKS: W,
        P.VIEW_PRIVATE_NOTES: R,
        P.SET_ISSUES_PRIVATE: W,
        P.VIEW_PRIVATE_ISSUES: R,
        P.MANAGE_DECISIONS: W,
        # A client's notes (client_access.manageable).
        P.MANAGE_CLIENTS: WR,
        # --- Project management ---
        P.MANAGE_MEMBERS: W,
        P.MANAGE_VERSIONS: W,
        P.MANAGE_SPRINTS: W,
        # Why the generator skipped a pattern's occurrence (REST and MCP occurrence lists).
        P.MANAGE_RECURRING_TASKS: WR,
        # --- Wiki ---
        P.VIEW_WIKI: R,
        P.MANAGE_WIKI: W,
        # The wiki trash (REST), together with view_wiki.
        P.DELETE_WIKI_PAGES: WR,
        # How many items a glossary term would match (glossary_access.require_manage_read).
        P.MANAGE_GLOSSARY: WR,
        # --- Meetings ---
        P.VIEW_MEETINGS: R,
        # The speech service's details of a meeting's jobs (error text, warnings, models) in the REST status
        # and the MCP tool (speech.job_status.sees_service_details).
        P.MANAGE_MEETINGS: WR,
        P.DELETE_MEETINGS: W,
        # --- Conversations ---
        P.VIEW_CONVERSATIONS: R,
        P.MANAGE_CONVERSATIONS: W,
        P.INGEST_CONVERSATIONS: W,
        P.DELETE_CONVERSATIONS: W,
        # --- Time tracking ---
        P.VIEW_TIME_ENTRIES: R,
        P.LOG_TIME: W,
        P.MANAGE_TIME_ENTRIES: W,
        # --- AI usage ---
        P.VIEW_AI_USAGE: R,
        P.LOG_AI_USAGE: W,
        P.MANAGE_AI_USAGE: W,
        P.LOG_AI_USAGE_FOR_OTHERS: W,
        # --- Admin ---
        # Webhooks and their delivery log, repository integrations and their
        # deliveries, a project's and an issue's agent sessions and API client
        # windows, the project's computed metadata, its concept extraction,
        # link graph and search status, metadata schemas and presets; redacted
        # transcript text (a signed-in session only, never an agent).
        P.MANAGE_PROJECT: WR,
    }
)


def kind_of(permission: str | Permission) -> PermissionKind:
    """The kind of *permission*; ``ValueError`` for a key that is not a ``Permission``."""
    return PERMISSION_KINDS[Permission(str(permission))]


def binds_every_check(permission: str | Permission) -> bool:
    """Whether every check of *permission* binds an agent to its person (``READ``).

    A key that is not a ``Permission`` binds too: fail closed.
    """
    try:
        return kind_of(permission) is PermissionKind.READ
    except ValueError, KeyError:
        return True
