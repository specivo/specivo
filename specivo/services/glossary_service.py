"""A project's curated glossary: concepts people define with aliases, beside the concepts extraction finds.

Behaviour (wiki "Knowledge Meetings and Scheduling - Graph Improvements",
heading "3. Curated glossary"):

- **Curated or extracted**: a concept is curated when ``curated_at`` is set
  (created here, or promoted from an extracted one). Curated concepts stay
  when extraction is off or finds no mention of them; extracted ones keep
  working as before and are listed beside them (``curated=false``).
- **Terms**: a concept has one primary term (its name) and aliases, each
  normalised like an extracted name (``glossary_terms``). A normalised term
  belongs to one concept of the project: a clash is 422
  ``glossary_term_taken`` naming the concept that holds it, also when two
  writes race (the unique index decides; the second gets the 422, not a 500).
- **Limits** (``glossary_terms``): 2 to 200 characters a term, 50 terms a
  concept, 2,000 terms over the project's active (curated, not archived)
  concepts; 422 ``glossary_limit``.
- **Access**: ``glossary_access`` (read: ``view_issues`` or ``view_wiki``;
  write: ``manage_glossary`` plus the "on behalf of" guard).
- **Curation provenance**: who curated a concept, through which key and
  agent session, and for whom (``curated_*``, from ``provenance.stamp``).
- **Serialised writes**: every write takes the project's glossary advisory
  lock, so term checks and limits see the writes before them.
- **Audit**: ``GLOSSARY_CONCEPT_CREATED`` / ``UPDATED`` / ``ARCHIVED`` /
  ``MERGED`` / ``PROMOTED`` with the concept id, the changed field names, the
  channel and, through a key, the agent session and the person acted for;
  never a name, alias or description.

Merging is ``glossary_merge``; reading shapes are ``glossary_views``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptTerm, EntityConcept
from specivo.services import acting_principal, glossary_access, provenance
from specivo.services.glossary_terms import (
    CODE_ARCHIVED,
    CODE_NOT_CURATED,
    TermInput,
    check_concept_limit,
    check_project_limit,
    desired_terms,
    prepare_term,
    taken_error,
)
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.glossary import AliasIn, GlossaryConceptCreate, GlossaryConceptUpdate

_audit = SecurityAuditService()

#: The channels a write is audited with.
CHANNEL_API = "api"
CHANNEL_MCP = "mcp"
CHANNEL_WEB = "web"

#: The advisory lock class of glossary writes (with the project id as the second key).
_GLOSSARY_LOCK = 672_001


@dataclass(frozen=True, slots=True)
class GlossaryFilters:
    """The filters of a glossary list: text in a term, curated or extracted, kind, archived."""

    q: str | None = None
    curated: bool | None = None
    kind: str | None = None
    archived: bool = False


# ---------------------------------------------------------------------------
# Audit and provenance
# ---------------------------------------------------------------------------


def principal_details(actor: User) -> dict[str, Any]:
    """What an audit row of a write through a key says: the agent session, and for whom or autonomous."""
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        return {}
    out: dict[str, Any] = {}
    if principal.agent_session_id is not None:
        out["agent_session"] = principal.agent_session_id
    if principal.on_behalf_of_id is not None:
        out["on_behalf_of"] = principal.on_behalf_of_id
    elif principal.autonomous:
        out["autonomous"] = True
    return out


async def log(
    session: AsyncSession, event: AuditEvent, concept: EntityConcept, actor: User, channel: str, **details: Any
) -> None:
    """Audit *event* on *concept*; *details* are ids, counts and field names only."""
    data: dict[str, Any] = {"concept": concept.id, "source": channel, **details, **principal_details(actor)}
    await _audit.log_event(
        session,
        event,
        user_id=actor.id,
        resource_type="glossary_concept",
        resource_id=concept.id,
        project_id=concept.project_id,
        details=data,
    )


def curation_columns(actor: User) -> dict[str, Any]:
    """The ``curated_*`` values of *actor* curating a concept now (key, agent session, person from the principal)."""
    stamp = provenance.stamp(actor)
    return {
        "curated_at": utcnow(),
        "curated_origin": stamp.origin,
        "curated_by_id": actor.id,
        "curated_via_api_key_id": stamp.created_via_api_key_id,
        "curated_agent_session_id": stamp.created_agent_session_id,
        "curated_on_behalf_of_id": stamp.created_on_behalf_of_id,
        "curated_autonomous": stamp.created_autonomous,
    }


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------


async def lock_project(session: AsyncSession, project_id: int) -> None:
    """Serialise the glossary writes of one project until the transaction ends."""
    await session.execute(select(func.pg_advisory_xact_lock(_GLOSSARY_LOCK, project_id)))


async def terms_of(session: AsyncSession, concept_id: int) -> list[ConceptTerm]:
    """The terms of a concept, primary first, then in the order they were added."""
    rows = await session.execute(
        select(ConceptTerm)
        .where(ConceptTerm.concept_id == concept_id)
        .order_by(ConceptTerm.is_primary.desc(), ConceptTerm.id)
    )
    return list(rows.scalars())


def is_active(concept: EntityConcept) -> bool:
    """Whether *concept*'s terms count against the project's limit: curated and not archived."""
    return concept.curated_at is not None and concept.archived_at is None


async def active_term_count(session: AsyncSession, project_id: int, *, exclude: int | None = None) -> int:
    """Terms of the project's curated, not archived concepts (leaving out concept *exclude*)."""
    stmt = (
        select(func.count())
        .select_from(ConceptTerm)
        .join(EntityConcept, EntityConcept.id == ConceptTerm.concept_id)
        .where(
            ConceptTerm.project_id == project_id,
            EntityConcept.curated_at.is_not(None),
            EntityConcept.archived_at.is_(None),
        )
    )
    if exclude is not None:
        stmt = stmt.where(ConceptTerm.concept_id != exclude)
    return int(await session.scalar(stmt) or 0)


