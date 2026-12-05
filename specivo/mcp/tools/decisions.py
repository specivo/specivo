"""``specivo_decisions``: the decision log over MCP (toolset ``knowledge``).

Thin over the services the REST routes use (``DecisionService``,
``decision_relations``, ``decision_views``): they check access, the "on behalf
of" rule and write the domain audit events with ``source=mcp``; each call
also writes one ``resource_access`` row of its own (``_log_tool``: the tool,
the op, the agent session).

Titles, decider names and the titles of sources and links are one line each;
the statement and the rationale go into content blocks, since people wrote them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, get_args

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.time_window import parse_window
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.tools.meeting_common import local, validated, zone_of
from specivo.mcp.untrusted import content, one_line
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.decision import DecisionCreate, DecisionOut, DecisionUpdate, StatusFilter
from specivo.services import decision_access, decision_relations, link_provenance
from specivo.services.decision_service import CHANNEL_MCP, DecisionFilters, DecisionService, statuses_of
from specivo.services.decision_views import decisions_out
from specivo.services.entity_link_types import decision_ref
from specivo.services.security_audit_service import AuditEvent

_decisions = DecisionService()

TOOL = "specivo_decisions"
OPS: tuple[str, ...] = ("list", "get", "create", "update", "supersede", "link", "unlink")
#: The most decisions one list call returns.
LIST_LIMIT_MAX = 100
#: The statuses ``list`` filters by (``current`` is proposed and accepted).
LIST_STATUSES: tuple[str, ...] = get_args(StatusFilter)
#: A decider given as a user rather than a name.
USER_PREFIX = "user:"


@dataclass(frozen=True, slots=True)
class DecisionCall:
    """The arguments of one ``specivo_decisions`` call (each op reads the ones it needs)."""

    number: int | None = None
    title: str | None = None
    statement: str | None = None
    rationale: str | None = None
    status: str | None = None
    decided_on: str | None = None
    needs_implementation: bool | None = None
    deciders: list[str] | None = None
    source: str | None = None
    lock_version: int | None = None
    by: int | None = None
    link_type: str | None = None
    target_ref: str | None = None
    link_id: int | None = None
    since: str | None = None
    until: str | None = None
    decider: str | None = None
    q: str | None = None
    item_ref: str | None = None
    limit: int = 25
    offset: int = 0


@dataclass(slots=True)
class _Ctx:
    session: AsyncSession
    user: User
    project: Project
    call: DecisionCall


def _deciders(values: list[str] | None) -> list[dict[str, str]] | None:
    """``user:alex`` names a user by login; any other entry is a free-text name."""
    if values is None:
        return None
    out: list[dict[str, str]] = []
    for value in values:
        text = value.strip()
        if text.lower().startswith(USER_PREFIX):
            out.append({"login": text[len(USER_PREFIX) :].strip()})
        else:
            out.append({"name": text})
    return out


def _require(value: Any, name: str, op: str) -> Any:
    if value is None:
        raise ValidationError(f"op='{op}' needs {name}", field=name)
    return value


def _blank_to_none(value: str | None) -> str | None:
    return None if value is None or not value.strip() else value


def _update_fields(call: DecisionCall) -> dict[str, Any]:
    """The fields an update sends: those given; an empty rationale, decided_on or source clears it."""
    fields: dict[str, Any] = {"lock_version": _require(call.lock_version, "lock_version", "update")}
    for name in ("title", "statement", "status", "needs_implementation"):
        value = getattr(call, name)
        if value is not None:
            fields[name] = value
    for name in ("rationale", "decided_on", "source"):
        value = getattr(call, name)
        if value is not None:
            fields[name] = _blank_to_none(value)
    if call.deciders is not None:
        fields["deciders"] = _deciders(call.deciders)
    return fields


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def _decider_text(out: DecisionOut) -> str:
    names = []
    for decider in out.deciders:
        if decider.hidden:
            names.append("a person")
        elif decider.login:
            shown = one_line(decider.login)
            names.append(f"{shown} ({one_line(decider.display_name)})" if decider.display_name else shown)
        else:
            names.append(one_line(decider.name))
    return ", ".join(names)


def _refs(key: str, numbers: list[int]) -> str:
    return ", ".join(decision_ref(key, n) for n in numbers)


def _head(out: DecisionOut) -> str:
    decided = f" {out.decided_on.isoformat()}" if out.decided_on else ""
    return f"{out.ref} [{out.status}]{decided} {one_line(out.title)}"


def _link_lines(out: DecisionOut) -> list[str]:
    if not out.links:
        return []
    lines = ["Links:"]
    for link in out.links:
        status = f" [{one_line(link.status)}]" if link.status else ""
        note = link_provenance.note(link.provenance)
        suffix = f" {note}" if note else ""
        lines.append(f"  #{link.id} {link.link_type} {link.target}{status} {one_line(link.title)}{suffix}")
    return lines


def _context_lines(out: DecisionOut) -> list[str]:
    """Deciders, source and supersession, each when there is one."""
    lines = []
    if out.deciders:
        lines.append(f"Deciders: {_decider_text(out)}")
    if out.source is not None:
        lines.append(f"Source: {out.source.type} {out.source.ref} {one_line(out.source.title)}")
    if out.supersedes:
        lines.append(f"Supersedes: {_refs(out.project_key, out.supersedes)}")
    if out.superseded_by is not None:
        lines.append(f"Superseded by: {decision_ref(out.project_key, out.superseded_by)}")
    return lines


def format_decision(out: DecisionOut, zone: str) -> str:
    """One decision in full: fields, source, supersession, who recorded it, links, then statement and rationale."""
    lines = [_head(out), f"lock_version: {out.lock_version}", *_context_lines(out)]
    lines.append(f"Needs implementation: {'yes' if out.needs_implementation else 'no'}")
    recorded = f"Recorded by {one_line(out.recorded)}, " if out.recorded else "Recorded "
    lines.append(f"{recorded}{local(out.created_at, zone)} ({zone})")
    lines += _link_lines(out)
    lines += content(out.statement, f"{out.ref} statement")
    lines += content(out.rationale, f"{out.ref} rationale")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Ops
# ---------------------------------------------------------------------------


async def _one_text(ctx: _Ctx, decision: Any) -> str:
    out = (await decisions_out(ctx.session, ctx.user, [decision]))[0]
    return format_decision(out, zone_of(ctx.user.timezone))


async def _found(ctx: _Ctx, op: str) -> Any:
    return await _decisions.get(ctx.session, ctx.project, _require(ctx.call.number, "number", op))


async def _list(ctx: _Ctx) -> str:
    call = ctx.call
    if call.status is not None and call.status not in LIST_STATUSES:
        raise ValidationError(f"status: use one of {', '.join(LIST_STATUSES)}", field="status")
    filters = DecisionFilters(
        statuses=statuses_of([call.status] if call.status else None),
        window=parse_window(call.since, call.until, tz=ctx.user.timezone),
        decider=call.decider,
        q=call.q,
        item=call.item_ref,
    )
    rows, total = await _decisions.page(
        ctx.session, ctx.user, ctx.project, filters, offset=call.offset, limit=min(call.limit, LIST_LIMIT_MAX)
    )
    outs = await decisions_out(ctx.session, ctx.user, rows)
    header = f"Decisions in {ctx.project.key}: {len(outs)} of {total} (offset {call.offset})"
    return "\n".join([header, *(_head(out) for out in outs)]) if outs else f"{header}\nNo decisions found."


async def _get(ctx: _Ctx) -> str:
    return await _one_text(ctx, await _found(ctx, "get"))


async def _create(ctx: _Ctx) -> str:
    call = ctx.call
    data = validated(
        DecisionCreate,
        {
            key: value
            for key, value in {
                "title": _require(call.title, "title", "create"),
                "statement": _require(call.statement, "statement", "create"),
                "rationale": _blank_to_none(call.rationale),
                "status": call.status,
                "decided_on": _blank_to_none(call.decided_on),
                "needs_implementation": call.needs_implementation,
                "deciders": _deciders(call.deciders),
                "source": _blank_to_none(call.source),
            }.items()
            if value is not None
        },
    )
    decision = await _decisions.create(ctx.session, ctx.project, data, ctx.user, channel=CHANNEL_MCP)
    return "Recorded.\n" + await _one_text(ctx, decision)


async def _update(ctx: _Ctx) -> str:
    decision = await _found(ctx, "update")
    data = validated(DecisionUpdate, _update_fields(ctx.call))
    decision = await _decisions.update(ctx.session, ctx.project, decision, data, ctx.user, channel=CHANNEL_MCP)
    return await _one_text(ctx, decision)


async def _supersede(ctx: _Ctx) -> str:
    decision = await _found(ctx, "supersede")
    old, _by = await decision_relations.supersede(
        ctx.session,
        ctx.project,
        decision,
        _require(ctx.call.by, "by", "supersede"),
        ctx.user,
        lock_version=ctx.call.lock_version,
        channel=CHANNEL_MCP,
    )
    return await _one_text(ctx, old)


async def _link(ctx: _Ctx) -> str:
    decision = await _found(ctx, "link")
    await decision_relations.link(
        ctx.session,
        ctx.project,
        decision,
        _require(ctx.call.link_type, "link_type", "link"),
        _require(ctx.call.target_ref, "target_ref", "link"),
        ctx.user,
        channel=CHANNEL_MCP,
    )
    return await _one_text(ctx, decision)


async def _unlink(ctx: _Ctx) -> str:
    call = ctx.call
    decision = await _found(ctx, "unlink")
    link_id = call.link_id
    if link_id is None:
        target = _require(call.target_ref, "link_id or target_ref", "unlink")
        link_id = await decision_relations.link_id_for(ctx.session, decision, target, call.link_type, ctx.user)
    await decision_relations.unlink(ctx.session, ctx.project, decision, link_id, ctx.user, channel=CHANNEL_MCP)
    return f"Removed link #{link_id}.\n" + await _one_text(ctx, decision)


_OPS: dict[str, Callable[[_Ctx], Awaitable[str]]] = {
    "list": _list,
    "get": _get,
    "create": _create,
    "update": _update,
    "supersede": _supersede,
    "link": _link,
    "unlink": _unlink,
}


async def _decisions_tool(session: AsyncSession, user: User, project_key: str, op: str, call: DecisionCall) -> str:
    """Run *op* of ``specivo_decisions`` in project *project_key*; see the tool's help."""
    handler = _OPS.get(op)
    if handler is None:
        raise ValidationError(f"Unknown op '{one_line(op)[:40]}'. Use one of: {', '.join(OPS)}", field="op")
    project = await decision_access.project_for_reader(session, user, project_key)
    text = await handler(_Ctx(session, user, project, call))
    details: dict[str, Any] = {"op": op, "project_key": project.key}
    if call.number is not None:
        details["number"] = call.number
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, TOOL, details, project_id=project.id)
    return text
