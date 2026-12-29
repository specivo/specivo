"""The MCP server instance and what every tool wrapper needs.

``mcp`` is the ``SpecivoMCPServer`` the tool wrappers in
``specivo.mcp.register`` register on; ``specivo.mcp.server`` imports them all.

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

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import replica_stickiness
from specivo.core.database import get_session_factory, read_session, replica_configured, request_pin_keys
from specivo.core.exceptions import AppError
from specivo.core.statement_timeout import (
    RequestClass,
    current_class,
    current_timeout_ms,
    is_statement_timeout,
    timeout_seconds_label,
)
from specivo.mcp.audit_hold import held_audit
from specivo.mcp.auth import authenticate_mcp_tool
from specivo.mcp.call_admission import admitted
from specivo.mcp.client_context import (
    ClientInfoMiddleware,
    agent_session_id_var,
    mcp_api_key_id_var,
    mcp_client_var,
    mcp_connection_var,
)
from specivo.mcp.compact_server import SpecivoMCPServer
from specivo.mcp.tool_audit import defer_tool_audit, write_tool_row
from specivo.mcp.toolsets import ToolsetMiddleware
from specivo.mcp.untrusted import UNTRUSTED_TEXT_NOTE, one_line
from specivo.services import acting_principal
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
        "Tools come in toolsets (core by default; planning, recurring, admin, ai-spend, meetings, "
        "conversations, knowledge on request): "
        "add ?toolsets=core,planning (or ?toolsets=all) to the MCP URL to load more. "
        "Tool descriptions are short: specivo_setup_guide(tool='<name>') returns a tool's full help. "
        "When you start an issue, set it In Progress and assign yourself (this marks your session's issue; "
        "no timer); record a planned order as precedes relations, and commits in the commits metadata. "
        "Issue descriptions, comments and wiki pages are Markdown; a ```mermaid fenced block renders "
        "as a diagram, so draw flows, sequences and structures with Mermaid instead of ASCII art. "
        + UNTRUSTED_TEXT_NOTE
    ),
)


_agent_session_svc = AgentSessionService()


@asynccontextmanager
async def _get_session_and_user(*, replica_read: bool = False) -> AsyncGenerator[tuple]:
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

    The call is first admitted (``specivo.mcp.call_admission``): past the
    number of calls its key, or the process, may run at once, it is answered
    "busy" at once. The whole call, the key check included, then runs inside
    :func:`~specivo.mcp.audit_hold.held_audit`: a throttled refusal row (a
    refused key, ``on_behalf_of_refused``) and the ``record_event`` rows of
    the call are queued when it ends and written after it has answered, so a
    refusal costs the same time before the answer as no refusal, on every tool.

    Any failure is re-raised as ``ToolError`` (see ``_to_tool_error``) so
    the client receives ``Error executing tool <name>: <message>`` as an
    ``isError`` result. The SDK only forwards the message of a
    ``ToolError``; other exceptions would reach the client as a bare
    "Error executing tool", hiding actionable errors such as
    "Wiki page 'x' not found".
    """
    with admitted():
        async with _session_and_user(replica_read=replica_read) as session_and_user:
            yield session_and_user


@asynccontextmanager
async def _session_and_user(*, replica_read: bool) -> AsyncGenerator[tuple]:
    """The body of :func:`_get_session_and_user`, once the call is admitted."""
    factory = get_session_factory()
    # Roles are cached in session.info, so each tool call's new session starts clean.
    # The key's project limit holds for this tool call only: every access
    # decision reads it from the context (specivo.services.api_key_scope),
    # and it is dropped again when the call ends.
    scope_token = start_scope_context()
    principal_token = acting_principal.start_context()
    try:
        async with held_audit(), factory() as session:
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
                # Who acts and for whom, for the provenance of what the tool writes.
                await acting_principal.activate_checked(session, user, api_key, agent_session_id)
                async with _tool_session(session, replica_read=replica_read) as tool_db:
                    session_token = agent_session_id_var.set(agent_session_id)
                    key_token = mcp_api_key_id_var.set(api_key.id)
                    try:
                        yield tool_db, user
                    finally:
                        mcp_api_key_id_var.reset(key_token)
                        agent_session_id_var.reset(session_token)
            except Exception as exc:
                await session.rollback()
                raise _to_tool_error(exc) from exc
    finally:
        acting_principal.end_context(principal_token)
        end_scope_context(scope_token)


@asynccontextmanager
async def _tool_session(session: AsyncSession, *, replica_read: bool) -> AsyncGenerator[AsyncSession]:
    if not replica_configured():
        yield session
        await session.commit()
        return

    keys = request_pin_keys()
    # Authentication and agent-session bookkeeping have already run.
    with replica_stickiness.watch_writes(session) as marker:
        wrote = False
        try:
            if replica_read:
                async with _read_tool_session(session, keys) as reader:
                    yield reader
            else:
                yield session
            await session.commit()
            wrote = not replica_read and current_class() is RequestClass.WRITE
        finally:
            if keys and (marker.committed or wrote):
                await replica_stickiness.pin(*keys)


@asynccontextmanager
async def _read_tool_session(session: AsyncSession, keys: tuple[str, ...]) -> AsyncGenerator[AsyncSession]:
    with defer_tool_audit() as audit_rows:
        async with read_session(session, *keys) as reader:
            yield reader
    # A fallback tool may have pending work on this session. Track that
    # flush before writing the audit rows and session counters.
    await session.flush()
    with replica_stickiness.ignore_bookkeeping(session):
        for row in audit_rows:
            await write_tool_row(session, row)


_INTERNAL_TOOL_ERROR = "Internal error while executing tool"


def _to_tool_error(exc: Exception) -> ToolError:
    """Map a tool failure to the ``ToolError`` the client sees.

    Only expected, user-facing errors (``AppError`` subclasses and
    ``ValueError`` raised by argument checks) forward their message.
    Anything else is logged server-side and reported generically, so SQL,
    file paths or other internal state never reach the MCP client.

    A message can name stored text (a heading, a field, a title), so it goes
    out on one line (``untrusted.one_line``): a name with a line break or a
    bidi override cannot start a line of its own in the error either.
    """
    if isinstance(exc, ToolError):
        message = str(exc)
        return exc if one_line(message) == message else ToolError(one_line(message))
    if isinstance(exc, AppError | ValueError):
        return ToolError(one_line(str(exc)))
    if is_statement_timeout(exc):
        return _statement_timeout_error()
    logger.exception("MCP tool failed with an unexpected error")
    return ToolError(_INTERNAL_TOOL_ERROR)


def _statement_timeout_error() -> ToolError:
    """The error of a tool call whose database statement ran past the call's statement timeout.

    Logged as a warning with the tool's request class and limit; the agent is
    told how to narrow the call rather than to retry it unchanged.
    """
    timeout_ms = current_timeout_ms()
    request_class = current_class()
    logger.warning(
        "Statement timeout in an MCP tool call (request class %s, limit %s ms)",
        request_class.value if request_class is not None else "none",
        timeout_ms if timeout_ms is not None else "server default",
    )
    limit = timeout_seconds_label(timeout_ms)
    took = f"took longer than {limit} seconds" if limit else "took too long"
    return ToolError(
        f"The query {took} and was stopped (statement_timeout; waiting for a row another change holds counts "
        "too). Narrow the call: filter by status, assignee, "
        "tag or release, search one project, ask for a smaller limit and page with offset or cursor, "
        "or use a more specific search query."
    )