async def refuse_taken(
    session: AsyncSession, project_id: int, terms: Sequence[TermInput], own: int | None, actor: User
) -> None:
    """422 ``glossary_term_taken`` when another concept of the project holds one of *terms*.

    The answer names the holding concept only when *actor* may see it
    (``glossary_access.visible_clause``); a hidden extracted concept gives the
    generic answer.
    """
    if not terms:
        return
    stmt = (
        select(ConceptTerm.normalized, EntityConcept.id, EntityConcept.name)
        .join(EntityConcept, EntityConcept.id == ConceptTerm.concept_id)
        .where(ConceptTerm.project_id == project_id, ConceptTerm.normalized.in_([t.normalized for t in terms]))
    )
    if own is not None:
        stmt = stmt.where(ConceptTerm.concept_id != own)
    held = {normalized: (concept_id, name) for normalized, concept_id, name in (await session.execute(stmt)).all()}
    for term in terms:
        if term.normalized in held:
            concept_id, name = held[term.normalized]
            visible = await _visible_to(session, project_id, concept_id, actor)
            raise taken_error(term.term, name if visible else None)


async def _visible_to(session: AsyncSession, project_id: int, concept_id: int, actor: User) -> bool:
    """Whether *actor* may see concept *concept_id* (as ``get`` would show it)."""
    from specivo.models.project import Project
    from specivo.services.entity_link_nodes import HubReader

    project = await session.get(Project, project_id)
    if project is None:
        return False
    clause = await glossary_access.visible_clause(HubReader(session, actor), project)
    found = await session.scalar(select(EntityConcept.id).where(EntityConcept.id == concept_id, clause))
    return found is not None


async def _after_race(
    session: AsyncSession, project_id: int, terms: Sequence[TermInput], own: int | None, actor: User
) -> AppError:
    """The error of a write that lost a race for a term (the unique index refused it)."""
    try:
        await refuse_taken(session, project_id, terms, own, actor)
    except AppError as exc:
        return exc
    return taken_error(terms[0].term if terms else "", None)


