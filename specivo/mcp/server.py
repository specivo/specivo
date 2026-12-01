"""MCP server -- exposes Specivo tools over MCP protocol.

Authentication happens in two layers (see ``mcp.auth``):

1. Transport layer: ``SpvTokenVerifier`` validates the Bearer key on
   every HTTP request and stashes the raw key in a contextvar.
2. Tool layer: ``_get_session_and_user`` re-authenticates the raw key
   on **every** tool call, ensuring revoked / expired keys are blocked
   instantly -- even within a long-lived SSE session.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from importlib.metadata import version as _pkg_version
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from specivo.core.database import get_session_factory
from specivo.core.exceptions import AppError
from specivo.mcp.ai_billing_account_tools import _ai_billing_accounts
from specivo.mcp.ai_reimbursement_claim_tools import _ai_reimbursement_claims
from specivo.mcp.ai_spend_budget_tools import _ai_spend_budgets
from specivo.mcp.ai_subscription_tools import SubscriptionPeriod, _ai_subscriptions
from specivo.mcp.ai_usage_tools import _ai_usage, _ai_usage_report, _log_ai_usage
from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.auth import authenticate_mcp_tool
from specivo.mcp.client_context import (
    ClientInfoMiddleware,
    agent_session_id_var,
    mcp_api_key_id_var,
    mcp_client_var,
    mcp_connection_var,
)
from specivo.mcp.compact_server import SpecivoMCPServer
from specivo.mcp.docs import generate_setup_guide
from specivo.mcp.tools.agent_sessions import LIST_LIMIT, LIST_LIMIT_MAX, _agent_session
from specivo.mcp.tools.comments import _add_comment, _list_comments
from specivo.mcp.tools.issues import (
    _create_issue,
    _edit_description,
    _issue_development,
    _list_issues,
    _move_issue,
    _show_issue,
    _update_issue,
)
from specivo.mcp.tools.links import _get_links, _link_suggestion
from specivo.mcp.tools.lookups import _list_lookups, _list_members, _list_projects, _whoami
from specivo.mcp.tools.metadata import (
    _create_metadata_schema,
    _delete_metadata_schema,
    _list_metadata_schemas,
    _metadata,
    _update_metadata_schema,
)
from specivo.mcp.tools.notifications import _notifications
from specivo.mcp.tools.recurring import (
    _create_recurring_pattern,
    _delete_recurring_pattern,
    _list_recurrence_occurrences,
    _list_recurring_patterns,
    _skip_recurrence_occurrence,
    _update_recurring_pattern,
)
from specivo.mcp.tools.relations import _add_relation, _list_relations, _remove_relation
from specivo.mcp.tools.search import _search
from specivo.mcp.tools.sprints import (
    _complete_sprint,
    _create_sprint,
    _list_sprint_issues,
    _list_sprints,
    _start_sprint,
    _update_sprint,
)
from specivo.mcp.tools.tags import _create_tag, _delete_tag, _list_tags, _tag, _update_tag
from specivo.mcp.tools.time_tracking import _log_time, _timer
from specivo.mcp.tools.versions import (
    _create_version,
    _delete_version,
    _list_version_issues,
    _list_versions,
    _update_version,
)
from specivo.mcp.tools.wiki import (
    _append_wiki,
    _create_wiki,
    _delete_wiki,
    _edit_wiki,
    _list_wiki_pages,
    _read_wiki,
    _read_wiki_section,
    _replace_wiki_section,
    _restore_wiki,
    _update_wiki_metadata,
)
from specivo.mcp.toolsets import ToolsetMiddleware
from specivo.services.agent_session_service import CLIENT_TYPE_MCP, AgentSessionService
from specivo.services.api_key_scope import activate_api_key_scope, end_scope_context, start_scope_context

logger = logging.getLogger(__name__)

mcp = SpecivoMCPServer(
    "specivo",
    version=_pkg_version("specivo"),
    middleware=[ClientInfoMiddleware(), ToolsetMiddleware()],
    instructions=(
        "Specivo -- self-hosted platform for project tracking, knowledge base, and AI-safe automation. "
        "Call specivo_setup_guide() to get the full agent configuration guide, "
        "or read the specivo://docs/agent-setup resource. "
        "Tools come in toolsets (core by default; planning, recurring, admin, ai-spend on request): "
        "add ?toolsets=core,planning (or ?toolsets=all) to the MCP URL to load more. "
        "Tool descriptions are short: specivo_setup_guide(tool='<name>') returns a tool's full help. "
        "Issue descriptions, comments and wiki pages are Markdown; a ```mermaid fenced block renders "
        "as a diagram, so draw flows, sequences and structures with Mermaid instead of ASCII art."
    ),
)


_agent_session_svc = AgentSessionService()


@asynccontextmanager
async def _get_session_and_user() -> AsyncGenerator[tuple]:
    """Open a DB session, re-authenticate, and track AgentSession.

    The raw key was stashed by ``SpvTokenVerifier`` at transport level.
    Here we re-validate it against the DB on every tool call so that
    key revocation, expiry, or user deactivation takes effect immediately.

    The ``AgentSession`` of the calling connection (``mcp_connection_var``;
    one per MCP connection, so two clients sharing a key never share one) is
    found or started, named after the calling client (``mcp_client_var``),
    and its id is published in
    ``agent_session_id_var`` for the tool call, so a tool can record the
    issue the agent is working on (``record_working_issue``).

    The session is committed on clean exit and rolled back on error.

    Any failure is re-raised as ``ToolError`` (see ``_to_tool_error``) so
    the client receives ``Error executing tool <name>: <message>`` as an
    ``isError`` result. The SDK only forwards the message of a
    ``ToolError``; other exceptions would reach the client as a bare
    "Error executing tool", hiding actionable errors such as
    "Wiki page 'x' not found".
    """
    factory = get_session_factory()
    # Roles are cached in session.info, so each tool call's new session starts clean.
    # The key's project limit holds for this tool call only: every access
    # decision reads it from the context (specivo.services.api_key_scope),
    # and it is dropped again when the call ends.
    scope_token = start_scope_context()
    try:
        async with factory() as session:
            try:
                user, api_key = await authenticate_mcp_tool(session)
                await activate_api_key_scope(session, api_key)
                # Track the agent session, named after the calling client
                # (ClientInfoMiddleware), so tools can record its issue.
                # A savepoint, so a failure cannot poison the tool's transaction.
                agent_session_id: int | None = None
                savepoint = await session.begin_nested()
                try:
                    agent_session = await _agent_session_svc.get_or_create_session(
                        session,
                        api_key.id,
                        user.id,
                        client=mcp_client_var.get(),
                        connection=mcp_connection_var.get(),
                        client_type=CLIENT_TYPE_MCP,
                    )
                    await savepoint.commit()
                    agent_session_id = agent_session.id
                except Exception:
                    if savepoint.is_active:
                        await savepoint.rollback()
                    logger.debug("AgentSession tracking failed", exc_info=True)
                session_token = agent_session_id_var.set(agent_session_id)
                key_token = mcp_api_key_id_var.set(api_key.id)
                try:
                    yield session, user
                finally:
                    mcp_api_key_id_var.reset(key_token)
                    agent_session_id_var.reset(session_token)
                await session.commit()
            except Exception as exc:
                await session.rollback()
                raise _to_tool_error(exc) from exc
    finally:
        end_scope_context(scope_token)


_INTERNAL_TOOL_ERROR = "Internal error while executing tool"


def _to_tool_error(exc: Exception) -> ToolError:
    """Map a tool failure to the ``ToolError`` the client sees.

    Only expected, user-facing errors (``AppError`` subclasses and
    ``ValueError`` raised by argument checks) forward their message.
    Anything else is logged server-side and reported generically, so SQL,
    file paths or other internal state never reach the MCP client.
    """
    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, AppError | ValueError):
        return ToolError(str(exc))
    logger.exception("MCP tool failed with an unexpected error")
    return ToolError(_INTERNAL_TOOL_ERROR)


# ---------------------------------------------------------------------------
# MCP Resource
# ---------------------------------------------------------------------------


@mcp.resource(
    "specivo://docs/agent-setup",
    name="agent-setup",
    title="Specivo Agent Setup Guide",
    description=(
        "Dynamic setup guide for AI agents: key concepts, tool overview, standard workflows, and anti-patterns."
    ),
    mime_type="text/markdown",
)
async def agent_setup_resource() -> str:
    """Return the agent setup guide as an MCP resource."""
    return generate_setup_guide(fmt="generic", mcp_server=mcp)


def _tool_help_or_error(name: str) -> str:
    """The full help of tool *name*; ``ToolError`` naming the known tools when there is none."""
    text = mcp.tool_help(name.strip())
    if text is None:
        known = ", ".join(sorted(tool.name for tool in mcp._tool_manager.list_tools()))
        raise ToolError(f"Unknown tool '{name}'. Known tools: {known}")
    return text


@mcp.resource(
    "specivo://docs/tools/{name}",
    name="tool-help",
    title="Specivo Tool Help",
    description="Full help of one Specivo MCP tool: its toolset, full description and parameter docs.",
    mime_type="text/markdown",
)
async def tool_help_resource(name: str) -> str:
    """Return the full help of tool *name* as an MCP resource."""
    return _tool_help_or_error(name)


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_whoami"],
    summary=(
        "Your own identity: user_id, login, display name, admin flag. Call it for your user_id before self-assigning "
        "(assigned_to_id)."
    ),
)
async def specivo_whoami() -> str:
    """Return the authenticated user's identity.

    Returns user_id, login, display_name, email, is_admin, and status.
    Call this to discover your own user_id for self-assignment.
    """
    async with _get_session_and_user() as (session, user):
        return await _whoami(session, user)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_projects"],
    summary=(
        "List the projects you can see: key, name, status. Project keys (e.g. ACME) are what other tools take as "
        "project_key."
    ),
)
async def specivo_list_projects(
    offset: Annotated[int, Field(description="Number of projects to skip (pagination).", ge=0)] = 0,
    limit: Annotated[int, Field(description="Max projects to return (1-100).", ge=1, le=100)] = 25,
) -> str:
    """List all projects visible to the authenticated user.

    Returns project key, name, and status (active/archived).
    """
    async with _get_session_and_user() as (session, user):
        return await _list_projects(session, user, offset, limit)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_issues"],
    summary=(
        "List a project's issues (tags shown inline). Filters: status ('open' default, 'closed', 'all', a status name "
        "or id), sprint_id, metadata_filters ['key=value'], parent_ref, assignee (login, 'me', 'none'), tag, release "
        "(version name or 'none'). An unknown filter value is an error."
    ),
    params={
        "status": "'open' (default), 'closed', 'all', a status name or a status id.",
        "sort": "field:direction, e.g. 'created_at:desc'.",
        "sprint_id": "Sprint ID from specivo_list_sprints.",
        "metadata_filters": "['key=value', ...], AND-combined; keys from specivo_list_metadata_schemas.",
        "parent_ref": "Only direct children of this issue, e.g. ACME-12.",
        "assignee": "Login, user id, 'me' or 'none'.",
        "tag": "Tag name or id.",
        "release": "Version name or id, or 'none'.",
    },
)
async def specivo_list_issues(  # noqa: PLR0913
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    status: Annotated[
        str,
        Field(
            description=(
                "Filter: 'open' (any non-closed status), 'closed' (any closed "
                "status), 'all', a status name such as 'In Progress' "
                "(case-insensitive), or a numeric status id. An unknown name "
                "is rejected with an error, never ignored."
            ),
        ),
    ] = "open",
    sort: Annotated[str, Field(description="Sort field:direction, e.g. 'created_at:desc'.")] = "created_at:desc",
    offset: Annotated[int, Field(description="Number of issues to skip (pagination).", ge=0)] = 0,
    limit: Annotated[int, Field(description="Max issues to return (1-100).", ge=1, le=100)] = 25,
    sprint_id: Annotated[
        int | None,
        Field(
            description=(
                "Filter to issues in this sprint. Use specivo_list_sprint_issues "
                "for sprint-specific listings with more fields."
            ),
        ),
    ] = None,
    metadata_filters: Annotated[
        list[str] | None,
        Field(
            default=None,
            description=(
                "Filter by metadata as 'key=value' strings, e.g. "
                "['component=frontend', 'priority-tag=p0']. AND-combined. Each "
                "pair matches when the metadata value at *key* equals *value* "
                "(scalar) or when the array stored at *key* contains *value*. "
                "Discover available keys via specivo_list_metadata_schemas."
            ),
        ),
    ] = None,
    parent_ref: Annotated[
        str | None,
        Field(description="Only the direct children of this issue (display key, e.g. ACME-12)."),
    ] = None,
    assignee: Annotated[
        str | None,
        Field(
            description=(
                "Only issues assigned to this person: a login or numeric user id of someone issues in "
                "the project can be assigned to, 'me' (you), or 'none' (unassigned)."
            ),
        ),
    ] = None,
    tag: Annotated[
        str | None,
        Field(description="Only issues with this tag: a tag name (case-insensitive) or numeric tag id."),
    ] = None,
    release: Annotated[
        str | None,
        Field(
            description=(
                "Only issues targeting this release: a version name (case-insensitive; versions shared "
                "with the project count) or numeric version id, or 'none' (no release)."
            ),
        ),
    ] = None,
) -> str:
    """List issues for a project with filtering and sorting.

    Use status='open' (default) for active issues, 'all' for everything.
    Pass sprint_id to narrow the results to a single sprint.
    Pass metadata_filters to narrow by JSONB metadata (e.g. component=frontend).
    Pass parent_ref to list only the direct children of that issue that belong
    to this project.
    Pass assignee, tag or release to narrow like the issue list's filters. An
    unknown name or id is an error naming the argument, never an empty list.
    Each issue line carries its tags as '[tags: a, b]' when it has any, so no
    follow-up specivo_tag(op='get') call is needed, and its hours as
    '[hours: est 4h, orig 4h, rem 2h, spent 1.5h]' (only the values it has).
    A 'Hours (N issues): estimated ..., original ..., remaining ..., spent ...'
    line under the header totals every issue matching the filters, not just
    this page. Spent is people's logged time (as the issue page's "Time
    logged"), shown only with the view_time_entries permission.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_issues(
            session,
            user,
            project_key,
            status,
            sort,
            offset,
            limit,
            sprint_id,
            metadata_filters,
            parent_ref,
            assignee=assignee,
            tag=tag,
            release=release,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_show_issue"],
    summary=(
        "Show an issue (ACME-12): fields, description, parent/children, tags, commits, PRs, links and relations. "
        "metadata_only=true skips the body; search= returns one section of the description."
    ),
)
async def specivo_show_issue(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12. Never pass a numeric ID.")],
    metadata_only: Annotated[bool, Field(description="If true, skip description body to save tokens.")] = False,
    search: Annotated[str | None, Field(description="Return only the description section matching this text.")] = None,
) -> str:
    """Show full issue details including description, tags, linked commits and pull requests.

    ``Parent: REF subject`` names the parent issue and ``Children: REF, ...``
    the direct children; both are left out when there are none (or none you
    may see).
    Commits pushed to a repository connected to the project that reference the
    issue are listed as ``Commits: N`` followed by the newest ten (short SHA,
    first line, branch, URL) and "... and N more" beyond that. Pull/merge
    requests that reference it follow as ``Pull requests: N``, open ones
    first: number, state (``open``, ``draft``, ``merged``, ``closed``, plus
    ``closing`` when it says it fixes the issue), title, source branch, URL.
    ``Links to:`` and ``Linked from:`` list the issues, wiki pages and
    attachments the issue's description and comments link to and the issues,
    comments and wiki pages that link to it; ``Related:`` lists its relations
    and ``Broken links:`` targets that do not exist. Only items you may see are
    listed, at most 20 per line. These lines are the issue's neighbours in the
    link graph; specivo_get_links is the link graph tool for more, a second
    hop or filters.
    A ``Development:`` line then sums up reviews, CI, deployments and releases
    when there are any; use specivo_issue_development for the details.
    ``Agent time: 54 min wall clock, 1 h 12 min summed (measured)`` gives the
    measured agent time of the issue and its sub-issues, from the AI usage
    entries you may read: wall clock is the union of the active spans
    (parallel agents count once), summed adds every agent; "partly measured"
    when some entries have no measured time. Left out when nothing is measured.
    ``Estimated hours:``, ``Original estimate hours:`` and ``Remaining
    estimate hours:`` give the estimates the issue has (a zero estimated
    hours counts as none). ``Spent hours: 1.5h (people's logged time)`` is
    the issue page's "Time logged": people's time entries on the issue that
    you may read, without agent-logged entries or measured agent time; shown
    only with the view_time_entries permission.
    Use metadata_only=true to skip the description body and save tokens
    (tags, commits, pull requests and links are still included).
    Use search= to extract only the section containing specific text.
    """
    async with _get_session_and_user() as (session, user):
        return await _show_issue(session, user, issue_ref, metadata_only, search)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_issue_development"],
    summary=(
        "An issue's development activity as JSON: commits, PRs/MRs, reviews, CI, deployments, releases; a summary and a"
        " paged timeline (kinds=, limit=, offset=)."
    ),
    params={
        "kinds": "Subset of: commit, pull_request, review, ci, deployment, release.",
    },
)
async def specivo_issue_development(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12. Never pass a numeric ID.")],
    kinds: Annotated[
        list[str] | None,
        Field(
            description=(
                "Timeline kinds to include; all when omitted: commit, pull_request, review, ci, deployment, release."
            )
        ),
    ] = None,
    limit: Annotated[int, Field(description="Timeline entries per page (1-200).", ge=1, le=200)] = 50,
    offset: Annotated[int, Field(description="Timeline entries to skip, for the next page.", ge=0, le=10_000)] = 0,
) -> str:
    """Development activity of an issue as JSON: the same document as GET /api/v1/issues/{ref}/development/.

    Holds the linked commits, pull/merge requests and branches; reviews (one
    verdict per reviewer); CI runs (GitHub checks and Actions, GitLab
    pipelines and jobs) and deployments of the issue's commits, pull requests
    and branches, each deployment with its environment type (development,
    testing, staging, production, or null); and the tags/releases it was
    released in, with the project version of the same name when there is one.
    ``summary`` has counts per kind and one combined status per kind (pull
    requests open/merged/closed, reviews, CI failing/running/passing), the
    latest deployment per environment type and the releases.
    ``timeline`` is everything in one list, newest first, filtered by
    ``kinds`` and paged with ``offset``/``limit`` (``total_count``).
    You see it only when you may see the issue.
    """
    async with _get_session_and_user() as (session, user):
        return await _issue_development(session, user, issue_ref, kinds, limit, offset)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_create_issue"],
    summary=(
        "Create an issue. tracker_id/status_id/priority_id come from specivo_list_lookups, assigned_to_id from "
        "specivo_list_members (or specivo_whoami), fixed_version_id from specivo_list_versions. Can set metadata, tags "
        "and parent_ref (sub-issue) in the same call; an invalid one creates nothing."
    ),
    params={
        "metadata": "Metadata {key: value}, checked against the project's schemas.",
        "is_private": "Omit for the tracker default; needs set_issues_private.",
        "parent_ref": "Parent issue key, e.g. ACME-12, for a sub-issue.",
        "tags": "Tag names; existing names reused, new ones created.",
        "estimated_hours": "Decimal hours, e.g. 1.5; the same for the other two estimates.",
        "original_estimate_hours": "",
        "remaining_estimate_hours": "",
    },
)
async def specivo_create_issue(  # noqa: PLR0913
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    tracker_id: Annotated[int, Field(description="Tracker ID from specivo_list_lookups (e.g. 1=Bug, 2=Feature).")],
    subject: Annotated[str, Field(description="Issue title/subject line.")],
    description: Annotated[str, Field(description="Markdown body. Can be empty.")] = "",
    status_id: Annotated[
        int | None, Field(description="Status ID from list_lookups. Defaults to tracker default.")
    ] = None,
    priority_id: Annotated[
        int | None, Field(description="Priority ID from list_lookups. Defaults to system default.")
    ] = None,
    assigned_to_id: Annotated[
        int | None, Field(description="User ID from list_members. Use whoami for self-assign.")
    ] = None,
    fixed_version_id: Annotated[int | None, Field(description="Version ID from list_versions.")] = None,
    sprint_id: Annotated[int | None, Field(description="Sprint ID from list_sprints.")] = None,
    metadata: Annotated[
        dict | None,
        Field(
            description=(
                "Custom metadata key→value map, set atomically at creation "
                "(no separate specivo_metadata call needed). Project-derived "
                "(computed) keys are ignored — they cannot be set by clients."
            )
        ),
    ] = None,
    is_private: Annotated[
        bool | None,
        Field(
            description=(
                "Omit to use the tracker's private-by-default setting. "
                "Overriding it needs the set_issues_private permission."
            )
        ),
    ] = None,
    parent_ref: Annotated[
        str | None,
        Field(
            description=("Parent issue's display key, e.g. ACME-12, to create a sub-issue. Omit for a top-level issue.")
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Field(
            description=(
                "Tag names to apply at creation, e.g. ['backend', 'needs-review'] "
                "(same rules as specivo_tag op='add': existing names are reused "
                "case-insensitively, missing ones are created; at most 100 names "
                "of up to 64 characters). Check specivo_list_tags first."
            )
        ),
    ] = None,
    estimated_hours: Annotated[
        float | None,
        Field(description="Estimated hours, decimal (1.5 = 1 h 30 min); 0 clears it; omit for none.", ge=0),
    ] = None,
    original_estimate_hours: Annotated[
        float | None,
        Field(description="Original estimate in decimal hours; 0 clears it; omit for none.", ge=0),
    ] = None,
    remaining_estimate_hours: Annotated[
        float | None,
        Field(description="Remaining estimate in decimal hours; 0 clears it; omit for none.", ge=0),
    ] = None,
) -> str:
    """Create a new issue in a project.

    Call specivo_list_lookups first to get valid tracker_id and priority_id.
    Call specivo_list_members to find user IDs for assignment.
    Pass parent_ref to make the new issue a child of an existing one (the
    parent may be in another project you can see). A parent that is unknown
    or that you may not see, or one that would exceed the hierarchy depth
    limit, returns an error and nothing is created.
    Pass tags to tag the issue in the same call; invalid names return an
    error and nothing is created.
    An issue created in an in-progress status or assigned to you becomes the
    issue this agent session works on (an AI usage attribution hint).
    estimated_hours, original_estimate_hours and remaining_estimate_hours set
    the issue's built-in estimates (the issue page's Estimated, Original
    estimate and Remaining estimate) in decimal hours; never store estimates
    in metadata. Each is set only as given: the original estimate is not
    filled from estimated_hours (the issue page does not do that either).
    """
    async with _get_session_and_user() as (session, user):
        return await _create_issue(
            session,
            user,
            project_key,
            tracker_id,
            subject,
            description,
            status_id,
            priority_id,
            assigned_to_id,
            fixed_version_id,
            sprint_id,
            metadata,
            is_private,
            parent_ref,
            tags,
            estimated_hours,
            original_estimate_hours,
            remaining_estimate_hours,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_update_issue"],
    summary=(
        "Update an issue (ACME-12); pass only the fields to change. IDs from specivo_list_lookups / "
        "specivo_list_members / specivo_list_versions / specivo_list_sprints. notes adds a journal comment. parent_ref "
        "re-parents ('' = top-level). Prefer specivo_edit_description for description patches."
    ),
    params={
        "parent_ref": "New parent key; '' makes it top-level; omit to keep.",
        "description": "Full replacement; prefer specivo_edit_description.",
        "estimated_hours": "Decimal hours, e.g. 1.5; 0 clears. The same for the other two estimates.",
        "original_estimate_hours": "",
        "remaining_estimate_hours": "",
    },
)
async def specivo_update_issue(  # noqa: PLR0913
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
    subject: Annotated[str | None, Field(description="New subject line.")] = None,
    description: Annotated[
        str | None, Field(description="Full replacement. Prefer edit_description for patches.")
    ] = None,
    status_id: Annotated[int | None, Field(description="Status ID from list_lookups.")] = None,
    priority_id: Annotated[int | None, Field(description="Priority ID from list_lookups.")] = None,
    assigned_to_id: Annotated[int | None, Field(description="User ID from list_members.")] = None,
    done_ratio: Annotated[int | None, Field(description="Completion percentage (0-100).")] = None,
    notes: Annotated[str | None, Field(description="Journal note (appears in issue history).")] = None,
    fixed_version_id: Annotated[int | None, Field(description="Version ID from list_versions.")] = None,
    sprint_id: Annotated[int | None, Field(description="Sprint ID from list_sprints.")] = None,
    parent_ref: Annotated[
        str | None,
        Field(
            description=(
                "New parent's display key, e.g. ACME-12. Empty string '' to make the "
                "issue top-level. Omit (None) to leave the parent unchanged."
            )
        ),
    ] = None,
    estimated_hours: Annotated[
        float | None,
        Field(description="Estimated hours, decimal (1.5 = 1 h 30 min); 0 clears it; omit to keep.", ge=0),
    ] = None,
    original_estimate_hours: Annotated[
        float | None,
        Field(description="Original estimate in decimal hours; 0 clears it; omit to keep.", ge=0),
    ] = None,
    remaining_estimate_hours: Annotated[
        float | None,
        Field(description="Remaining estimate in decimal hours; 0 clears it; omit to keep.", ge=0),
    ] = None,
) -> str:
    """Update an issue. Lock version is handled automatically.

    Only pass fields you want to change; others remain unchanged.
    For description patches, prefer specivo_edit_description instead.
    parent_ref re-parents the issue (its children move with it). An unknown
    parent or one you may not see, a parent that is the issue itself or one
    of its descendants (a cycle), or one that would exceed the hierarchy
    depth limit returns an error and nothing is changed.
    An issue that ends up in progress and assigned to you becomes the issue
    this agent session works on, even when the call changes nothing.
    estimated_hours, original_estimate_hours and remaining_estimate_hours set
    the issue's built-in estimates in decimal hours (needs edit_issues, as on
    the issue page); 0 clears one, a negative value is refused. Values are
    rounded to 0.01 h. 0 clears all three, but an original or remaining
    estimate stored as 0 (from the issue page) is shown as 0h. Each changes
    only when given (the original estimate is never filled from
    estimated_hours), and every change is recorded in the issue's history.
    """
    async with _get_session_and_user() as (session, user):
        return await _update_issue(
            session,
            user,
            issue_ref,
            subject,
            description,
            status_id,
            priority_id,
            assigned_to_id,
            done_ratio,
            notes,
            fixed_version_id,
            sprint_id,
            parent_ref,
            estimated_hours,
            original_estimate_hours,
            remaining_estimate_hours,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_move_issue"],
    summary=(
        "Move an issue to another project: it gets a new KEY-N (the old one still resolves); version, sprint, category "
        "and tags are cleared. The issue must have no parent or children."
    ),
)
async def specivo_move_issue(
    issue_ref: Annotated[str, Field(description="Display key of the issue to move, e.g. ACME-12.")],
    target_project_key: Annotated[str, Field(description="Destination project key, e.g. OPS.")],
    notes: Annotated[str | None, Field(description="Optional note added to the move journal entry.")] = None,
) -> str:
    """Move an issue to another project.

    Keeps the internal id and assigns a new per-project number; the old KEY-N
    still resolves. History, comments, relations, attachments and stored
    metadata are preserved. Project-scoped fields (fixed version, sprint,
    category, tags) are cleared. The issue must be standalone (no parent/children).
    """
    async with _get_session_and_user() as (session, user):
        return await _move_issue(session, user, issue_ref, target_project_key, notes)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_edit_description"],
    summary=(
        "Search-and-replace in an issue description (first occurrence, exact text). Find the text first with "
        "specivo_show_issue(issue_ref, search='...')."
    ),
    params={
        "search_text": "Exact text to find (first occurrence).",
    },
)
async def specivo_edit_description(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
    search_text: Annotated[
        str, Field(description="Exact text to find (first occurrence). Use show_issue(search=) to locate.")
    ],
    replace_text: Annotated[str, Field(description="Replacement text.")],
) -> str:
    """Search-and-replace in issue description. Token-efficient editing.

    Replaces only the first occurrence. Returns an error message (not exception) if search_text is not found.
    Use specivo_show_issue(issue_ref, search='keyword') first to find the exact text.
    """
    async with _get_session_and_user() as (session, user):
        return await _edit_description(session, user, issue_ref, search_text, replace_text)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_search"],
    summary=(
        "Search issues, comments and wiki pages (hybrid full-text + semantic by default). An issue key such as ACME-42 "
        "finds the issue first. expand=1 adds each top hit's links."
    ),
    params={
        "project_key": "Limit to this project, e.g. ACME.",
        "mode": "'hybrid' (default), 'keyword' (exact), 'semantic' (conceptual).",
        "expand": "1 adds the link-graph neighbours of the top 5 hits.",
        "scope": "",
    },
)
async def specivo_search(
    query: Annotated[str, Field(description="Search query.")],
    project_key: Annotated[str | None, Field(description="Limit to this project. Uppercase, e.g. ACME.")] = None,
    scope: Annotated[
        Literal["all", "issues", "wiki", "comments", "attachments"], Field(description="'all', 'issues', or 'wiki'.")
    ] = "all",
    limit: Annotated[int, Field(description="Max results to return (1-50).", ge=1, le=50)] = 10,
    mode: Annotated[
        Literal["hybrid", "keyword", "semantic"],
        Field(
            description=(
                "Search mode: 'hybrid' (default, FTS + semantic with RRF fusion), "
                "'keyword' (tsvector FTS only — fast, exact-match), "
                "'semantic' (pgvector embeddings — conceptual matches). "
                "Use 'hybrid' unless you need a specific behavior."
            )
        ),
    ] = "hybrid",
    expand: Annotated[
        int,
        Field(
            description=(
                "1 to list, under each of the top 5 issue and wiki page hits, what it is linked to in the link "
                "graph (links, backlinks, relations, parent, children, tags, version, assignee), one line per "
                "link. 0 (default) for hits only."
            ),
            ge=0,
            le=1,
        ),
    ] = 0,
) -> str:
    """Search across issues and wiki pages.

    Defaults to hybrid search, which fuses full-text (tsvector) and semantic
    (pgvector) results via reciprocal-rank fusion — best general-purpose recall.
    Use mode='keyword' for exact-text queries or mode='semantic' for conceptual
    lookups. Issue references such as ACME-42 work in every mode: the issue
    itself is listed first (also under a reference it had before a move), and
    issues, comments and wiki pages mentioning it follow.

    Returns results with type, title, subtitle, and snippet.
    Use project_key to narrow results to a single project.
    To see what a hit is connected to (links, backlinks, relations, parent
    and children), pass expand=1: the top 5 issue and wiki page hits each get
    up to 10 neighbours from the link graph, as ``SRC -kind-> DST "title"``
    lines, only what you may see. Follow it further with specivo_get_links.
    """
    async with _get_session_and_user() as (session, user):
        return await _search(session, user, query, project_key, scope, limit, mode, expand)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_read_wiki"],
    summary=(
        "Read a wiki page by slug (from specivo_list_wiki_pages), with its links and backlinks. search= returns one "
        "section; metadata_only=true skips the body."
    ),
    params={
        "slug": "Wiki page slug from specivo_list_wiki_pages.",
    },
)
async def specivo_read_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug from list_wiki_pages, e.g. 'architecture-overview'.")],
    metadata_only: Annotated[bool, Field(description="If true, skip body content to save tokens.")] = False,
    search: Annotated[str | None, Field(description="Return only the section containing this text.")] = None,
) -> str:
    """Read a wiki page by its slug.

    ``Links to:`` lists the issues, wiki pages and attachments the page links
    to, ``Linked from:`` (backlinks) the issues, comments and wiki pages that
    link to it, and ``Broken links:`` link targets that do not exist; only items
    you may see, at most 20 per line. Use specivo_get_links for more.
    Use specivo_list_wiki_pages to discover available slugs.
    Use search= to extract only the section containing specific text from long pages.
    """
    async with _get_session_and_user() as (session, user):
        return await _read_wiki(session, user, project_key, slug, metadata_only, search)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_get_links"],
    summary=(
        "Link graph around a ref: an issue (ACME-12), wiki page (wiki:ACME/slug), or hub (tag:ACME/x, version:ACME/1.2,"
        " sprint:, component:, user:login, concept:). Backlinks, links, relations, members; depth 1-2; to= finds a "
        "path; filter=; format='compact'."
    ),
    params={
        "ref": "ACME-12, wiki:ACME/slug, tag:ACME/x, version:ACME/1.2, sprint:, component:, user:login.",
        "direction": "'in' (what points here), 'out' (what it links to) or 'both'.",
        "depth": "1, or 2 to expand neighbours (3 from a hub).",
        "types": "Edge kinds to keep, e.g. ['relation', 'wiki_link', 'tagged'].",
        "limit": "",
        "to": "Another ref: return the shortest path to it instead.",
        "filter": 'Keep issues matching every key, e.g. {"status": "open"}.',
        "format": "'json' (default) or 'compact' (one line per edge).",
        "include_suggestions": "Also list suggested (similar) links.",
    },
)
async def specivo_get_links(
    ref: Annotated[
        str,
        Field(
            description=(
                "An issue (ACME-12), a wiki page (wiki:ACME/<slug>), or a structured node: tag:ACME/<name>, "
                "component:ACME/<value>, metadata:ACME/<key>/<value>, version:ACME/<name>, sprint:ACME/<name>, "
                "user:<login>, or an extracted concept: concept:ACME/<name>."
            )
        ),
    ],
    direction: Annotated[
        Literal["in", "out", "both"],
        Field(
            description=(
                "'in' = what points here: backlinks, relations towards it (and 'relates'), parent and "
                "children; for a tag, version, sprint, component or user, its members; 'out' = what it links "
                "to, all its relations, parent, children, attachments, commits, pull requests, tags, version, "
                "sprint, assignee and metadata values; 'both' (default)."
            )
        ),
    ] = "both",
    depth: Annotated[
        int,
        Field(
            description=(
                "1 (default), or 2 to also expand the linked issues and wiki pages once. From a tag, component, "
                "metadata, version, sprint or user ref, up to 3 (for example version -> issues -> tags -> pages "
                'with types=["tagged"]).'
            ),
            ge=1,
            le=3,
        ),
    ] = 1,
    types: Annotated[
        list[str] | None,
        Field(
            description=(
                "Edge kinds to keep; when omitted, all but attachment. Text links: wiki_link, mention, "
                "attachment_link. Structured: relation, parent, child, attachment, commit, pull_request. "
                "Structured nodes: tagged, in_component, in_metadata, targets_version, in_sprint, assigned_to. "
                "Naming a structured-node kind also expands those nodes at depth 2. typed_link: a link someone "
                "made by accepting a suggestion. similar: suggested links, only when named (or with "
                "include_suggestions). mentions (or concept): concepts extracted by the project's AI provider "
                "(features, external systems, decisions, terms), confidence in label, passage quoted."
            )
        ),
    ] = None,
    limit: Annotated[int, Field(description="Neighbour nodes at most (1-200).", ge=1, le=200)] = 50,
    to: Annotated[
        str | None,
        Field(
            description=(
                "Another ref: return the shortest path from ref to it instead of the neighbours (at most 4 "
                "hops, over links you may see). Steps through issues and wiki pages; through tags, versions "
                "and other structured nodes only when types names their kind."
            )
        ),
    ] = None,
    filter: Annotated[
        dict[str, str | list[str]] | None,
        Field(
            description=(
                'Keep only the issues whose properties match every key, e.g. {"status": "open", '
                '"component": "importer"}. Keys: status (open, closed or a status name), tracker, '
                "version, assignee (a login or me), component or another metadata key in graph_metadata_keys. "
                "A list means any of them. The root is always kept; wiki pages are dropped."
            )
        ),
    ] = None,
    format: Annotated[
        Literal["json", "compact"],
        Field(
            description=(
                "'json' (default) or 'compact': one line per edge, SRC -kind-> DST \"title\", after a header "
                "line with the root and whether the result was truncated."
            )
        ),
    ] = "json",
    include_suggestions: Annotated[
        bool,
        Field(
            description=(
                "Also return suggested links: edges of kind similar (suggested: true, the cosine score in label) "
                "to issues and wiki pages with similar content that nothing links yet, and concept mentions below "
                "the project's confidence threshold (kind mentions, suggested: true). Off by default."
            )
        ),
    ] = False,
) -> str:
    """Navigate the link graph: backlinks and links of an issue or wiki page, or the members of a tag, version, etc.

    Combines links written in text -- ``[[Page]]`` wiki links, issue keys such as
    ``ACME-42``, links to issues, wiki pages and attachments of this instance --
    in issue descriptions, comments and wiki pages, with relations, parent and
    children, commits and pull requests, and the structured nodes items share:
    tags (issues and pages), the version, the sprint, the assignee, metadata
    values such as ``component`` (the project's ``graph_metadata_keys``) and
    the SHAs in the ``commits`` metadata. Use it to find the wiki pages that
    document an issue, everything in a version or component, or everything
    that would be affected by a change.

    Concepts (``concept:ACME/<name>``) are features, external systems,
    decisions and terms that the project's own AI provider extracted from its
    issues and wiki pages, when the project switched that on; an issue or page
    points at each concept it mentions (kind ``mentions``, the model's
    confidence in ``label``, the quoted ``passage``). They are hints made by a
    model: read the passage before relying on one.

    Tags, versions, sprints, components, users and concepts are hubs: a hub you start
    from lists its members (``version:ACME/1.2`` gives the issues in 1.2; add
    depth=2 and types such as ["targets_version", "assigned_to", "tagged"] for
    their assignees and tags). Elsewhere a hub is a leaf with ``degree``, the
    number of items you may see that point at it; it is expanded only when its
    kind is named in ``types``.

    Returns JSON: ``root``, ``nodes`` (ref, type, title, status, url, project;
    ``degree`` on hubs; ``attachments`` = the number of files on each issue and
    wiki page, which are not listed as nodes unless ``types`` names
    ``attachment``), ``edges`` (source, target, kind, direction relative to
    the root, label, relation_type, ``via`` = the comment a link is written in,
    ``broken`` for a link to something that does not exist) and ``truncated``
    (true only when a neighbour or a second-hop expansion was left out). Each
    link is listed once, even at depth 2 where both its ends are read. Only
    what you may see is returned: a link to or from an item you cannot see is
    left out entirely, and degrees count only what you may see.
    ``specivo_show_issue`` and ``specivo_read_wiki`` already list the direct
    text links and relations inline; call this for depth 2, hubs, filters or JSON.

    ``to=<ref>`` answers "how is A connected to B": the shortest path, as
    JSON ``path`` (``hops``, ordered ``nodes`` and ``edges``), or ``path: null``
    with ``reason`` ``no_path_within_4_hops`` or ``budget_exhausted`` (the
    search stops after 500 nodes). It never passes through an item you cannot
    see. ``filter`` keeps the issues that match after the read (for example
    ``version:ACME/1.2`` with ``{"component": "importer"}``); tags, versions and
    other structured nodes stay while they are linked to a kept issue.
    ``format="compact"`` saves tokens: one line per edge, titles written once.

    Suggested links (kind ``similar``) are left out unless ``types`` names
    ``similar`` or ``include_suggestions`` is true. They are not links: they
    pair items whose content is close (same project, same embedding model)
    and that nothing links yet. Accept or dismiss one with
    specivo_link_suggestion.
    """
    async with _get_session_and_user() as (session, user):
        return await _get_links(
            session, user, ref, direction, depth, types, limit, to, filter, format, include_suggestions
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_link_suggestion"],
    summary=(
        "Accept or dismiss a suggested link (kind 'similar') between two issues or wiki pages. Accepting two issues "
        "makes a relation; otherwise a typed link. Needs edit rights on ref's project."
    ),
    params={
        "op": "",
        "ref": "From: ACME-12 or wiki:ACME/slug.",
        "other_ref": "To: an issue or wiki page ref.",
        "link_type": "accept: a relation type (issues) or documents/implements/see_also/... (pages).",
    },
)
async def specivo_link_suggestion(
    op: Annotated[
        Literal["accept", "dismiss"],
        Field(description="accept (make it a real link) or dismiss (never suggest it again)."),
    ],
    ref: Annotated[
        str,
        Field(
            description=(
                "The issue (ACME-12) or wiki page (wiki:ACME/<slug>) the link goes from; the permission is "
                "checked in its project."
            )
        ),
    ],
    other_ref: Annotated[str, Field(description="The other end of the suggested link, an issue or wiki page ref.")],
    link_type: Annotated[
        str | None,
        Field(
            description=(
                "With accept. Two issues: a relation type, read 'ref <type> other_ref' (relates, blocks, blocked, "
                "duplicates, duplicated, precedes, follows, copied_to, copied_from; default relates). An issue and "
                "a page, or two pages: documents, implements, decided_in, supersedes or see_also (default "
                "see_also)."
            )
        ),
    ] = None,
) -> str:
    """Accept or dismiss a suggested link (kind ``similar``) between two issues or wiki pages.

    Suggestions are listed as ``Possibly related`` by specivo_show_issue and
    specivo_read_wiki, and by specivo_get_links with include_suggestions=true.
    Accepting two issues creates a normal relation (needs
    manage_issue_relations); accepting an issue and a page, or two pages,
    stores a typed link from ``ref`` to ``other_ref`` (needs edit_issues on an
    issue, manage_wiki on a page) that the link graph lists as ``typed_link``.
    Dismissing needs the same permission and hides the pair for good.
    """
    async with _get_session_and_user() as (session, user):
        return await _link_suggestion(session, user, op, ref, other_ref, link_type)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_wiki_pages"],
    summary="List a project's wiki pages: slug and title. Use the slug with the other wiki tools.",
)
async def specivo_list_wiki_pages(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List all wiki pages for a project.

    Returns slug and title for each page. Use the slug with specivo_read_wiki.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_wiki_pages(session, user, project_key)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_edit_wiki"],
    summary=(
        "Search-and-replace in a wiki page (first occurrence, exact text). Read the page first (specivo_read_wiki or "
        "specivo_read_wiki_section)."
    ),
)
async def specivo_edit_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    search_text: Annotated[str, Field(description="Exact text to find (first occurrence).")],
    replace_text: Annotated[str, Field(description="Replacement text.")],
) -> str:
    """Search-and-replace in wiki page content. Token-efficient editing.

    Replaces only the first occurrence. Returns an error message (not exception) if search_text is not found.
    Use specivo_read_wiki first to find the exact text.
    """
    async with _get_session_and_user() as (session, user):
        return await _edit_wiki(session, user, project_key, slug, search_text, replace_text)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_append_wiki"],
    summary=(
        "Append Markdown to a wiki page: position='end' (default) or 'after:## Heading' (inserted at the end of that "
        "section)."
    ),
    params={
        "position": "'end' or 'after:## Heading'.",
    },
)
async def specivo_append_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    text: Annotated[str, Field(description="Markdown text to append.")],
    position: Annotated[
        str,
        Field(description="Where to insert: 'end' (default) or 'after:## Heading Name' to insert after a section."),
    ] = "end",
) -> str:
    """Append text to a wiki page. Token-efficient for building large pages incrementally.

    Use position='end' to append at the bottom, or position='after:## Section Name'
    to insert after a specific heading. The text is inserted before the next
    same-or-higher-level heading.
    """
    async with _get_session_and_user() as (session, user):
        return await _append_wiki(session, user, project_key, slug, text, position)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_read_wiki_section"],
    summary=(
        "Read one section of a wiki page by heading ('## Name' exact, or 'Name' at any level). Saves tokens on long "
        "pages."
    ),
    params={
        "heading": "'## Architecture' or 'Architecture'.",
        "include_children": "Include sub-headings (default true).",
    },
)
async def specivo_read_wiki_section(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    heading: Annotated[
        str,
        Field(description="Section heading, e.g. '## Architecture' or just 'Architecture'."),
    ],
    include_children: Annotated[
        bool,
        Field(description="If true (default), include sub-headings. If false, stop at the first sub-heading."),
    ] = True,
) -> str:
    """Read a single section from a wiki page by heading. Saves tokens on large pages.

    Accepts both '## Foo' (exact heading) and 'Foo' (searches all levels).
    Use specivo_read_wiki(metadata_only=true) first to check the page exists,
    then read specific sections.
    """
    async with _get_session_and_user() as (session, user):
        return await _read_wiki_section(
            session,
            user,
            project_key,
            slug,
            heading,
            include_children,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_replace_wiki_section"],
    summary=(
        "Replace a wiki section's body up to the next same-or-higher heading; the heading line stays. Read it first "
        "with specivo_read_wiki_section."
    ),
    params={
        "heading": "'## Architecture' or 'Architecture'.",
        "text": "New section body (Markdown).",
    },
)
async def specivo_replace_wiki_section(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug.")],
    heading: Annotated[
        str,
        Field(description="Section heading to replace, e.g. '## Architecture' or just 'Architecture'."),
    ],
    text: Annotated[str, Field(description="New section body (the heading line is preserved).")],
) -> str:
    """Replace a section's body in a wiki page while preserving the heading line.

    Replaces everything between the heading and the next same-or-higher-level heading.
    Use specivo_read_wiki_section first to see the current content.
    """
    async with _get_session_and_user() as (session, user):
        return await _replace_wiki_section(session, user, project_key, slug, heading, text)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_add_comment"],
    summary="Add a comment (Markdown) to an issue's history.",
)
async def specivo_add_comment(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
    notes: Annotated[str, Field(description="Comment text (Markdown supported).")],
) -> str:
    """Add a comment (journal note) to an issue.

    The comment appears in the issue's history/activity feed.
    """
    async with _get_session_and_user() as (session, user):
        return await _add_comment(session, user, issue_ref, notes)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_comments"],
    summary="List an issue's comments, newest first, paginated. include_changes=true lists field changes too.",
    params={
        "order": "",
        "include_changes": "Also list field changes.",
    },
)
async def specivo_list_comments(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
    limit: Annotated[int, Field(description="Max comments to return (1..50).", ge=1, le=50)] = 10,
    offset: Annotated[int, Field(description="Pagination offset (>=0).", ge=0)] = 0,
    order: Annotated[Literal["asc", "desc"], Field(description="Order by created_at: 'asc' or 'desc'.")] = "desc",
    include_changes: Annotated[
        bool,
        Field(description="Also list field-change entries, each change with record names next to ids."),
    ] = False,
) -> str:
    """List comments on an issue, paginated.

    Pure field-change journals are excluded; only real user comments are
    returned, with text or with files. Each comment lists its attached files
    you may open: name, size, type, attachment id and download URL. Use
    specivo_show_issue to see the total count first, then page through with
    limit/offset. With include_changes=true the whole
    history is listed: each field change as "status_id: New (id 1) ->
    In Progress (id 2)", naming only records you may see.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_comments(session, user, issue_ref, limit, offset, order, include_changes)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_create_wiki"],
    summary=(
        "Create a wiki page; the slug is derived from the title. parent_slug nests it; tags tags it in the same call "
        "(never write tags into the text)."
    ),
    params={
        "tags": "Tag names; existing names reused, new ones created.",
        "title": "Page title (the slug derives from it).",
    },
)
async def specivo_create_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    title: Annotated[str, Field(description="Page title. Slug is auto-derived from this.")],
    text: Annotated[str, Field(description="Page content (Markdown).")],
    parent_slug: Annotated[str | None, Field(description="Parent page slug for nested hierarchy.")] = None,
    tags: Annotated[
        list[str] | None,
        Field(
            description=(
                "Tag names to apply at creation, e.g. ['backend', 'needs-review'] "
                "(same rules as specivo_tag op='add': existing names are reused "
                "case-insensitively, missing ones are created; at most 100 names "
                "of up to 64 characters). Check specivo_list_tags first."
            )
        ),
    ] = None,
) -> str:
    """Create a new wiki page. Slug is auto-derived from the title.

    Use parent_slug to nest under an existing page.
    Pass tags to tag the page in the same call; invalid names return an
    error and nothing is created. Never write tags into the text.
    """
    async with _get_session_and_user() as (session, user):
        return await _create_wiki(session, user, project_key, title, text, parent_slug, tags)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_update_wiki_metadata"],
    summary=(
        "Change a wiki page's title (old slug redirects), parent (parent_slug, '' = root) or protected flag without "
        "touching its content. Pass at least one."
    ),
    params={
        "parent_slug": "New parent slug; '' = root level.",
        "title": "New title (renames; the old slug redirects).",
        "protected": "Protected flag.",
    },
)
async def specivo_update_wiki_metadata(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug to update.")],
    parent_slug: Annotated[
        str | None,
        Field(description="New parent page slug. Empty string '' to make root-level. None to leave unchanged."),
    ] = None,
    title: Annotated[
        str | None,
        Field(description="New title. Renames the page and creates a redirect from the old slug."),
    ] = None,
    protected: Annotated[
        bool | None,
        Field(description="Set protected flag. None to leave unchanged."),
    ] = None,
) -> str:
    """Update wiki page metadata (parent, title, protected flag) without editing content.

    At least one of parent_slug, title, or protected must be provided.
    For title changes, a redirect from the old slug is created automatically.
    Set parent_slug to empty string '' to make the page root-level.
    """
    async with _get_session_and_user() as (session, user):
        return await _update_wiki_metadata(session, user, project_key, slug, parent_slug, title, protected)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_delete_wiki"],
    summary=(
        "Destructive: move a wiki page to the trash (restore with specivo_restore_wiki). Children are re-parented "
        "unless cascade_children=true. The Home page cannot be deleted."
    ),
    params={
        "cascade_children": "true also deletes child pages; false re-parents them.",
    },
)
async def specivo_delete_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Wiki page slug to delete.")],
    cascade_children: Annotated[
        bool, Field(description="If true, also delete all child pages. If false, re-parent children.")
    ] = False,
) -> str:
    """Soft-delete a wiki page (moves to trash).

    The Home page cannot be deleted. If cascade_children is true, all
    descendant pages are also deleted. Otherwise children are re-parented.
    Deleted pages can be restored with specivo_restore_wiki.
    """
    async with _get_session_and_user() as (session, user):
        return await _delete_wiki(session, user, project_key, slug, cascade_children)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_restore_wiki"],
    summary="Restore a deleted wiki page from the trash; fails if an active page has the same slug.",
)
async def specivo_restore_wiki(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    slug: Annotated[str, Field(description="Slug of the deleted wiki page to restore.")],
    cascade: Annotated[bool, Field(description="If true (default), also restore co-deleted child pages.")] = True,
) -> str:
    """Restore a soft-deleted wiki page from trash.

    Fails if an active page with the same slug already exists.
    Use specivo_list_wiki_pages to check before restoring.
    """
    async with _get_session_and_user() as (session, user):
        return await _restore_wiki(session, user, project_key, slug, cascade)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_lookups"],
    summary=(
        "List trackers, statuses, priorities and time activities with their IDs. Call it before creating or updating "
        "issues or logging time: IDs differ per instance, never guess them."
    ),
)
async def specivo_list_lookups() -> str:
    """List all trackers, statuses, priorities, and time entry activities with their IDs.

    Call this before specivo_create_issue or specivo_log_time to get valid ID values.
    IDs are instance-specific and must not be assumed or hardcoded.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_lookups(session, user)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_members"],
    summary="List a project's members with roles and user IDs (for assigned_to_id).",
)
async def specivo_list_members(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List project members with their roles and user IDs.

    Use this to find assigned_to_id values for specivo_create_issue / specivo_update_issue.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_members(session, user, project_key)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_metadata_schemas"],
    summary=(
        "List a project's metadata schemas: the custom keys issues and pages may carry, with types and allowed values. "
        "Call before setting metadata."
    ),
    params={
        "content_type": "Only this content type, e.g. 'issue'.",
    },
)
async def specivo_list_metadata_schemas(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    tracker_id: Annotated[int | None, Field(description="Filter to schemas for this tracker ID.")] = None,
    content_type: Annotated[
        str | None,
        Field(description="Filter to a single content type (e.g. 'issue'). None = all types."),
    ] = None,
) -> str:
    """Discover custom metadata schemas for a project.

    Call this before creating or updating issues to learn what metadata
    fields are available. When tracker_id is given, returns schemas
    applicable to that specific tracker. When content_type is given,
    returns only schemas targeting that content kind.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_metadata_schemas(session, user, project_key, tracker_id, content_type)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_create_metadata_schema"],
    summary=(
        "Create a metadata schema (JSON Schema Draft 2020-12) for a project. Needs manage_project; audited. Check "
        "specivo_list_metadata_schemas for existing names first."
    ),
    params={
        "name": "Schema name, unique per project, tracker and content type.",
        "schema": "JSON Schema body (Draft 2020-12).",
        "tracker_id": "Only this tracker (from specivo_list_lookups); omit for all.",
    },
)
async def specivo_create_metadata_schema(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Human-readable schema name, unique per (project, tracker, content_type).")],
    schema: Annotated[
        dict,
        Field(description="Full JSON Schema body (the schema_definition). Must be a valid Draft 2020-12 schema."),
    ],
    content_type: Annotated[
        str,
        Field(description="Entity type the schema applies to. Defaults to 'issue'."),
    ] = "issue",
    tracker_id: Annotated[
        int | None,
        Field(description="Restrict schema to a single tracker ID. None = applies to all trackers in the project."),
    ] = None,
    description: Annotated[
        str | None,
        Field(description="Optional human description shown in admin UI."),
    ] = None,
) -> str:
    """Create a metadata schema for a project.

    Requires the 'manage_project' permission on the target project.
    The mutation is recorded in the security audit log
    (METADATA_SCHEMA_CREATED event).

    Use specivo_list_metadata_schemas first to see existing schemas
    and avoid duplicate names.
    """
    async with _get_session_and_user() as (session, user):
        return await _create_metadata_schema(
            session,
            user,
            project_key,
            name,
            schema,
            content_type=content_type,
            tracker_id=tracker_id,
            description=description,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_update_metadata_schema"],
    summary=(
        "Patch a metadata schema (schema_id from specivo_list_metadata_schemas); omitted fields stay. Needs "
        "manage_project; audited."
    ),
    params={
        "tracker_id": "New tracker id; null = all trackers.",
    },
)
async def specivo_update_metadata_schema(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    schema_id: Annotated[int, Field(description="Numeric schema ID from specivo_list_metadata_schemas.")],
    name: Annotated[str | None, Field(description="New name. Omit to keep current.")] = None,
    tracker_id: Annotated[
        int | None,
        Field(description="New tracker_id. Omit to keep current. Pass null to clear (project-wide)."),
    ] = None,
    schema: Annotated[
        dict | None,
        Field(description="Replacement JSON Schema body. Omit to keep current."),
    ] = None,
    description: Annotated[
        str | None,
        Field(description="New description. Omit to keep current."),
    ] = None,
) -> str:
    """Patch a metadata schema.

    Requires the 'manage_project' permission on the target project.
    The mutation is recorded in the security audit log
    (METADATA_SCHEMA_UPDATED event).

    Only provided fields are applied; omitted fields are left unchanged.
    """
    async with _get_session_and_user() as (session, user):
        return await _update_metadata_schema(
            session,
            user,
            project_key,
            schema_id,
            name=name,
            tracker_id=tracker_id,
            schema=schema,
            description=description,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_delete_metadata_schema"],
    summary=(
        "Destructive: delete a metadata schema. Refused while issues still hold values for its keys. Needs "
        "manage_project; audited."
    ),
)
async def specivo_delete_metadata_schema(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    schema_id: Annotated[int, Field(description="Numeric schema ID from specivo_list_metadata_schemas.")],
) -> str:
    """Delete a metadata schema.

    Requires the 'manage_project' permission on the target project.
    The mutation is recorded in the security audit log
    (METADATA_SCHEMA_DELETED event).

    Fails with a conflict error if any issue still has metadata
    matching the schema's defined keys (safe-delete behaviour).
    """
    async with _get_session_and_user() as (session, user):
        return await _delete_metadata_schema(session, user, project_key, schema_id)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_metadata"],
    summary=(
        "Get, set, delete, append to or remove from one metadata key on an issue or wiki page ('issue:ACME-12', "
        "'wiki:ACME/slug'). Values are checked against the schemas (specivo_list_metadata_schemas). get needs "
        "view_issues, the rest edit_issues."
    ),
    params={
        "target_ref": "'issue:ACME-12' (or 'ACME-12') or 'wiki:ACME/slug'.",
        "key": "Metadata key.",
        "op": "",
        "value": "set: any JSON; append/remove: a value or list.",
    },
)
async def specivo_metadata(
    target_ref: Annotated[
        str,
        Field(
            description=(
                "Scheme-prefixed entity reference, e.g. 'issue:ACME-12'. "
                "Bare issue refs like 'ACME-12' are accepted for backward compatibility."
            ),
        ),
    ],
    key: Annotated[str, Field(description="Metadata key to mutate.")],
    op: Annotated[
        Literal["set", "get", "delete", "append", "remove"],
        Field(description="One of: set, get, delete, append, remove."),
    ],
    value: Annotated[
        Any,
        Field(
            default=None,
            description=(
                "Value to apply. For 'set', any JSON value. "
                "For 'append'/'remove', a scalar or list. Ignored for 'get' and 'delete'."
            ),
        ),
    ] = None,
) -> str:
    """Read or mutate a single metadata key on an entity.

    Supported operations:
    - set: metadata[key] = value (any JSON value)
    - get: return metadata[key] as JSON, or '(not set)' if missing
    - delete: remove key (silent no-op if missing)
    - append: append to a list at key (missing key -> new list)
    - remove: drop matching items from a list at key

    The 'get' op is read-only and requires only view_issues permission;
    all other ops require edit_issues. Use specivo_list_metadata_schemas
    first to discover available fields. A refused call returns an error
    and writes nothing.

    The new value of the key is checked against the issue's schemas; one
    that does not match (wrong type, a choice not listed, a list item that
    breaks the pattern, a key the schema does not allow) returns an error
    naming the key, and nothing is written. Only the key you change is
    checked, so old values under other keys never block the call.
    """
    async with _get_session_and_user() as (session, user):
        return await _metadata(session, user, target_ref, key, op, value)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_relations"],
    summary="List an issue's relations with relation IDs (for specivo_remove_relation).",
)
async def specivo_list_relations(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
) -> str:
    """List all relations for an issue.

    Returns relation ID, type, and target issue key.
    Use the relation ID with specivo_remove_relation.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_relations(session, user, issue_ref)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_add_relation"],
    summary=(
        "Relate two issues: 'issue_ref <relation_type> issue_to_key', e.g. ACME-1 blocks ACME-2. delay (days) only for "
        "precedes/follows."
    ),
    params={
        "issue_ref": "Source issue key, e.g. ACME-12.",
        "relation_type": "",
    },
)
async def specivo_add_relation(
    issue_ref: Annotated[str, Field(description="Source issue display key, e.g. ACME-12.")],
    issue_to_key: Annotated[str, Field(description="Target issue display key, e.g. ACME-15.")],
    relation_type: Annotated[
        Literal[
            "relates",
            "blocks",
            "blocked",
            "duplicates",
            "duplicated",
            "precedes",
            "follows",
            "copied_to",
            "copied_from",
        ],
        Field(description="relates|blocks|blocked|duplicates|duplicated|precedes|follows|copied_to|copied_from."),
    ],
    delay: Annotated[int | None, Field(description="Delay in days. Only meaningful for precedes/follows.")] = None,
) -> str:
    """Create a relation between two issues.

    Relation types: relates, blocks, blocked, duplicates, duplicated,
    precedes, follows, copied_to, copied_from.
    """
    async with _get_session_and_user() as (session, user):
        return await _add_relation(session, user, issue_ref, issue_to_key, relation_type, delay)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_remove_relation"],
    summary="Remove a relation by ID (from specivo_list_relations) attached to issue_ref.",
)
async def specivo_remove_relation(
    issue_ref: Annotated[str, Field(description="Issue display key, e.g. ACME-12.")],
    relation_id: Annotated[int, Field(description="Relation ID from specivo_list_relations.")],
) -> str:
    """Remove a relation by its ID.

    Use specivo_list_relations first to find the relation ID. The relation must
    be attached to issue_ref, and both of its issues must be visible to you.
    """
    async with _get_session_and_user() as (session, user):
        return await _remove_relation(session, user, issue_ref, relation_id)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_log_time"],
    summary=(
        "Log time on a project and optionally an issue. activity_id comes from specivo_list_lookups; spent_on is "
        "YYYY-MM-DD (default today)."
    ),
    params={
        "issue_ref": "Optional issue key, e.g. ACME-12.",
    },
)
async def specivo_log_time(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    hours: Annotated[float, Field(description="Decimal hours, e.g. 1.5 for 90 minutes.")],
    activity_id: Annotated[int, Field(description="Activity ID from specivo_list_lookups.")],
    issue_ref: Annotated[str | None, Field(description="Optional issue display key, e.g. ACME-12.")] = None,
    comments: Annotated[str | None, Field(description="Description of work performed.")] = None,
    spent_on: Annotated[str | None, Field(description="ISO date YYYY-MM-DD. Defaults to today.")] = None,
) -> str:
    """Log time against a project and optionally a specific issue.

    Call specivo_list_lookups first to get a valid activity_id.

    For a person's own time, and for an agent whose client has no ai-usage
    reporter. When a reporter measures your sessions, do not log your own
    working time: it is measured and shown on the issue's Time tab and in the
    reports. An entry an agent logs is marked as agent-logged, shown as an
    estimate, and never counted in people's hours or added to measured time.
    """
    from datetime import date
    from decimal import Decimal

    parsed_date: date | None = date.fromisoformat(spent_on) if spent_on else None

    async with _get_session_and_user() as (session, user):
        return await _log_time(
            session,
            user,
            project_key,
            Decimal(str(hours)),
            activity_id,
            issue_ref,
            comments,
            parsed_date,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_timer"],
    summary=(
        "Your own timer: op get, start (issue_ref; a running timer is stopped and logged first), stop (logs the time, "
        "with activity and comments) or discard (logs nothing). start/stop need log_time."
    ),
    params={
        "op": "",
        "issue_ref": "start: the issue, e.g. ACME-12.",
        "activity": "stop: activity name or ID (specivo_list_lookups).",
        "comments": "start: a note; stop: the time entry comment.",
    },
)
async def specivo_timer(
    op: Annotated[Literal["get", "start", "stop", "discard"], Field(description="One of: get, start, stop, discard.")],
    issue_ref: Annotated[
        str | None,
        Field(description="Issue display key to time, e.g. ACME-12. Required for 'start', ignored otherwise."),
    ] = None,
    activity: Annotated[
        str | None,
        Field(
            description=(
                "For 'stop': the activity name or ID from specivo_list_lookups. Defaults to the instance's "
                "default activity."
            ),
        ),
    ] = None,
    comments: Annotated[
        str | None,
        Field(description="For 'start': a note kept with the timer. For 'stop': the time entry's comment."),
    ] = None,
) -> str:
    """Read or drive your own running timer (one per user).

    Ops: get (what runs and for how long); start (on issue_ref; a timer that
    is already running is stopped first and its time logged with the default
    activity, or discarded when you may no longer log time where it ran; the
    reply says which); stop (logs the elapsed time, capped at the instance limit,
    with activity and comments); discard (drops the timer, logs nothing).
    start and stop require ``log_time`` on the project; a timer that can no
    longer be logged is discarded when stopped. Calls are audited.

    Like specivo_log_time, this is for a person's own time and for agents whose
    client has no ai-usage reporter; when a reporter measures your sessions, do
    not time your own work.
    """
    async with _get_session_and_user() as (session, user):
        return await _timer(session, user, op, issue_ref, activity, comments)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_agent_session"],
    summary=(
        "This connection's agent session: op get, or set (external_session_id = your client's session id, "
        "parent_session_id, issue_ref you work on; '' clears it); op list (manage_project): the sessions and "
        "subagents of issue_ref or project_key."
    ),
    params={
        "op": "",
        "external_session_id": "Your client's session id (1-200 chars of letters, digits, . _ : -).",
        "parent_session_id": "set: the parent session's id.",
        "issue_ref": "set: the issue you work on ('' clears it); list: its sessions.",
    },
)
async def specivo_agent_session(
    op: Annotated[Literal["set", "get", "list"], Field(description="One of: set, get, list.")],
    external_session_id: Annotated[
        str | None,
        Field(
            description=(
                "Your client's own id for this session (for example the Hermes session_id), 1-200 characters "
                "of letters, digits and . _ : -. For 'set': selects this connection's agent session of that "
                "client session (created when there is none) and makes it current for your later calls on "
                "this connection. For 'get': shows that session instead of the current one."
            ),
        ),
    ] = None,
    parent_session_id: Annotated[
        str | None,
        Field(
            description=(
                "For 'set': your client's id of the parent session (the session that started this one), "
                "same format. Omit to keep the current value."
            ),
        ),
    ] = None,
    issue_ref: Annotated[
        str | None,
        Field(
            description=(
                "For 'set': the issue this session works on, e.g. ACME-12. Must be visible to you. "
                "An empty string clears it. For 'list': list the agent sessions that worked on this issue "
                "(its Agents tab), with only the members that worked on it, their time and the cost on it."
            ),
        ),
    ] = None,
    project_key: Annotated[
        str | None,
        Field(description="For 'list' without issue_ref: list this project's agent sessions, newest first."),
    ] = None,
    limit: Annotated[
        int, Field(description="For 'list': sessions (parents) per page, 1-25.", ge=1, le=LIST_LIMIT_MAX)
    ] = LIST_LIMIT,
    offset: Annotated[int, Field(description="For 'list': sessions to skip, for the next page.", ge=0)] = 0,
) -> str:
    """Read or set this connection's own agent session, or list the agent sessions of an issue or a project.

    An agent session is one conversation of an AI client (a client session),
    with the subagents it started. Subagents are reported by the ai-usage
    reporter from the client's own records; they share their parent's
    connection and cannot declare themselves (and do not need to).

    Ops: get (the session: id, client, client type, external and parent ids,
    issue, start and last activity, how the connection is matched, the agent
    session id and its issues); set (records your client's session id and its
    parent's, and with issue_ref the issue you work on, so AI usage the
    reporter sends with the same session_id is attributed by id instead of by
    time; issue_ref="" clears the issue). Several client sessions can share
    one connection: each external_session_id gets its own agent session, and
    the one named by the last set is the one your later tool calls on this
    connection count towards, so call set before each turn's work when your
    client switches sessions. Only sessions of the connection you call on are
    changed; a parent is linked only to a session of your own account.
    Setting the same values again changes nothing. A change is audited.

    list (needs manage_project in the project): with issue_ref, the sessions
    that worked on the issue, one paragraph each with the members that worked
    on it, their time, steps and work, and the cost on the issue; with
    project_key, the project's sessions, newest first, each with its times,
    measured time, Specivo steps, usage, issues and subagents. Issues you
    cannot see are left out everywhere; a session you see only as the parent
    of visible work is shown as an outline. Pages with limit and offset.
    """
    async with _get_session_and_user() as (session, user):
        return await _agent_session(
            session, user, op, external_session_id, parent_session_id, issue_ref, project_key, limit, offset
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_notifications"],
    summary=(
        "What needs your attention: your notifications (assigned, mentions, watched issues). op list (unread, "
        "newest first), count, read or done (ids or issue_ref), read_all."
    ),
    params={
        "op": "",
        "state": "",
        "kind": "list: mention, assignment, comment, status_change, issue_change, system.",
        "project_key": "list, count, read_all: only this project.",
        "issue_ref": "list, read, done: only this issue, e.g. ACME-12.",
        "ids": "read, done: ids from op='list'.",
        "limit": "",
        "cursor": "list: next page, from the previous list.",
    },
)
async def specivo_notifications(
    op: Annotated[
        Literal["list", "count", "read", "done", "read_all"],
        Field(description="One of: list, count, read, done, read_all."),
    ] = "list",
    state: Annotated[
        Literal["unread", "inbox", "done", "all"],
        Field(
            description=(
                "For 'list': unread (default; not read and not done), inbox (everything not done), done, or all."
            ),
        ),
    ] = "unread",
    kind: Annotated[
        str | list[str] | None,
        Field(
            description=(
                "For 'list': one kind or a list of kinds: mention, assignment, comment, status_change, "
                "issue_change, system. Omit for every kind."
            ),
        ),
    ] = None,
    project_key: Annotated[
        str | None,
        Field(
            description=(
                "For 'list', 'count' and 'read_all': only notifications of this project. A project you cannot "
                "see is 'not found'."
            ),
        ),
    ] = None,
    issue_ref: Annotated[
        str | None,
        Field(
            description=(
                "For 'list': only this issue's notifications. For 'read' and 'done' (instead of ids): mark this "
                "issue's notifications, e.g. after you handled it. An issue you cannot see is 'not found'."
            ),
        ),
    ] = None,
    ids: Annotated[
        list[int] | None,
        Field(
            description=(
                "For 'read' and 'done' (instead of issue_ref): notification ids from op='list', at most 500. Ids "
                "that are not yours, or outside your API key's projects, are skipped."
            ),
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(description="For 'list': how many notifications to return, 1-50.", ge=1, le=50),
    ] = 10,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "For 'list': the cursor a previous list printed ('More rows: ... cursor=...'), with the same "
                "filters, for the next page."
            ),
        ),
    ] = None,
) -> str:
    """Your own notifications: what needs your attention, and marking it handled.

    Ops: list (the default: unread notifications, newest first, one line each
    with the id, state, kind and reason, the issue key and subject, the title
    and the age; filter with state, kind, project_key, issue_ref and limit;
    when more rows match, the last line gives the cursor for the next page);
    count (unread in total and per kind, optionally in project_key); read and
    done (with ids or issue_ref; done also marks read and removes the row from
    the inbox); read_all (every unread notification, optionally only in
    project_key). A notification about an issue you can no longer see is listed
    as inaccessible, without its issue or names. Only your own notifications are
    read or changed, and an API key limited to projects reaches only theirs.
    Call op='list' when you start or resume work, and op='read' with the
    issue_ref after handling an item. Repeating read or done changes nothing
    more. Changes are audited.
    """
    async with _get_session_and_user() as (session, user):
        return await _notifications(session, user, op, state, kind, project_key, issue_ref, ids, limit, cursor)


