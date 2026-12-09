"""``specivo_glossary``: a project's glossary over MCP (toolset ``knowledge``).

Thin over the services the REST routes use (``GlossaryService``,
``glossary_merge``, ``glossary_views``): they check access and the "on behalf
of" rule and write the domain audit events with ``source=mcp``; each call
also writes one ``resource_access`` row of its own (``_log_tool``).

A concept is named by its id or by any of its terms (its name or an alias).
Names, aliases and source titles are one line each; a description goes into
a content block, since people wrote it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.tools.meeting_common import local, validated, zone_of
from specivo.mcp.untrusted import content, one_line
from specivo.models.concept import EntityConcept
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.glossary import GlossaryConceptCreate, GlossaryConceptOut, GlossaryConceptUpdate
from specivo.services import glossary_access, glossary_merge
from specivo.services.entity_link_concepts import resolve_concept
from specivo.services.glossary_service import CHANNEL_MCP, GlossaryFilters, GlossaryService
from specivo.services.glossary_views import concepts_out, mentions_page
from specivo.services.security_audit_service import AuditEvent

_glossary = GlossaryService()

TOOL = "specivo_glossary"
OPS: tuple[str, ...] = ("list", "get", "create", "update", "archive", "restore", "promote", "merge")
#: The most concepts one list call returns.
LIST_LIMIT_MAX = 100
#: The mentions ``get`` shows.
GET_MENTIONS = 10


@dataclass(frozen=True, slots=True)
class GlossaryCall:
    """The arguments of one ``specivo_glossary`` call (each op reads the ones it needs)."""

    concept: str | None = None
    name: str | None = None
    kind: str | None = None
    description: str | None = None
    match_case: bool | None = None
    aliases: list[str] | None = None
    add_aliases: list[str] | None = None
    remove_aliases: list[str] | None = None
    match_case_aliases: list[str] | None = None
    into: str | None = None
    q: str | None = None
    curated: bool | None = None
    archived: bool = False
    limit: int = 25
    offset: int = 0


@dataclass(slots=True)
class _Ctx:
    session: AsyncSession
    user: User
    project: Project
    call: GlossaryCall


def _require(value: Any, name: str, op: str) -> Any:
    if value is None:
        raise ValidationError(f"op='{op}' needs {name}", field=name)
    return value


def _alias_items(values: list[str] | None, exact: list[str] | None) -> list[dict[str, Any]] | None:
    """Aliases as the REST body takes them; those also in *exact* match only as written."""
    if values is None:
        return None
    wanted = {value.strip() for value in exact or ()}
    return [{"term": value, "match_case": value.strip() in wanted} for value in values]


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def _aliases_text(out: GlossaryConceptOut) -> str:
    aliases = [one_line(t.term) + (" (match case)" if t.match_case else "") for t in out.terms if not t.primary]
    return ", ".join(aliases)


def _head(out: GlossaryConceptOut) -> str:
    state = "curated" if out.curated else "extracted"
    if out.archived:
        state += ", archived"
    return f"#{out.id} {one_line(out.name)} [{out.kind}] {state}; {out.mention_count} mentions"


def _list_line(out: GlossaryConceptOut) -> str:
    aliases = _aliases_text(out)
    return _head(out) + (f"; aliases: {aliases}" if aliases else "")


def format_concept(out: GlossaryConceptOut, zone: str, mentions: list[str]) -> str:
    """One concept in full: its ref, aliases, who curated it, its mentions, then its description."""
    lines = [_head(out), f"Ref: {one_line(out.ref)}"]
    aliases = _aliases_text(out)
    if aliases:
        lines.append(f"Aliases: {aliases}")
    if out.curation is not None and out.curated_at is not None:
        who = f"by {one_line(out.curation.label)} " if out.curation.label else ""
        lines.append(f"Curated {who}at {local(out.curated_at, zone)} ({zone})")
    elif not out.curated:
        lines.append("Extracted by the model; promote it to keep it in the glossary.")
    if mentions:
        lines += ["Mentions:", *mentions]
    lines += content(out.description, f"concept {out.id} description")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Ops
# ---------------------------------------------------------------------------


async def _resolve(ctx: _Ctx, value: str | None, name: str, op: str) -> EntityConcept:
    """The concept *value* names (an id, or a name or alias) that the caller may see; 404 otherwise."""
    text = str(_require(value, name, op)).strip().removeprefix("#")
    as_id = text.isascii() and text.isdecimal() and len(text) <= 9  # an id; a longer number is a term
    concept_id = int(text) if as_id else await resolve_concept(ctx.session, ctx.project, text)
    if concept_id is None:
        raise glossary_access.concept_not_found()
    return await _glossary.get(ctx.session, ctx.user, ctx.project, concept_id)


async def _one_text(ctx: _Ctx, concept: EntityConcept) -> str:
    out = (await concepts_out(ctx.session, ctx.user, ctx.project, [concept]))[0]
    mentions, total = await mentions_page(ctx.session, ctx.user, concept, limit=GET_MENTIONS)
    lines = [f"  {m.id} {m.source.ref} {m.confidence:.2f} {one_line(m.source.title)}" for m in mentions]
    if total > len(mentions):
        lines.append(f"  ... {total - len(mentions)} more (REST: /glossary/{concept.id}/mentions/)")
    return format_concept(out, zone_of(ctx.user.timezone), lines)


async def _list(ctx: _Ctx) -> str:
    call = ctx.call
    filters = GlossaryFilters(q=call.q, curated=call.curated, kind=call.kind, archived=call.archived)
    rows, total = await _glossary.page(
        ctx.session, ctx.user, ctx.project, filters, offset=call.offset, limit=min(call.limit, LIST_LIMIT_MAX)
    )
    outs = await concepts_out(ctx.session, ctx.user, ctx.project, rows)
    header = f"Glossary of {ctx.project.key}: {len(outs)} of {total} (offset {call.offset})"
    return "\n".join([header, *(_list_line(out) for out in outs)]) if outs else f"{header}\nNo concepts found."


async def _get(ctx: _Ctx) -> str:
    return await _one_text(ctx, await _resolve(ctx, ctx.call.concept, "concept", "get"))


async def _create(ctx: _Ctx) -> str:
    call = ctx.call
    fields: dict[str, Any] = {
        "name": _require(call.name, "name", "create"),
        "kind": call.kind,
        "description": call.description,
        "match_case": call.match_case,
        "aliases": _alias_items(call.aliases, call.match_case_aliases),
    }
    data = validated(GlossaryConceptCreate, {k: v for k, v in fields.items() if v is not None})
    concept = await _glossary.create(ctx.session, ctx.project, data, ctx.user, channel=CHANNEL_MCP)
    return "Created.\n" + await _one_text(ctx, concept)


async def _update(ctx: _Ctx) -> str:
    call = ctx.call
    concept = await _resolve(ctx, call.concept, "concept", "update")
    fields: dict[str, Any] = {
        "name": call.name,
        "kind": call.kind,
        "match_case": call.match_case,
        "aliases": _alias_items(call.aliases, call.match_case_aliases),
        "add_aliases": _alias_items(call.add_aliases, call.match_case_aliases),
        "remove_aliases": call.remove_aliases,
    }
    body = {k: v for k, v in fields.items() if v is not None}
    if call.description is not None:
        # An empty description clears it.
        body["description"] = call.description or None
    data = validated(GlossaryConceptUpdate, body)
    concept = await _glossary.update(ctx.session, ctx.project, concept, data, ctx.user, channel=CHANNEL_MCP)
    return await _one_text(ctx, concept)


async def _archive(ctx: _Ctx) -> str:
    concept = await _resolve(ctx, ctx.call.concept, "concept", "archive")
    await _glossary.archive(ctx.session, ctx.project, concept, ctx.user, channel=CHANNEL_MCP)
    return f"Archived #{concept.id}."


async def _restore(ctx: _Ctx) -> str:
    concept = await _resolve(ctx, ctx.call.concept, "concept", "restore")
    concept = await _glossary.restore(ctx.session, ctx.project, concept, ctx.user, channel=CHANNEL_MCP)
    return await _one_text(ctx, concept)


async def _promote(ctx: _Ctx) -> str:
    concept = await _resolve(ctx, ctx.call.concept, "concept", "promote")
    concept = await _glossary.promote(ctx.session, ctx.project, concept, ctx.user, channel=CHANNEL_MCP)
    return await _one_text(ctx, concept)


async def _merge(ctx: _Ctx) -> str:
    source = await _resolve(ctx, ctx.call.concept, "concept", "merge")
    await glossary_access.require_manage(ctx.session, ctx.user, ctx.project)
    into = await _resolve(ctx, ctx.call.into, "into", "merge")
    merged_id = source.id
    into = await glossary_merge.merge(ctx.session, ctx.project, source, into, ctx.user, channel=CHANNEL_MCP)
    return f"Merged #{merged_id} into #{into.id}.\n" + await _one_text(ctx, into)


_OPS: dict[str, Callable[[_Ctx], Awaitable[str]]] = {
    "list": _list,
    "get": _get,
    "create": _create,
    "update": _update,
    "archive": _archive,
    "restore": _restore,
    "promote": _promote,
    "merge": _merge,
}


async def _glossary_tool(session: AsyncSession, user: User, project_key: str, op: str, call: GlossaryCall) -> str:
    """Run *op* of ``specivo_glossary`` in project *project_key*; see the tool's help."""
    handler = _OPS.get(op)
    if handler is None:
        raise ValidationError(f"Unknown op '{one_line(op)[:40]}'. Use one of: {', '.join(OPS)}", field="op")
    project = await glossary_access.project_for_reader(session, user, project_key)
    text = await handler(_Ctx(session, user, project, call))
    details: dict[str, Any] = {"op": op, "project_key": project.key}
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, TOOL, details, project_id=project.id)
    return text