async def _check_terms(
    session: AsyncSession, concept: EntityConcept, rows: list[ConceptTerm], desired: list[TermInput], actor: User
) -> list[TermInput]:
    """Refuse *desired* when another concept holds a new term or a limit would pass; the new terms."""
    held = {row.normalized for row in rows}
    new = [t for t in desired if t.normalized not in held]
    await refuse_taken(session, concept.project_id, new, concept.id, actor)
    check_concept_limit(desired)
    if is_active(concept):
        others = await active_term_count(session, concept.project_id, exclude=concept.id)
        check_project_limit(others + len(rows), len(desired) - len(rows))
    return new


def _place_terms(
    session: AsyncSession,
    concept: EntityConcept,
    by_norm: dict[str, ConceptTerm],
    desired: list[TermInput],
    actor: User,
) -> None:
    """Set each desired term on its row (a new row for a new term); the first is the primary, and the name."""
    for position, term in enumerate(desired):
        stored = by_norm.get(term.normalized)
        if stored is None:
            stored = ConceptTerm(
                concept_id=concept.id, project_id=concept.project_id, normalized=term.normalized, created_by_id=actor.id
            )
            session.add(stored)
        stored.term, stored.match_case, stored.is_primary = term.term, term.match_case, position == 0
    concept.name, concept.normalized = desired[0].term, desired[0].normalized


async def sync_terms(session: AsyncSession, concept: EntityConcept, desired: list[TermInput], actor: User) -> list[str]:
    """Give *concept* exactly the terms *desired* (the first is the name); ``name`` and/or ``aliases`` if changed.

    Checks the term owners and the limits first. A term kept keeps its row
    (and ``created_at``); the concept's ``name`` and ``normalized`` follow the
    primary term.
    """
    rows = await terms_of(session, concept.id)
    new = await _check_terms(session, concept, rows, desired, actor)
    before = _snapshot(rows)
    wanted = {t.normalized for t in desired}
    for row in rows:
        if row.normalized not in wanted:
            await session.delete(row)
    # Clear the primary flag first: the partial unique index allows one primary per concept at a time.
    await session.execute(update(ConceptTerm).where(ConceptTerm.concept_id == concept.id).values(is_primary=False))
    await session.flush()
    try:
        async with session.begin_nested():
            _place_terms(session, concept, {row.normalized: row for row in rows}, desired, actor)
            await session.flush()
    except IntegrityError:
        raise await _after_race(session, concept.project_id, new, concept.id, actor) from None
    after = _snapshot(await terms_of(session, concept.id))
    return [part for part, old, now in zip(("name", "aliases"), before, after, strict=True) if old != now]


def _apply_fields(concept: EntityConcept, data: GlossaryConceptUpdate) -> list[str]:
    """Set the kind and description *data* changes (a null description clears it); the names that changed."""
    sent = data.model_fields_set
    changed: list[str] = []
    if "kind" in sent and data.kind is not None and data.kind != concept.kind:
        concept.kind = data.kind
        changed.append("kind")
    if "description" in sent and data.description != concept.description:
        concept.description = data.description
        changed.append("description")
    return changed


def _snapshot(rows: list[ConceptTerm]) -> tuple[list[tuple[str, bool]], list[tuple[str, bool]]]:
    """The primary term and the sorted aliases, as (text, match_case) pairs."""
    primary = [(row.term, row.match_case) for row in rows if row.is_primary]
    return primary, sorted((row.term, row.match_case) for row in rows if not row.is_primary)


def _kept_aliases(rows: list[ConceptTerm], removed: list[str] | None) -> list[TermInput]:
    """The stored aliases, less those *removed* names (compared normalised)."""
    from specivo.services.concept_extraction import normalize_name
    from specivo.services.glossary_terms import TERM_MAX

    gone = {normalize_name(value, TERM_MAX) for value in removed or ()}
    return [
        TermInput(row.term, row.normalized, row.match_case)
        for row in rows
        if not row.is_primary and row.normalized not in gone
    ]


