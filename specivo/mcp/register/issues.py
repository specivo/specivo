"""Issues: list, show, create, update, move, edit the description, development activity."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from specivo.core.constants import ISSUE_LIST_CURSOR_MAX_LENGTH
from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.issues import (
    _create_issue,
    _edit_description,
    _issue_development,
    _list_issues,
    _move_issue,
    _show_issue,
    _update_issue,
)
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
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
        "cursor": "From 'Next page: cursor=...'; same sort and filters.",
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
    offset: Annotated[int, Field(description="Issues to skip, at most 1000; page further with cursor.", ge=0)] = 0,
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
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "The 'Next page: cursor=...' value of the previous call, with the same sort and filters: "
                "the page after it. Not with offset."
            ),
            max_length=ISSUE_LIST_CURSOR_MAX_LENGTH,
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
    this page, up to 5000 issues (a larger listing is not summed). Spent is
    people's logged time (as the issue page's "Time logged"), shown only with
    the view_time_entries permission.
    The header's total stops at 1000 ('1000+ total'). When more issues
    follow, the last line is 'Next page: cursor=...': pass that cursor (same
    sort and filters) for the next page.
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
            cursor=cursor,
        )


@mcp.tool(
    user_text=UserText.CONTENT,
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
    listed, at most 8 per line (then ``+N more: specivo_get_links``), titles
    cut at 60 characters. These lines are the issue's neighbours in the link
    graph; specivo_get_links is the link graph tool for more, a second hop or
    filters. ``Possibly related (suggested, not linked):`` lists up to three
    suggested links without scores, and is left out with metadata_only=true.
    ``Created:`` and ``Updated:`` are to the minute in your time zone (named).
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
    ``Imported from: RT #123`` names the source of an imported issue
    (specivo_search finds it by that number).
    Use metadata_only=true to skip the description body and save tokens
    (tags, commits, pull requests and links are still included).
    Use search= to extract only the section containing specific text.
    """
    async with _get_session_and_user() as (session, user):
        return await _show_issue(session, user, issue_ref, metadata_only, search)


@mcp.tool(
    user_text=UserText.NAMES,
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
    user_text=UserText.NAMES,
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
        "start_date": "YYYY-MM-DD; due_date too.",
        "due_date": "",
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
    start_date: Annotated[str | None, Field(description="Start date, ISO YYYY-MM-DD; omit for none.")] = None,
    due_date: Annotated[str | None, Field(description="Due date, ISO YYYY-MM-DD; omit for none.")] = None,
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
    start_date and due_date are plain calendar dates (YYYY-MM-DD), stored as
    given whatever your time zone.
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
            start_date=start_date,
            due_date=due_date,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_update_issue"],
    summary=(
        "Update an issue (ACME-12); pass only the fields to change. IDs from specivo_list_lookups / "
        "specivo_list_members / specivo_list_versions / specivo_list_sprints. notes adds a journal comment. parent_ref "
        "re-parents ('' = top-level). Prefer specivo_edit_description for description patches."
    ),
    params={
        "parent_ref": "New parent key; '' makes it top-level; omit to keep.",
        "tracker_id": "Tracker ID from list_lookups; its workflow must allow the change.",
        "description": "Full replacement; prefer specivo_edit_description.",
        "estimated_hours": "Decimal hours, e.g. 1.5; 0 clears. The same for the other two estimates.",
        "original_estimate_hours": "",
        "remaining_estimate_hours": "",
        "start_date": "YYYY-MM-DD; '' clears; due_date too.",
        "due_date": "",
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
    start_date: Annotated[
        str | None, Field(description="Start date, ISO YYYY-MM-DD; '' clears it; omit to keep.")
    ] = None,
    due_date: Annotated[str | None, Field(description="Due date, ISO YYYY-MM-DD; '' clears it; omit to keep.")] = None,
    tracker_id: Annotated[int | None, Field(description="Tracker ID from list_lookups.")] = None,
) -> str:
    """Update an issue. Lock version is handled automatically.

    Only pass fields you want to change; others remain unchanged.
    A tracker change requires a transition in the destination tracker,
    even when the status stays the same.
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
    start_date and due_date change only this issue (plain calendar dates,
    '' clears one). When its new dates break a "precedes" relation the
    answer has a "Schedule conflicts:" line; move the followers with
    specivo_reschedule.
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
            start_date=start_date,
            due_date=due_date,
            tracker_id=tracker_id,
        )


@mcp.tool(
    user_text=UserText.NONE,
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
    user_text=UserText.NONE,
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
