"""The calling connection's agent session."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.agent_sessions import LIST_LIMIT, LIST_LIMIT_MAX, _agent_session
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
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