def _aliases_in(values: Sequence[AliasIn]) -> list[TermInput]:
    return [prepare_term(a.term, match_case=a.match_case) for a in values]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class GlossaryService:
    """See the module docstring."""

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    async def get(self, session: AsyncSession, reader: User, project: Project, concept_id: int) -> EntityConcept:
        """Concept *concept_id* of *project* if *reader* may see it; else the 404 of a missing one."""
        from specivo.services.entity_link_nodes import HubReader

        clause = await glossary_access.visible_clause(HubReader(session, reader), project)
        concept = await session.scalar(
            select(EntityConcept).where(EntityConcept.id == concept_id, EntityConcept.project_id == project.id, clause)
        )
        if concept is None:
            raise glossary_access.concept_not_found()
        return concept

    async def page(
        self,
        session: AsyncSession,
        reader: User,
        project: Project,
        filters: GlossaryFilters,
        *,
        offset: int = 0,
        limit: int = 25,
    ) -> tuple[list[EntityConcept], int]:
        """A page of the concepts of *project* the reader may see, by name, and the total."""
        from specivo.services.entity_link_nodes import HubReader

        clause = await glossary_access.visible_clause(HubReader(session, reader), project)
        stmt = select(EntityConcept).where(EntityConcept.project_id == project.id, clause)
        stmt = stmt.where(
            EntityConcept.archived_at.is_not(None) if filters.archived else EntityConcept.archived_at.is_(None)
        )
        if filters.curated is not None:
            curated = EntityConcept.curated_at.is_not(None)
            stmt = stmt.where(curated if filters.curated else ~curated)
        if filters.kind:
            stmt = stmt.where(EntityConcept.kind == filters.kind)
        if filters.q and filters.q.strip():
            needle = f"%{_escape_like(filters.q.strip())}%"
            in_terms = exists(
                select(ConceptTerm.id).where(
                    ConceptTerm.concept_id == EntityConcept.id, ConceptTerm.term.ilike(needle, escape="\\")
                )
            )
            stmt = stmt.where(or_(EntityConcept.name.ilike(needle, escape="\\"), in_terms))
        total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = await session.execute(
            stmt.order_by(func.lower(EntityConcept.name), EntityConcept.id).offset(offset).limit(limit)
        )
        return list(rows.scalars()), total

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def create(
        self,
        session: AsyncSession,
        project: Project,
        data: GlossaryConceptCreate,
        actor: User,
        *,
        channel: str = CHANNEL_API,
    ) -> EntityConcept:
        """Create a curated concept with its aliases; see the module docstring."""
        await glossary_access.require_manage(session, actor, project)
        name = prepare_term(data.name, match_case=data.match_case, field="name")
        desired = desired_terms(name, _aliases_in(data.alias_list()))
        await lock_project(session, project.id)
        await refuse_taken(session, project.id, desired, None, actor)
        check_concept_limit(desired)
        check_project_limit(await active_term_count(session, project.id), len(desired))
        concept = EntityConcept(
            project_id=project.id,
            name=name.term,
            normalized=name.normalized,
            kind=data.kind,
            description=data.description,
            **curation_columns(actor),
        )
        try:
            async with session.begin_nested():
                session.add(concept)
                await session.flush()
                session.add_all(
                    ConceptTerm(
                        concept_id=concept.id,
                        project_id=project.id,
                        term=term.term,
                        normalized=term.normalized,
                        is_primary=position == 0,
                        match_case=term.match_case,
                        created_by_id=actor.id,
                    )
                    for position, term in enumerate(desired)
                )
                await session.flush()
        except IntegrityError:
            raise await _after_race(session, project.id, desired, None, actor) from None
        await log(session, AuditEvent.GLOSSARY_CONCEPT_CREATED, concept, actor, channel, terms=len(desired))
        return concept

    async def update(
        self,
        session: AsyncSession,
        project: Project,
        concept: EntityConcept,
        data: GlossaryConceptUpdate,
        actor: User,
        *,
        channel: str = CHANNEL_API,
    ) -> EntityConcept:
        """Change a curated concept's fields and aliases; 422 ``glossary_not_curated`` for an extracted one."""
        await glossary_access.require_manage(session, actor, project)
        if concept.curated_at is None:
            raise AppError(
                code=CODE_NOT_CURATED,
                message="Promote the extracted concept before you edit it",
                status_code=422,
            )
        await lock_project(session, project.id)
        await session.refresh(concept)
        changed = _apply_fields(concept, data)
        changed += await sync_terms(session, concept, await self._desired(session, concept, data), actor)
        if not changed:
            return concept
        concept.updated_at = utcnow()
        await session.flush()
        await log(session, AuditEvent.GLOSSARY_CONCEPT_UPDATED, concept, actor, channel, changed=changed)
        return concept

    @staticmethod
    async def _desired(session: AsyncSession, concept: EntityConcept, data: GlossaryConceptUpdate) -> list[TermInput]:
        """The terms an update asks for: the (new) name first, then the aliases kept, replaced or added."""
        rows = await terms_of(session, concept.id)
        primary = next((row for row in rows if row.is_primary), None)
        match_case = data.match_case if data.match_case is not None else bool(primary and primary.match_case)
        name = prepare_term(data.name or concept.name, match_case=match_case, field="name")
        replaced = data.alias_list()
        if replaced is not None:
            return desired_terms(name, _aliases_in(replaced))
        return desired_terms(name, [*_kept_aliases(rows, data.remove_aliases), *_aliases_in(data.added())])

    async def archive(
        self,
        session: AsyncSession,
        project: Project,
        concept: EntityConcept,
        actor: User,
        *,
        channel: str = CHANNEL_API,
    ) -> EntityConcept:
        """Archive *concept*: hidden from the graph and the default list; its terms stay reserved."""
        await glossary_access.require_manage(session, actor, project)
        await lock_project(session, project.id)
        if concept.archived_at is None:
            concept.archived_at = concept.updated_at = utcnow()
            await session.flush()
            await log(session, AuditEvent.GLOSSARY_CONCEPT_ARCHIVED, concept, actor, channel, archived=True)
        return concept

    async def restore(
        self,
        session: AsyncSession,
        project: Project,
        concept: EntityConcept,
        actor: User,
        *,
        channel: str = CHANNEL_API,
    ) -> EntityConcept:
        """Bring an archived concept back; its terms count against the project's limit again."""
        await glossary_access.require_manage(session, actor, project)
        await lock_project(session, project.id)
        if concept.archived_at is None:
            return concept
        if concept.curated_at is not None:
            count = len(await terms_of(session, concept.id))
            check_project_limit(await active_term_count(session, project.id, exclude=concept.id), count)
        concept.archived_at = None
        concept.updated_at = utcnow()
        await session.flush()
        await log(session, AuditEvent.GLOSSARY_CONCEPT_ARCHIVED, concept, actor, channel, archived=False)
        return concept

    async def promote(
        self,
        session: AsyncSession,
        project: Project,
        concept: EntityConcept,
        actor: User,
        *,
        channel: str = CHANNEL_API,
    ) -> EntityConcept:
        """Make an extracted concept curated: it stays when extraction is off or stops finding it."""
        await glossary_access.require_manage(session, actor, project)
        await lock_project(session, project.id)
        if concept.curated_at is not None:
            return concept
        if concept.archived_at is not None:
            raise AppError(code=CODE_ARCHIVED, message="Restore the concept before you promote it", status_code=422)
        count = len(await terms_of(session, concept.id))
        check_project_limit(await active_term_count(session, project.id), count)
        for column, value in curation_columns(actor).items():
            setattr(concept, column, value)
        concept.updated_at = utcnow()
        await session.flush()
        await log(session, AuditEvent.GLOSSARY_CONCEPT_PROMOTED, concept, actor, channel)
        return concept