_NO_COUNTERS = (
    "You cannot see your own token counters: never estimate or invent the numbers. Log only figures that come "
    "from a hook, the Specivo reporter, or the tool's own usage output (for example Claude Code's /cost). "
    "Prefer the reporter (POST /api/v1/ai-usage/ingest/) for routine logging; this tool is for one-off entries."
)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_log_ai_usage"],
    summary=(
        "Log one AI usage entry (tokens an AI tool used). Only figures from a hook, the reporter or the tool's own "
        "usage output (e.g. /cost): never estimate. idempotency_key makes retries safe. Needs log_ai_usage."
    ),
    params={
        "input_tokens": "From a hook, the reporter or /cost.",
        "cost_type": "subscription, api, local, free or unknown; omit to derive.",
        "cost_amount": "Decimal string, e.g. '0.42'; needs cost_currency.",
        "usage_date": "UTC day YYYY-MM-DD (default: started_at's day, else today).",
        "idempotency_key": "Bucket name: a retry replaces it instead of adding.",
        "started_at": "ISO 8601 instant with offset.",
        "ended_at": "ISO 8601 instant with offset.",
        "parent_session_id": "Parent session id (subagent, branch, continuation).",
        "unattended": "true for a run with nobody in the loop (cron).",
        "profile": "Agent profile, e.g. 'research'.",
    },
    description=(
        "Log one AI usage entry (tokens an AI tool used), the sibling of specivo_log_time. "
        + _NO_COUNTERS
        + "\n\nWhere it goes: issue_ref (its project), else project_key, else the issue this agent session works "
        "on (self-assigned, moved to an active status or timed) when you may log there, else unassigned. "
        "Needs log_ai_usage in the project (none for unassigned usage in your own name). on_behalf_of logs in "
        "another user's name: it needs log_ai_usage_for_others in the project and the user must be an active "
        "member; unassigned usage for someone else is for administrators only. "
        "The server prices the tokens itself. cost_type (subscription, api, local, free, unknown) defaults "
        "from the user's AI subscriptions; cost_amount + cost_currency is what the usage actually cost, used as "
        "the spend for cost_type 'api'. Entries are stored with source 'mcp' and the calling key."
        "\n\nRetries: pass idempotency_key (printable ASCII without spaces, at most 128 characters; recommended "
        "sha256 of 'v1|<tool>|<session_id>|<model>|<usage_date>') to make the call safe to repeat. The key names "
        "one bucket for the user: sending it again replaces the bucket's totals instead of adding them, and the "
        "reply ends with (created), (updated, revision N) or (unchanged). started_at and ended_at are ISO 8601 "
        "instants with an offset, stored in UTC; started_at must fall on usage_date (which defaults to its UTC "
        "day), ended_at not before it and not after the end of that UTC day."
        "\n\nAgent context: parent_session_id names the session this one was started from (a subagent's "
        "parent, a branch, a continuation after context compression); unattended=true marks a run with nobody "
        "in the loop (cron, scheduled); profile names the agent profile the usage came from. Spend reports "
        "split attended from unattended usage and group by profile."
    ),
)
async def specivo_log_ai_usage(  # noqa: PLR0913
    tool: Annotated[str, Field(description="AI tool slug, e.g. 'claude-code', 'codex', 'cursor'.")],
    model: Annotated[str, Field(description="Model name as the tool reports it, e.g. 'claude-sonnet-4-5'.")],
    input_tokens: Annotated[int, Field(ge=0, description="Input tokens, from a hook, the reporter or /cost.")],
    output_tokens: Annotated[int, Field(ge=0, description="Output tokens.")],
    project_key: Annotated[str | None, Field(description="Uppercase project identifier, e.g. ACME.")] = None,
    issue_ref: Annotated[str | None, Field(description="Issue display key, e.g. ACME-12.")] = None,
    cache_write_tokens: Annotated[int, Field(ge=0, description="Cache write tokens (5-minute cache).")] = 0,
    cache_write_1h_tokens: Annotated[int, Field(ge=0, description="Cache write tokens (1-hour cache).")] = 0,
    cache_read_tokens: Annotated[int, Field(ge=0, description="Cache read tokens.")] = 0,
    reasoning_tokens: Annotated[int, Field(ge=0, description="Reasoning (thinking) tokens.")] = 0,
    request_count: Annotated[int, Field(ge=0, description="Number of model requests, if known.")] = 0,
    provider: Annotated[str | None, Field(description="e.g. 'anthropic', 'openai'. Defaults from the tool.")] = None,
    cost_type: Annotated[
        str | None, Field(description="subscription, api, local, free or unknown. Omit to derive it.")
    ] = None,
    cost_amount: Annotated[
        str | None, Field(description="What the usage cost, as a decimal string, e.g. '0.42'. Needs cost_currency.")
    ] = None,
    cost_currency: Annotated[str | None, Field(description="ISO currency code of cost_amount, e.g. 'USD'.")] = None,
    usage_date: Annotated[
        str | None, Field(description="UTC day YYYY-MM-DD. Defaults to the UTC day of started_at, else today (UTC).")
    ] = None,
    on_behalf_of: Annotated[str | None, Field(description="Login of the user whose usage this is.")] = None,
    comments: Annotated[str | None, Field(description="A short note. Never paste prompts or code.")] = None,
    session_id: Annotated[str | None, Field(description="The tool's own session id, if known.")] = None,
    idempotency_key: Annotated[
        str | None,
        Field(description="Names the bucket, so a retry replaces it instead of counting twice. See Retries."),
    ] = None,
    started_at: Annotated[
        str | None, Field(description="When the usage started, e.g. '2026-11-23T09:15:00+07:00'.")
    ] = None,
    ended_at: Annotated[str | None, Field(description="When the usage ended, an instant with an offset.")] = None,
    parent_session_id: Annotated[
        str | None, Field(description="The parent session's id: for a subagent, a branch or a continuation.")
    ] = None,
    unattended: Annotated[
        bool, Field(description="True for a run with nobody in the loop (cron, scheduled). Default false.")
    ] = False,
    profile: Annotated[
        str | None, Field(description="The agent profile or home the usage came from, e.g. 'research'.")
    ] = None,
) -> str:
    tokens = {
        "input": input_tokens,
        "output": output_tokens,
        "cache_write_5m": cache_write_tokens,
        "cache_write_1h": cache_write_1h_tokens,
        "cache_read": cache_read_tokens,
        "reasoning": reasoning_tokens,
    }
    async with _get_session_and_user() as (session, user):
        return await _log_ai_usage(
            session,
            user,
            tool=tool,
            model=model,
            tokens=tokens,
            project_key=project_key,
            issue_ref=issue_ref,
            provider=provider,
            request_count=request_count,
            cost_type=cost_type,
            cost_amount=cost_amount,
            cost_currency=cost_currency,
            usage_date=usage_date,
            on_behalf_of=on_behalf_of,
            comments=comments,
            session_id=session_id,
            idempotency_key=idempotency_key,
            started_at=started_at,
            ended_at=ended_at,
            parent_session_id=parent_session_id,
            unattended=unattended,
            profile=profile,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_ai_usage"],
    summary=(
        "Read and manage AI usage entries: op list (project_key or issue_ref, or your own; filters), get, update "
        "(entry_id + fields; reporter entries change only project, issue, comments, billing), exclude, include. Never "
        "estimate token counts."
    ),
    params={
        "op": "",
        "entry_id": "get, update, exclude, include: the entry ID.",
        "project_key": "list: the project; update: move there ('' = unassigned).",
        "issue_ref": "list: only this issue; update: attribute to it ('' clears).",
        "session_id": "list: only your entries from this agent session.",
        "payer": "list: employer, employee or unknown; update: employer or employee.",
        "billing_account": "list: id, slug or 'none'; update: slug ('' clears).",
        "cost_amount": "update: e.g. '0.42' ('' without currency clears).",
    },
    description=(
        "Read and manage AI usage entries. Ops: list (a project's entries you may read with project_key, or "
        "issue_ref; without either, the entries logged in your name, unassigned ones included; filters "
        "user_login, tool, model, cost_type, date_from, date_to, excluded, unassigned, session_id, offset, limit; "
        "your own entries show the agent session they came from as session=, and session_id lists just that "
        "session's entries, to check what was attributed where); get "
        "(entry_id); update (entry_id plus the fields to change: project_key moves the entry, '' makes it "
        "unassigned; issue_ref, '' clears it; comments; and for entries not from the reporter the usage: tool, "
        "model, provider, usage_date, the token counts, request_count, cost_type, cost_amount + cost_currency; "
        "and on any entry the billing override: billing_account (slug of the entry user's own or an instance "
        "account; its payer becomes the entry's) or payer alone (employer or employee, no account), kept when the "
        "reporter sends the entry again; billing_account='' clears it); "
        "exclude / include (entry_id: leave an entry out of reports, or count it again). "
        "You may change entries logged in your name, or any with manage_ai_usage in their project. Entries "
        "from the reporter or an import keep their usage (only project, issue, comments and billing change) and are "
        "excluded rather than deleted. " + _NO_COUNTERS
    ),
)
async def specivo_ai_usage(  # noqa: PLR0913
    op: Annotated[
        Literal["list", "get", "update", "exclude", "include"],
        Field(description="One of: list, get, update, exclude, include."),
    ],
    entry_id: Annotated[int | None, Field(description="Entry ID, for get, update, exclude and include.")] = None,
    project_key: Annotated[
        str | None, Field(description="list: the project. update: move the entry there ('' = unassigned).")
    ] = None,
    issue_ref: Annotated[
        str | None, Field(description="list: only this issue. update: attribute to this issue ('' clears it).")
    ] = None,
    user_login: Annotated[str | None, Field(description="list with a project: only this user's entries.")] = None,
    tool: Annotated[str | None, Field(description="list: filter. update: new tool slug.")] = None,
    model: Annotated[str | None, Field(description="list: filter (aliases match). update: new model.")] = None,
    provider: Annotated[str | None, Field(description="update: new provider ('' clears it).")] = None,
    cost_type: Annotated[
        str | None, Field(description="list: filter. update: subscription, api, local, free or unknown.")
    ] = None,
    date_from: Annotated[str | None, Field(description="list: first day, YYYY-MM-DD.")] = None,
    date_to: Annotated[str | None, Field(description="list: last day, YYYY-MM-DD.")] = None,
    usage_date: Annotated[str | None, Field(description="update: new UTC day, YYYY-MM-DD.")] = None,
    excluded: Annotated[
        bool | None, Field(description="list: true for excluded entries only, false for counted ones only.")
    ] = None,
    unassigned: Annotated[bool | None, Field(description="list without a project: true for unassigned only.")] = None,
    session_id: Annotated[
        str | None,
        Field(description="list: only your own entries from this agent session (the session= value on your entries)."),
    ] = None,
    payer: Annotated[
        str | None,
        Field(
            description=(
                "list: only usage paid by employer, employee or unknown. "
                "update: employer or employee, for an override without an account."
            )
        ),
    ] = None,
    billing_account: Annotated[
        str | None,
        Field(
            description=(
                "list: only this billing account (id or slug), or 'none' for usage without one. "
                "update: slug of the billing account that paid ('' clears the override)."
            )
        ),
    ] = None,
    input_tokens: Annotated[int | None, Field(ge=0, description="update: new input token count.")] = None,
    output_tokens: Annotated[int | None, Field(ge=0, description="update: new output token count.")] = None,
    cache_write_tokens: Annotated[int | None, Field(ge=0, description="update: cache writes (5-minute).")] = None,
    cache_write_1h_tokens: Annotated[int | None, Field(ge=0, description="update: cache writes (1-hour).")] = None,
    cache_read_tokens: Annotated[int | None, Field(ge=0, description="update: cache reads.")] = None,
    reasoning_tokens: Annotated[int | None, Field(ge=0, description="update: reasoning tokens.")] = None,
    request_count: Annotated[int | None, Field(ge=0, description="update: number of requests.")] = None,
    cost_amount: Annotated[
        str | None, Field(description="update: what it cost, e.g. '0.42' ('' with no currency clears it).")
    ] = None,
    cost_currency: Annotated[str | None, Field(description="update: ISO currency of cost_amount.")] = None,
    comments: Annotated[str | None, Field(description="update: new note ('' clears it).")] = None,
    offset: Annotated[int, Field(description="list: entries to skip.", ge=0)] = 0,
    limit: Annotated[int, Field(description="list: max entries (1-100).", ge=1, le=100)] = 25,
) -> str:
    sent = {
        "input": input_tokens,
        "output": output_tokens,
        "cache_write_5m": cache_write_tokens,
        "cache_write_1h": cache_write_1h_tokens,
        "cache_read": cache_read_tokens,
        "reasoning": reasoning_tokens,
    }
    tokens = {name: count for name, count in sent.items() if count is not None}
    async with _get_session_and_user() as (session, user):
        return await _ai_usage(
            session,
            user,
            op,
            entry_id=entry_id,
            project_key=project_key,
            issue_ref=issue_ref,
            user_login=user_login,
            tool=tool,
            model=model,
            provider=provider,
            cost_type=cost_type,
            date_from=date_from,
            date_to=date_to,
            usage_date=usage_date,
            excluded=excluded,
            unassigned=unassigned,
            session_id=session_id,
            payer=payer,
            billing_account=billing_account,
            tokens=tokens or None,
            request_count=request_count,
            cost_amount=cost_amount,
            cost_currency=cost_currency,
            comments=comments,
            offset=offset,
            limit=limit,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_ai_usage_report"],
    summary=(
        "AI spend report in one currency: tokens, spend, API-equivalent value, leverage, grouped by group_by (user, "
        "version, sprint, model, tool, payer, ...), per period. project_key, or the whole instance (admins). Filters: "
        "dates or preset, issue_ref, release, sprint, payer."
    ),
    params={
        "project_key": "Project key; omit for the whole instance (admins).",
        "group_by": "Comma list: version, sprint, user, project, issue, tool, model, payer, ... ('' = total).",
        "period": "day, week or month buckets.",
        "rate_policy": "entry_date (default), latest or a date YYYY-MM-DD.",
        "attended": "'attended' or 'unattended'.",
        "profile": "Agent profile, or 'none'.",
        "billing_account": "Id or slug, or 'none'.",
        "issue_ref": "Only this issue's usage, e.g. ACME-12.",
    },
    description=(
        "AI spend report: AI usage grouped and totalled in one reporting currency. With project_key, the "
        "project's entries you may read; without it, the whole instance (administrators only). group_by is a "
        "comma list of version (the release), sprint, user, project, issue, tool, provider, model, cost_type,"
        " branch (default 'user'; '' for one total); an entry's release and sprint are its issue's, or those "
        "of the nearest parent issue that has one. period adds day, week or month buckets. Dates are UTC days"
        " (date_from, date_to) or a preset: 7d, 30d (default), this_month, last_month. Each row: entries, "
        "tokens, spend (marginal spend plus seat cost: subscription fees spread over the entries that used "
        "them, weighted by API-equivalent value), API-equivalent value (the same tokens at pay-per-use "
        "prices, not a bill) and leverage, and, where entries have measured agent time, agent_time (active "
        "time summed over agent threads, hours) and wall (wall clock: the union of their active spans, so "
        "parallel work counts once; not additive, the total's is computed over every entry). Amounts without "
        "an exchange rate are listed apart, never dropped. "
        "Seat cost shows only to administrators and to whoever reads every entry of the project. Rows are "
        "sorted by the grouping key; sort='spend' orders by spend. issue_ref narrows the report to one issue "
        "(its project's report; include_sub_issues adds the issues below it), e.g. for the spend total of a "
        "closing note. release and sprint narrow it to one release or sprint (a name in project_key, or an "
        "id; 'none' for entries without one), e.g. release='1.0' for what a release cost."
        "\n\nWho paid: group_by payer, billing_account and route; filter with payer (employer, employee, "
        "unknown), billing_account (an id or slug, 'none' for entries without one) and route ('none' for "
        "none). scope='organization' leaves out personal usage (no project, or a project whose payer default "
        "is employee). The reply ends with the totals per payer (spend, API-equivalent value, leverage). A "
        "personal billing account you may not see shows as 'Personal account'. reimbursable (what an employee "
        "may claim: the account's reimburse share x (seat cost + marginal spend) of employee-paid usage in "
        "projects whose payer default is employer) shows to administrators, and to a person whose report is "
        "narrowed to their own usage (user_login), where seat cost shows."
    ),
)
async def specivo_ai_usage_report(  # noqa: PLR0913
    project_key: Annotated[str | None, Field(description="Uppercase project key; omit for the instance.")] = None,
    group_by: Annotated[
        str | None,
        Field(
            description=(
                "Comma list: version, sprint, user, project, issue, tool, provider, model, cost_type, branch, "
                "attended (attended or unattended runs), profile (the agent profile), payer, billing_account, "
                "route."
            )
        ),
    ] = None,
    period: Annotated[
        str | None, Field(description="day, week or month buckets; coarsened when the range would need over 120.")
    ] = None,
    date_from: Annotated[str | None, Field(description="First UTC day, YYYY-MM-DD.")] = None,
    date_to: Annotated[str | None, Field(description="Last UTC day, YYYY-MM-DD (included).")] = None,
    preset: Annotated[str | None, Field(description="7d, 30d, this_month or last_month (without dates).")] = None,
    currency: Annotated[str | None, Field(description="ISO code; default the reporting currency.")] = None,
    rate_policy: Annotated[
        str | None, Field(description="entry_date (default), latest, or a fixed date YYYY-MM-DD.")
    ] = None,
    include_seat_cost: Annotated[bool, Field(description="Allocate subscription fees (default true).")] = True,
    user_login: Annotated[str | None, Field(description="Only this user's usage.")] = None,
    tool: Annotated[str | None, Field(description="Only this tool slug.")] = None,
    model: Annotated[str | None, Field(description="Only this model.")] = None,
    cost_type: Annotated[str | None, Field(description="subscription, api, local, free or unknown.")] = None,
    sort: Annotated[str, Field(description="key (default) or spend.")] = "key",
    issue_ref: Annotated[
        str | None, Field(description="Only this issue's usage, e.g. ACME-12 (project_key may be left out).")
    ] = None,
    include_sub_issues: Annotated[
        bool, Field(description="With issue_ref: also the usage of the issues below it.")
    ] = False,
    release: Annotated[
        str | None, Field(description="Only this release: a version name (in project_key) or id, or 'none'.")
    ] = None,
    sprint: Annotated[
        str | None, Field(description="Only this sprint: a sprint name (in project_key) or id, or 'none'.")
    ] = None,
    attended: Annotated[
        str | None, Field(description="'attended' or 'unattended' (cron, scheduled runs with nobody in the loop).")
    ] = None,
    profile: Annotated[
        str | None, Field(description="Only this agent profile, e.g. 'research', or 'none' for usage without one.")
    ] = None,
    payer: Annotated[str | None, Field(description="Only usage paid by: employer, employee or unknown.")] = None,
    billing_account: Annotated[
        str | None, Field(description="Only this billing account: an id or slug, or 'none' for usage without one.")
    ] = None,
    route: Annotated[
        str | None, Field(description="Only this route (the backend the usage went through), or 'none'.")
    ] = None,
    scope: Annotated[
        str | None, Field(description="'all' (default) or 'organization' (personal usage left out).")
    ] = None,
) -> str:
    async with _get_session_and_user() as (session, user):
        return await _ai_usage_report(
            session,
            user,
            project_key=project_key,
            date_from=date_from,
            date_to=date_to,
            preset=preset,
            group_by=group_by,
            period=period,
            currency=currency,
            rate_policy=rate_policy,
            include_seat_cost=include_seat_cost,
            user_login=user_login,
            tool=tool,
            model=model,
            cost_type=cost_type,
            sort=sort,
            issue_ref=issue_ref,
            include_sub_issues=include_sub_issues,
            release=release,
            sprint=sprint,
            attended=attended,
            profile=profile,
            payer=payer,
            billing_account=billing_account,
            route=route,
            scope=scope,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_ai_subscriptions"],
    summary=(
        "Your flat-rate AI subscriptions (seats): op list, presets (plan keys and prices), add (periods), update, end, "
        "delete (prefer end). Admins: company seat plans (company=true) and members, add_member, end_member, "
        "remove_member. Needs an unlimited personal key."
    ),
    params={
        "op": "",
        "user": "Another person's login (admins) or the member's login.",
        "subscription_id": "The subscription or company plan ID.",
        "starts_on": "First day, YYYY-MM-DD.",
        "ends_on": "Last day, YYYY-MM-DD (update: '' reopens).",
    },
    description=(
        "Manage the personal flat-rate AI subscriptions (Claude Pro/Max, ChatGPT Plus/Pro, Cursor, Copilot, "
        "Google AI) of the person behind your API key, e.g. registered from their invoices. Ops: list (your "
        "subscriptions; administrators may pass user, a login, for someone else's; active_on, offset, limit); "
        "presets (the plan presets with suggested US list prices, to map an invoice to a plan_key); add "
        "(periods: one or more periods in one call, each with plan_key, or a custom plan with provider and "
        "plan_name, plus amount, currency, billing_period, starts_on, ends_on, notes; all or nothing: when "
        "any period is invalid nothing is added and every problem is listed; administrators may pass user); "
        "update (subscription_id plus the fields to change; ends_on='' reopens it); end (subscription_id, "
        "ends_on, default today UTC); delete (subscription_id; prefer end: deleting removes the plan from "
        "past spend reports). One invoice period is one subscription period: register the amount actually "
        "charged, tax included, in its currency, and set ends_on on each period that was followed by "
        "another. Days are UTC and both ends count. Results show the plan, amount, dates and the tools "
        "covered, and warn when periods of one plan family (same provider and tools) overlap or leave a "
        "gap; warnings never refuse anything. Needs an unlimited personal API key: a project-limited key "
        "and a service account are refused. Changing needs self-service on (the default) unless you are an "
        "administrator. Company seat plans (administrators): list and add with company=true (each period with "
        "seat_count; the fee may be '0'); update, end and delete take a company plan's subscription_id; "
        "members (subscription_id) lists who holds a seat; add_member (subscription_id, user, starts_on default "
        "today, ends_on); end_member (subscription_id, member_id or user, ends_on default today: the months "
        "before keep their seat cost); remove_member (subscription_id, member_id: for mistakes only). Each "
        "member carries one seat's share of the fee; the employer pays it, so it is never reimbursable."
    ),
)
async def specivo_ai_subscriptions(  # noqa: PLR0913
    op: Annotated[
        Literal[
            "list", "presets", "add", "update", "end", "delete", "members", "add_member", "end_member", "remove_member"
        ],
        Field(
            description="One of: list, presets, add, update, end, delete, members, add_member, end_member, "
            "remove_member."
        ),
    ],
    user: Annotated[
        str | None,
        Field(
            description="list, add: another person's login (administrators only); add_member, end_member: the "
            "member's login."
        ),
    ] = None,
    periods: Annotated[
        list[SubscriptionPeriod] | None, Field(description="add: the periods to register (1-50).")
    ] = None,
    subscription_id: Annotated[
        int | None, Field(description="update, end, delete and the member ops: the subscription or company plan ID.")
    ] = None,
    company: Annotated[
        bool, Field(description="list, add: company seat plans instead of personal ones (administrators).")
    ] = False,
    seat_count: Annotated[int | None, Field(description="update: a company plan's number of seats.", ge=1)] = None,
    member_id: Annotated[int | None, Field(description="end_member, remove_member: the member ID.")] = None,
    plan_key: Annotated[str | None, Field(description="update: a preset key or 'custom'.")] = None,
    provider: Annotated[str | None, Field(description="update: the provider.")] = None,
    plan_name: Annotated[str | None, Field(description="update: the plan name.")] = None,
    tool_slugs: Annotated[
        list[str] | None, Field(description="update: the tools covered ([] = the tools of the provider).")
    ] = None,
    amount: Annotated[
        str | int | float | None, Field(description="update: the fee per period as a string, e.g. '112.00'.")
    ] = None,
    currency: Annotated[str | None, Field(description="update: ISO currency code.")] = None,
    billing_period: Annotated[str | None, Field(description="update: month or year.")] = None,
    starts_on: Annotated[
        str | None, Field(description="update, add_member: first day, YYYY-MM-DD (add_member: default today UTC).")
    ] = None,
    ends_on: Annotated[
        str | None,
        Field(
            description="update, end, add_member, end_member: last day, YYYY-MM-DD (update: '' reopens; end, "
            "end_member: default today UTC)."
        ),
    ] = None,
    notes: Annotated[str | None, Field(description="update: new notes ('' clears them).")] = None,
    active_on: Annotated[str | None, Field(description="list: only subscriptions running on this UTC day.")] = None,
    offset: Annotated[int, Field(description="list: subscriptions to skip.", ge=0)] = 0,
    limit: Annotated[int, Field(description="list: max subscriptions (1-200).", ge=1, le=200)] = 50,
) -> str:
    changes = {
        "plan_key": plan_key,
        "provider": provider,
        "plan_name": plan_name,
        "tool_slugs": tool_slugs,
        "amount": amount,
        "currency": currency,
        "billing_period": billing_period,
        "starts_on": starts_on,
        "ends_on": ends_on,
        "notes": notes,
        "seat_count": seat_count,
    }
    async with _get_session_and_user() as (session, caller):
        return await _ai_subscriptions(
            session,
            caller,
            op,
            user_login=user,
            periods=periods,
            subscription_id=subscription_id,
            changes=changes,
            ends_on=ends_on,
            starts_on=starts_on,
            active_on=active_on,
            company=company,
            member_id=member_id,
            offset=offset,
            limit=limit,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_ai_billing_accounts"],
    summary=(
        "AI billing accounts (gateway, subscription, api_key, local) and who pays (employer or employee): op list, "
        "create, update, deactivate (never deleted). owner='instance' for company accounts (admins). Needs an unlimited"
        " key."
    ),
    params={
        "op": "",
        "owner": "'instance' for company accounts, or a login (admins).",
        "reimburse_share": "0 to 1 as a string, e.g. '0.5'; '' clears.",
    },
    description=(
        "Manage AI billing accounts: what AI usage is paid through (a corporate gateway, a company plan, a "
        "personal subscription or API key, a local model) and who pays (employer or employee). Ops: list "
        "(the instance accounts and yours; owner='instance' for the company accounts only, or a login for "
        "someone else's, administrators only; include_inactive); create (slug, name, kind, payer, plus "
        "reimburse_share, route_patterns, tool_slugs, default_cost_type; owner='instance' creates a company "
        "account, administrators only; otherwise it is yours, or the named person's for administrators); "
        "update (account_id plus the fields to change; is_active=true switches an account on again; '' "
        "clears reimburse_share or default_cost_type); deactivate (account_id; accounts are never deleted). "
        "kind: gateway, subscription, api_key or local. payer: employer or employee. reimburse_share: 0 to 1 "
        "as a string such as '0.5', the part an employer pays back, employee-paid accounts only. "
        "route_patterns: case-insensitive patterns (* wildcard) over the route a reporter sends, e.g. a "
        "gateway's provider id. tool_slugs: the tools covered ([] = every tool). default_cost_type: "
        "subscription, api, local or free, used when a record gives none. Creating an account with route "
        "patterns, or changing its payer, patterns, tools, default cost type or state, re-resolves the "
        "usage it affects. Needs an unlimited API key. Changing your own needs AI subscription self-service "
        "on (the default) unless you are an administrator."
    ),
)
async def specivo_ai_billing_accounts(  # noqa: PLR0913
    op: Annotated[
        Literal["list", "create", "update", "deactivate"],
        Field(description="One of: list, create, update, deactivate."),
    ],
    owner: Annotated[
        str | None,
        Field(description="list, create: 'instance' for company accounts, or a login (administrators only)."),
    ] = None,
    account_id: Annotated[int | None, Field(description="update, deactivate: the account ID.")] = None,
    slug: Annotated[str | None, Field(description="create, update: what a reporter sends as billing_account.")] = None,
    name: Annotated[str | None, Field(description="create, update: display name.")] = None,
    kind: Annotated[str | None, Field(description="create, update: gateway, subscription, api_key or local.")] = None,
    payer: Annotated[str | None, Field(description="create, update: employer or employee.")] = None,
    reimburse_share: Annotated[
        str | int | float | None, Field(description="create, update: 0 to 1 as a string, e.g. '0.5'; '' clears.")
    ] = None,
    route_patterns: Annotated[
        list[str] | None, Field(description="create, update: route patterns, e.g. ['corp-*'] ([] clears).")
    ] = None,
    tool_slugs: Annotated[
        list[str] | None, Field(description="create, update: tools covered ([] = every tool).")
    ] = None,
    default_cost_type: Annotated[
        str | None, Field(description="create, update: subscription, api, local or free; '' clears.")
    ] = None,
    is_active: Annotated[bool | None, Field(description="update: true switches the account on again.")] = None,
    include_inactive: Annotated[bool, Field(description="list: also accounts that are switched off.")] = False,
) -> str:
    changes = {
        "slug": slug,
        "name": name,
        "kind": kind,
        "payer": payer,
        "reimburse_share": reimburse_share,
        "route_patterns": route_patterns,
        "tool_slugs": tool_slugs,
        "default_cost_type": default_cost_type,
        "is_active": is_active,
    }
    async with _get_session_and_user() as (session, caller):
        return await _ai_billing_accounts(
            session,
            caller,
            op,
            owner=owner,
            account_id=account_id,
            changes=changes,
            include_inactive=include_inactive,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_ai_reimbursement_claims"],
    summary=(
        "Monthly AI reimbursement claims for self-paid usage in company projects: op list, get, create (month YYYY-MM, "
        "ended), refresh, submit, withdraw, delete, export (CSV); admins approve, reject, paid. Needs an unlimited key."
    ),
    params={
        "op": "",
        "claim_id": "Every op but list and create: the claim ID.",
        "currency": "create: ISO currency code.",
        "user": "list: a login, or 'all' (admins).",
    },
    description=(
        "AI reimbursement claims: an employee claims back, once a month, the reimbursable part of the AI usage "
        "they paid for themselves in company projects (each account's reimburse_share x (seat cost + marginal "
        "spend)), and an administrator approves it. Ops: list (your claims; user=login or 'all' for others', "
        "administrators only; status filter); get (claim_id: the claim and its frozen entries); create (month "
        "YYYY-MM of a month that has ended, optional currency and note: a draft priced from that month); "
        "refresh (claim_id, optional note: a draft takes the current figures); submit (claim_id: draft -> "
        "submitted, amounts frozen from now on); withdraw (claim_id: submitted -> draft); delete (claim_id: a "
        "draft or rejected claim); approve, reject (optional reason the holder reads) and paid (claim_id; "
        "administrators, never on their own claim); export (claim_id: CSV). A submitted claim never changes: "
        "entries edited, re-priced, re-billed, excluded or deleted later are reported as CHANGED instead. "
        "Statuses: draft, submitted, approved, paid, rejected. Needs an unlimited API key of a person."
    ),
)
async def specivo_ai_reimbursement_claims(
    op: Annotated[
        Literal[
            "list", "get", "create", "refresh", "submit", "withdraw", "approve", "reject", "paid", "delete", "export"
        ],
        Field(
            description=("One of: list, get, create, refresh, submit, withdraw, approve, reject, paid, delete, export.")
        ),
    ],
    claim_id: Annotated[int | None, Field(description="Every op but list and create: the claim ID.")] = None,
    month: Annotated[str | None, Field(description="create: the month, YYYY-MM (it must have ended).")] = None,
    currency: Annotated[
        str | None, Field(description="create: ISO currency code (default: the instance reporting currency).")
    ] = None,
    note: Annotated[str | None, Field(description="create, refresh: your note ('' clears it on refresh).")] = None,
    reason: Annotated[str | None, Field(description="reject: the reason the holder reads.")] = None,
    user: Annotated[
        str | None, Field(description="list: a login, or 'all' for everyone's claims (administrators only).")
    ] = None,
    status: Annotated[str | None, Field(description="list: draft, submitted, approved, paid or rejected.")] = None,
) -> str:
    async with _get_session_and_user() as (session, caller):
        return await _ai_reimbursement_claims(
            session,
            caller,
            op,
            claim_id=claim_id,
            month=month,
            currency=currency,
            note=note,
            reason=reason,
            user=user,
            status=status,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_ai_spend_budgets"],
    summary=(
        "Monthly AI spend budgets on a billing account or a payer, alerting at thresholds (default [80, 100]): op list,"
        " create, update, delete. amount is a decimal string, e.g. '500'. Needs an unlimited key."
    ),
    params={
        "op": "",
        "billing_account": "create: an id or slug.",
    },
    description=(
        "AI spend budgets: a monthly budget on a billing account (a company gateway or plan, or your own "
        "account) or on everything one payer pays (employer or employee), with alerts mailed to administrators "
        "and the account holder when spend reaches a threshold, once per threshold and month. Spend is the "
        "instance spend report's (marginal spend plus seat cost) for the calendar month so far, in the budget's "
        "currency. Ops: list (administrators see every budget, anyone else the budgets on their own accounts, "
        "each with this month's spend and percent); create (billing_account as an id or slug, or payer "
        "(administrators only), plus amount and currency, optional thresholds); update (budget_id plus amount, "
        "currency, thresholds or is_active); delete (budget_id). amount is a decimal string such as '500'. "
        "thresholds: whole percents from 1 to 1000, at most 5, default [80, 100]. Budgets on company accounts "
        "and payers are for administrators; your own needs AI subscription self-service on. Needs an unlimited "
        "API key."
    ),
)
async def specivo_ai_spend_budgets(
    op: Annotated[
        Literal["list", "create", "update", "delete"], Field(description="One of: list, create, update, delete.")
    ],
    budget_id: Annotated[int | None, Field(description="update, delete: the budget ID.")] = None,
    billing_account: Annotated[
        str | int | None, Field(description="create: the billing account, an id or slug (yours first).")
    ] = None,
    payer: Annotated[
        str | None, Field(description="create: employer or employee, for a budget on that payer's whole spend.")
    ] = None,
    amount: Annotated[
        str | int | None, Field(description="create, update: the monthly budget as a string, e.g. '500'.")
    ] = None,
    currency: Annotated[str | None, Field(description="create, update: ISO currency code, e.g. USD.")] = None,
    thresholds: Annotated[
        list[int] | None, Field(description="create, update: alert percents, e.g. [50, 80, 100].")
    ] = None,
    is_active: Annotated[bool | None, Field(description="create, update: false pauses the alerts.")] = None,
) -> str:
    values = {
        "amount": str(amount) if isinstance(amount, int) and not isinstance(amount, bool) else amount,
        "currency": currency,
        "thresholds": thresholds,
        "is_active": is_active,
    }
    async with _get_session_and_user() as (session, caller):
        return await _ai_spend_budgets(
            session,
            caller,
            op,
            budget_id=budget_id,
            billing_account=billing_account,
            payer=payer,
            values=values,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_versions"],
    summary="List a project's versions (releases) with ID, status and due date; the ID is fixed_version_id on issues.",
)
async def specivo_list_versions(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List project versions/milestones with status and due dates.

    Use the version ID with specivo_create_issue(fixed_version_id=) or specivo_update_issue(fixed_version_id=).
    """
    async with _get_session_and_user() as (session, user):
        return await _list_versions(session, user, project_key)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_version_issues"],
    summary=(
        "List the issues of a version (version_id from specivo_list_versions; 0 = no version). fields: minimal, default"
        " or full."
    ),
    params={
        "version_id": "From specivo_list_versions; 0 = issues without a version.",
        "fields": "",
    },
)
async def specivo_list_version_issues(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    version_id: Annotated[
        int,
        Field(description="Version ID from list_versions. Use 0 for unversioned issues."),
    ],
    fields: Annotated[
        Literal["minimal", "default", "full"],
        Field(
            description=(
                "Field level: 'minimal' (key+subject), "
                "'default' (+status/tracker/priority/assignee/hours), "
                "'full' (+description/done/metadata)."
            ),
        ),
    ] = "default",
    offset: Annotated[int, Field(description="Number of issues to skip (pagination).", ge=0)] = 0,
    limit: Annotated[int, Field(description="Max issues to return (1-100).", ge=1, le=100)] = 25,
) -> str:
    """List issues assigned to a version/release, or unversioned issues (version_id=0).

    Field levels control output verbosity to save tokens:
    - minimal: display_key and subject only
    - default: adds status, tracker, priority, assigned_to and the hours
    - full: adds description (first 200 chars), done_ratio, sprint_id, metadata

    At default and full, a 'Hours (N issues): estimated 40h, original 36h,
    remaining 12h, spent 30.5h' line under the header totals every issue of
    the version (not just this page), and each issue line ends with
    '[hours: est 4h, orig 4h, rem 2h, spent 1.5h]' (only the values it has).
    Spent is people's logged time, as the issue page's "Time logged" (no
    agent-logged entries or measured agent time), shown only with the
    view_time_entries permission.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_version_issues(session, user, project_key, version_id, fields, offset, limit)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_create_version"],
    summary="Create a version (release) in a project; status open (default), locked or closed; due_date YYYY-MM-DD.",
)
async def specivo_create_version(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Version name, e.g. 'v1.2.0'.")],
    description: Annotated[str | None, Field(description="Version description.")] = None,
    status: Annotated[Literal["open", "locked", "closed"], Field(description="One of: open, locked, closed.")] = "open",
    due_date: Annotated[str | None, Field(description="Due date in YYYY-MM-DD format.")] = None,
) -> str:
    """Create a new version/milestone in a project.

    Status can be: open (default), locked, or closed.
    """
    from datetime import date

    parsed_date: date | None = date.fromisoformat(due_date) if due_date else None

    async with _get_session_and_user() as (session, user):
        return await _create_version(session, user, project_key, name, description, status, parsed_date)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_update_version"],
    summary=(
        "Update a version (version_id from specivo_list_versions); pass only the fields to change. due_date YYYY-MM-DD."
    ),
)
async def specivo_update_version(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    version_id: Annotated[int, Field(description="Version ID from specivo_list_versions.")],
    name: Annotated[str | None, Field(description="New version name.")] = None,
    description: Annotated[str | None, Field(description="New description.")] = None,
    status: Annotated[
        Literal["open", "locked", "closed"] | None, Field(description="One of: open, locked, closed.")
    ] = None,
    due_date: Annotated[str | None, Field(description="Due date in YYYY-MM-DD format.")] = None,
) -> str:
    """Update an existing version/milestone.

    Only pass fields you want to change.
    """
    from datetime import date

    parsed_date: date | None = date.fromisoformat(due_date) if due_date else None

    async with _get_session_and_user() as (session, user):
        return await _update_version(
            session,
            user,
            project_key,
            version_id,
            name,
            description,
            status,
            parsed_date,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_delete_version"],
    summary="Destructive: delete a version (version_id from specivo_list_versions). Refused while issues target it.",
)
async def specivo_delete_version(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    version_id: Annotated[int, Field(description="Version ID from specivo_list_versions.")],
) -> str:
    """Delete a version/milestone.

    Fails with an error message if any issues still reference this version.
    Reassign or clear fixed_version_id on those issues first.
    """
    async with _get_session_and_user() as (session, user):
        return await _delete_version(session, user, project_key, version_id)


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_tags"],
    summary="List a project's tags with colors and usage counts. Call before tagging and reuse existing names.",
)
async def specivo_list_tags(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List a project's tags with their colors and usage counts.

    Tags are flat, case-insensitively-unique labels shared by issues and wiki
    pages. Use a tag ID with specivo_update_tag / specivo_delete_tag.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_tags(session, user, project_key)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_create_tag"],
    summary=(
        "Create a project tag with an optional hex color. Needs manage_project; specivo_tag(op='add') also creates tags"
        " on the fly."
    ),
)
async def specivo_create_tag(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Tag name (unique per project, case-insensitive).")],
    color: Annotated[str | None, Field(description="Optional hex color, e.g. '#4f9d6c'.")] = None,
) -> str:
    """Create a project tag. Requires the 'manage_project' permission.

    Members can also create tags on the fly via specivo_tag(op='add'); this
    tool is for explicit vocabulary curation.
    """
    async with _get_session_and_user() as (session, user):
        return await _create_tag(session, user, project_key, name, color)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_update_tag"],
    summary="Rename or recolor a tag (tag_id from specivo_list_tags). Needs manage_project.",
)
async def specivo_update_tag(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    tag_id: Annotated[int, Field(description="Tag ID from specivo_list_tags.")],
    name: Annotated[str | None, Field(description="New tag name.")] = None,
    color: Annotated[str | None, Field(description="New hex color, e.g. '#4f9d6c'.")] = None,
) -> str:
    """Rename or recolor a tag. Requires the 'manage_project' permission."""
    async with _get_session_and_user() as (session, user):
        return await _update_tag(session, user, project_key, tag_id, name, color)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_delete_tag"],
    summary="Destructive: delete a tag and detach it everywhere (tag_id from specivo_list_tags). Needs manage_project.",
)
async def specivo_delete_tag(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    tag_id: Annotated[int, Field(description="Tag ID from specivo_list_tags.")],
) -> str:
    """Delete a tag and detach it from all entities. Requires 'manage_project'."""
    async with _get_session_and_user() as (session, user):
        return await _delete_tag(session, user, project_key, tag_id)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_tag"],
    summary=(
        "Get, add, remove or set the tags on an issue ('ACME-12') or wiki page ('wiki:ACME/slug'). add/set create "
        "missing names; reuse names from specivo_list_tags."
    ),
    params={
        "target_ref": "'ACME-12' or 'wiki:ACME/slug'.",
        "op": "",
        "value": "A tag name or list; set: the full list.",
    },
)
async def specivo_tag(
    target_ref: Annotated[
        str,
        Field(
            description=(
                "Entity to tag: an issue ref ('ACME-12' or 'issue:ACME-12') or a wiki page ('wiki:ACME/some-slug')."
            ),
        ),
    ],
    op: Annotated[Literal["get", "add", "remove", "set"], Field(description="One of: get, add, remove, set.")],
    value: Annotated[
        Any,
        Field(
            default=None,
            description=(
                "Tag name or list of names. For 'set', the full desired list. "
                "Ignored for 'get'. New names are created on the fly for add/set."
            ),
        ),
    ] = None,
) -> str:
    """Read or mutate the tags on an issue or wiki page.

    Ops: get (list current tags), add (apply one or more, creating new tags as
    needed), remove (detach by name), set (replace the full tag set). Requires
    project access; mutations are recorded in the audit log.
    """
    async with _get_session_and_user() as (session, user):
        return await _tag(session, user, target_ref, op, value)


# ---------------------------------------------------------------------------
# Recurring patterns
# ---------------------------------------------------------------------------


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_recurring_patterns"],
    summary=(
        "List a project's recurring task patterns with rule, anchor mode and next occurrence; pattern IDs for the other"
        " recurring tools."
    ),
)
async def specivo_list_recurring_patterns(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List recurring task patterns for a project with rule, anchor mode and next occurrence.

    Requires the 'view_issues' permission. Use a pattern ID with the other
    recurring-pattern tools (update, delete, skip, list occurrences).
    """
    async with _get_session_and_user() as (session, user):
        return await _list_recurring_patterns(session, user, project_key)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_create_recurring_pattern"],
    summary=(
        "Create a recurring task pattern that generates issues on a schedule. Needs manage_recurring_tasks. Choose "
        "anchor_mode ('fixed' calendar, 'flexible' after completion) and an IANA timezone; template_tracker_id from "
        "specivo_list_lookups."
    ),
    params={
        "template_subject": "Subject; macros {{year}} {{month}} {{day}} {{weekday}} {{quarter}}.",
        "dtstart": "Series anchor, ISO 8601, e.g. '2026-01-05T09:00:00'.",
        "byday": "Weekday tokens, e.g. 'MO,WE,FR' or '1MO,-1FR'.",
        "rrule_raw": "Full RFC 5545 RRULE; overrides the structured fields.",
        "anchor_mode": "'fixed' (calendar) or 'flexible' (after the previous one closes).",
        "base_date_strategy": "flexible: anchor on the schedule or on completion.",
        "timezone": "IANA zone, e.g. 'Asia/Bangkok' (default UTC).",
        "template_description": "Description; same date macros.",
        "freq": "",
    },
)
async def specivo_create_recurring_pattern(  # noqa: PLR0913
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Human-readable pattern name, e.g. 'Weekly status report'.")],
    template_subject: Annotated[
        str,
        Field(
            description=(
                "Subject line for every generated issue. Supports date macros that "
                "expand per occurrence: {{year}}, {{quarter}}, {{month}}, "
                "{{month_num}}, {{day}}, {{weekday}} — e.g. '{{month}} {{year}} report'."
            )
        ),
    ],
    template_tracker_id: Annotated[
        int, Field(description="Tracker ID for generated issues (from specivo_list_lookups).")
    ],
    freq: Annotated[
        Literal["daily", "weekly", "monthly", "yearly"],
        Field(description="Recurrence frequency: one of daily, weekly, monthly, yearly."),
    ],
    dtstart: Annotated[
        str,
        Field(
            description=(
                "Series anchor as an ISO-8601 datetime, e.g. '2026-01-05T09:00:00'. "
                "Interpreted in the pattern timezone; naive input is treated as UTC."
            )
        ),
    ],
    rrule_interval: Annotated[int, Field(description="Interval between occurrences (e.g. 2 = every other week).")] = 1,
    byday: Annotated[
        str | None,
        Field(
            description=(
                "Comma-separated weekday tokens for weekly/monthly rules, e.g. 'MO,WE,FR' "
                "or positional '1MO,-1FR'. Leave empty for daily/simple rules."
            )
        ),
    ] = None,
    rrule_count: Annotated[int | None, Field(description="Total number of occurrences before the series ends.")] = None,
    rrule_raw: Annotated[
        str | None,
        Field(
            description=(
                "Escape hatch: a full RFC 5545 RRULE string (e.g. "
                "'FREQ=MONTHLY;BYDAY=3WE'). When set it overrides the structured "
                "BY* fields. Prefer the structured params unless you need a rule "
                "they cannot express."
            )
        ),
    ] = None,
    anchor_mode: Annotated[
        Literal["fixed", "flexible"],
        Field(
            description=(
                "'fixed' = occurrences fire on the calendar schedule regardless of "
                "completion (overdue instances stack up). 'flexible' = the next "
                "instance is only generated after the previous one is closed. Choose "
                "deliberately: 'fixed' for calendar events, 'flexible' for chores."
            )
        ),
    ] = "fixed",
    base_date_strategy: Annotated[
        Literal["scheduled", "completion"],
        Field(
            description=(
                "For flexible mode: 'scheduled' anchors the next occurrence on the "
                "schedule; 'completion' anchors it on when the prior instance closed."
            )
        ),
    ] = "scheduled",
    timezone: Annotated[
        str,
        Field(
            description=(
                "IANA timezone for occurrence computation, e.g. 'America/New_York'. "
                "Set this correctly: it determines local occurrence dates and DST "
                "handling. Defaults to UTC."
            )
        ),
    ] = "UTC",
    template_description: Annotated[
        str | None,
        Field(
            description=(
                "Description applied to every generated issue. Supports the same date "
                "macros as template_subject ({{year}}, {{month}}, {{weekday}}, ...)."
            )
        ),
    ] = None,
    template_priority_id: Annotated[
        int | None, Field(description="Priority ID for generated issues (from specivo_list_lookups).")
    ] = None,
    template_assigned_to_id: Annotated[int | None, Field(description="User ID to assign generated issues to.")] = None,
    creation_lead_time_days: Annotated[
        int,
        Field(description="How many days ahead occurrences are materialised into issues."),
    ] = 30,
    enabled: Annotated[bool, Field(description="Whether the pattern actively generates issues.")] = True,
) -> str:
    """Create a recurring task pattern that generates issues on a schedule.

    Requires the 'manage_recurring_tasks' permission.

    Set anchor_mode deliberately ('fixed' for calendar-driven series, 'flexible'
    for complete-then-recur chores) and timezone to the correct IANA zone. Use
    the structured freq/rrule_interval/byday fields for common rules; byday is a
    comma-separated token list ('MO,WE,FR'). For rules the structured fields
    cannot express, pass a full RFC 5545 string via rrule_raw.

    The template_subject and template_description support date macros that expand
    for each generated occurrence (in the pattern timezone), so issues are not
    identical duplicates: {{year}}, {{quarter}}, {{month}}, {{month_num}}, {{day}},
    {{weekday}}. Month and weekday names are localized to the workspace language.
    """
    async with _get_session_and_user() as (session, user):
        return await _create_recurring_pattern(
            session,
            user,
            project_key,
            name,
            template_subject,
            template_tracker_id,
            freq,
            dtstart,
            rrule_interval,
            byday,
            rrule_count,
            rrule_raw,
            anchor_mode,
            base_date_strategy,
            timezone,
            template_description,
            template_priority_id,
            template_assigned_to_id,
            creation_lead_time_days,
            enabled,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_update_recurring_pattern"],
    summary=(
        "Update a recurring pattern (pattern_id from specivo_list_recurring_patterns); only future occurrences change. "
        "Needs manage_recurring_tasks."
    ),
)
async def specivo_update_recurring_pattern(  # noqa: PLR0913
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    pattern_id: Annotated[int, Field(description="Pattern ID from specivo_list_recurring_patterns.")],
    name: Annotated[str | None, Field(description="New pattern name.")] = None,
    template_subject: Annotated[str | None, Field(description="New subject for generated issues.")] = None,
    template_description: Annotated[str | None, Field(description="New description for generated issues.")] = None,
    freq: Annotated[
        Literal["daily", "weekly", "monthly", "yearly"] | None,
        Field(description="New frequency: daily, weekly, monthly, or yearly."),
    ] = None,
    rrule_interval: Annotated[int | None, Field(description="New interval between occurrences.")] = None,
    byday: Annotated[
        str | None,
        Field(description="New comma-separated weekday tokens, e.g. 'MO,WE,FR'."),
    ] = None,
    rrule_count: Annotated[int | None, Field(description="New total occurrence count.")] = None,
    rrule_raw: Annotated[str | None, Field(description="New raw RFC 5545 RRULE string (overrides BY* fields).")] = None,
    anchor_mode: Annotated[
        Literal["fixed", "flexible"] | None, Field(description="New anchor mode: 'fixed' or 'flexible'.")
    ] = None,
    base_date_strategy: Annotated[
        Literal["scheduled", "completion"] | None,
        Field(description="New base-date strategy: 'scheduled' or 'completion'."),
    ] = None,
    dtstart: Annotated[str | None, Field(description="New ISO-8601 series anchor datetime.")] = None,
    timezone: Annotated[str | None, Field(description="New IANA timezone.")] = None,
    creation_lead_time_days: Annotated[int | None, Field(description="New look-ahead window in days.")] = None,
    enabled: Annotated[bool | None, Field(description="Enable or disable the pattern.")] = None,
) -> str:
    """Update a recurring task pattern. Only pass fields you want to change.

    Requires the 'manage_recurring_tasks' permission. Editing a pattern affects
    future occurrences only; issues already generated are left untouched.
    """
    async with _get_session_and_user() as (session, user):
        return await _update_recurring_pattern(
            session,
            user,
            project_key,
            pattern_id,
            name,
            template_subject,
            template_description,
            freq,
            rrule_interval,
            byday,
            rrule_count,
            rrule_raw,
            anchor_mode,
            base_date_strategy,
            dtstart,
            timezone,
            creation_lead_time_days,
            enabled,
        )


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_delete_recurring_pattern"],
    summary="Destructive: delete a recurring pattern; issues it generated stay. Needs manage_recurring_tasks.",
)
async def specivo_delete_recurring_pattern(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    pattern_id: Annotated[int, Field(description="Pattern ID from specivo_list_recurring_patterns.")],
) -> str:
    """Delete a recurring task pattern.

    Requires the 'manage_recurring_tasks' permission. Issues already generated by
    the pattern survive (their link is cleared); skip/override exceptions are removed.
    """
    async with _get_session_and_user() as (session, user):
        return await _delete_recurring_pattern(session, user, project_key, pattern_id)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_skip_recurrence_occurrence"],
    summary=(
        "Skip one occurrence of a recurring pattern (occurrence_at from specivo_list_recurrence_occurrences); an "
        "untouched issue already generated for it is removed. Needs manage_recurring_tasks."
    ),
    params={
        "occurrence_at": "ISO 8601 datetime from specivo_list_recurrence_occurrences.",
    },
)
async def specivo_skip_recurrence_occurrence(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    pattern_id: Annotated[int, Field(description="Pattern ID from specivo_list_recurring_patterns.")],
    occurrence_at: Annotated[
        str,
        Field(
            description=(
                "The scheduled occurrence to skip, as an ISO-8601 datetime matching "
                "a value from specivo_list_recurrence_occurrences."
            )
        ),
    ],
) -> str:
    """Skip a single scheduled occurrence (EXDATE) of a recurring pattern.

    Requires the 'manage_recurring_tasks' permission. The occurrence will not be
    generated and does not count as a completion. If an untouched issue was
    already generated for it, that issue is removed.
    """
    async with _get_session_and_user() as (session, user):
        return await _skip_recurrence_occurrence(session, user, project_key, pattern_id, occurrence_at)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_recurrence_occurrences"],
    summary="Preview the upcoming occurrences of a recurring pattern (without generating issues).",
    params={
        "days": "Look-ahead in days (default: the pattern's lead time).",
    },
)
async def specivo_list_recurrence_occurrences(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    pattern_id: Annotated[int, Field(description="Pattern ID from specivo_list_recurring_patterns.")],
    days: Annotated[
        int | None,
        Field(
            description=(
                "Look-ahead window in days from now. Defaults to the pattern's "
                "creation_lead_time_days; capped at the server's configured maximum."
            )
        ),
    ] = None,
) -> str:
    """Preview upcoming occurrences of a recurring pattern without generating issues.

    Requires the 'view_issues' permission. Skipped occurrences (EXDATEs) are
    excluded so the preview matches what generation would produce.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_recurrence_occurrences(session, user, project_key, pattern_id, days)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_sprints"],
    summary="List a project's sprints with ID, status and dates; the ID is sprint_id on issues.",
)
async def specivo_list_sprints(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List sprints/iterations for a project with status and dates.

    Use sprint IDs with specivo_update_sprint, specivo_start_sprint, etc.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_sprints(session, user, project_key)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_list_sprint_issues"],
    summary=(
        "List the issues of a sprint (sprint_id from specivo_list_sprints; 0 = backlog). fields: minimal, default or "
        "full."
    ),
    params={
        "sprint_id": "From specivo_list_sprints; 0 = backlog.",
        "fields": "",
    },
)
async def specivo_list_sprint_issues(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[
        int,
        Field(description="Sprint ID from list_sprints. Use 0 for backlog (unassigned)."),
    ],
    fields: Annotated[
        Literal["minimal", "default", "full"],
        Field(
            description=(
                "Field level: 'minimal' (key+subject), "
                "'default' (+status/tracker/priority/assignee/hours), "
                "'full' (+description/done/metadata)."
            ),
        ),
    ] = "default",
    offset: Annotated[int, Field(description="Number of issues to skip (pagination).", ge=0)] = 0,
    limit: Annotated[int, Field(description="Max issues to return (1-100).", ge=1, le=100)] = 25,
) -> str:
    """List issues in a specific sprint, or backlog issues (sprint_id=0).

    Field levels control output verbosity to save tokens:
    - minimal: display_key and subject only — cheapest for LLMs that just need IDs
    - default: adds status, tracker, priority, assigned_to — like list_issues — and the hours
    - full: adds description (first 200 chars), done_ratio, sprint_id, version_id, metadata

    At default and full, a 'Hours (N issues): estimated 40h, original 36h,
    remaining 12h, spent 30.5h' line under the header totals every issue of
    the sprint or backlog (not just this page), and each issue line ends with
    '[hours: est 4h, orig 4h, rem 2h, spent 1.5h]' (only the values it has).
    Spent is people's logged time, as the issue page's "Time logged" (no
    agent-logged entries or measured agent time), shown only with the
    view_time_entries permission.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_sprint_issues(session, user, project_key, sprint_id, fields, offset, limit)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_create_sprint"],
    summary="Create a sprint (starts as planned); dates YYYY-MM-DD.",
)
async def specivo_create_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Sprint name, e.g. 'Sprint 5 — Route Optimization'.")],
    goal: Annotated[str | None, Field(description="Sprint goal text.")] = None,
    start_date: Annotated[str | None, Field(description="Start date in YYYY-MM-DD format.")] = None,
    end_date: Annotated[str | None, Field(description="End date in YYYY-MM-DD format.")] = None,
) -> str:
    """Create a new sprint in a project. Status starts as 'planned'."""
    from datetime import date

    parsed_start: date | None = date.fromisoformat(start_date) if start_date else None
    parsed_end: date | None = date.fromisoformat(end_date) if end_date else None

    async with _get_session_and_user() as (session, user):
        return await _create_sprint(session, user, project_key, name, goal, parsed_start, parsed_end)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_update_sprint"],
    summary="Update a sprint's name, goal or dates (YYYY-MM-DD); sprint_id from specivo_list_sprints.",
)
async def specivo_update_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[int, Field(description="Sprint ID from specivo_list_sprints.")],
    name: Annotated[str | None, Field(description="New sprint name.")] = None,
    goal: Annotated[str | None, Field(description="New sprint goal.")] = None,
    start_date: Annotated[str | None, Field(description="Start date in YYYY-MM-DD format.")] = None,
    end_date: Annotated[str | None, Field(description="End date in YYYY-MM-DD format.")] = None,
) -> str:
    """Update an existing sprint. Only pass fields you want to change."""
    from datetime import date

    parsed_start: date | None = date.fromisoformat(start_date) if start_date else None
    parsed_end: date | None = date.fromisoformat(end_date) if end_date else None

    async with _get_session_and_user() as (session, user):
        return await _update_sprint(session, user, project_key, sprint_id, name, goal, parsed_start, parsed_end)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_start_sprint"],
    summary="Start a planned sprint; only one sprint per project can be active.",
)
async def specivo_start_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[int, Field(description="Sprint ID to start.")],
) -> str:
    """Start a planned sprint (transitions to 'active').

    Only one sprint per project can be active at a time.
    Fails if another sprint is already active. Each issue in the sprint gets a
    "sprint started" entry in its history, by the calling user.
    """
    async with _get_session_and_user() as (session, user):
        return await _start_sprint(session, user, project_key, sprint_id)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_complete_sprint"],
    summary=(
        "Complete the active sprint: unfinished issues move to move_incomplete_to_sprint_id (another open sprint of the"
        " project) or to the backlog. Records a velocity snapshot."
    ),
    params={
        "move_incomplete_to_sprint_id": "Sprint for unfinished issues; omit for the backlog.",
    },
)
async def specivo_complete_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[int, Field(description="Sprint ID to complete.")],
    move_incomplete_to_sprint_id: Annotated[
        int | None,
        Field(
            description="Sprint ID to move incomplete issues to: another active or planned sprint of the same "
            "project. Null = move to backlog."
        ),
    ] = None,
) -> str:
    """Complete an active sprint (transitions to 'completed').

    Incomplete issues are moved to the specified sprint, or to the backlog if null.
    The target must be another active or planned sprint of the same project; an
    unknown, completed or other-project sprint, or the sprint itself, is refused
    and nothing changes. Builds a velocity snapshot with total and completed issue
    counts. Issues that stay get a "sprint completed" history entry and moved
    issues a sprint change, by the calling user.
    """
    async with _get_session_and_user() as (session, user):
        return await _complete_sprint(session, user, project_key, sprint_id, move_incomplete_to_sprint_id)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_setup_guide"],
    summary=(
        "The Specivo agent guide (concepts, workflows, toolsets) as CLAUDE.md, .cursorrules or plain Markdown. "
        "tool='specivo_x' returns one tool's full description and parameter docs instead."
    ),
    params={
        "tool": "A tool name: return its full help.",
        "format": "",
    },
)
async def specivo_setup_guide(
    format: Annotated[
        Literal["claude", "cursor", "generic"],
        Field(description="'claude' for CLAUDE.md, 'cursor' for .cursorrules, 'generic' for plain md."),
    ] = "claude",
    tool: Annotated[
        str | None,
        Field(
            description=(
                "A tool name, e.g. 'specivo_create_issue': return that tool's full help (its toolset, full "
                "description and every parameter with type, default and full description) instead of the guide."
            )
        ),
    ] = None,
) -> str:
    """Return the AI agent setup guide for Specivo, or the full help of one tool.

    Generates configuration content with key concepts, tool overview,
    standard workflows, and anti-patterns. Call once, then save to your project.

    ``tools/list`` carries short descriptions; pass ``tool=`` for a tool's full
    description and parameter docs (the same text as the resource
    ``specivo://docs/tools/{name}``). It works for tools of every toolset, also
    those this connection does not load. An unknown name is an error listing
    the known tools.
    """
    if tool is not None:
        return _tool_help_or_error(tool)
    return generate_setup_guide(fmt=format, mcp_server=mcp)
