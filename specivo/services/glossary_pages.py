"""What the glossary web pages show: the list grouped by letter, a concept's mentions with Reject, and error texts.

The pages read through the same services as the REST API
(``GlossaryService``, ``glossary_views``), so a reader sees exactly the
concepts and mentions the API would answer them:

- **List**: the concepts the reader may see (``glossary_access``), by name,
  grouped under their first letter, each with its aliases and the mentions
  the reader may see counted (``mention_count``).
- **Mentions**: per kind of source (issues, wiki pages), only sources the
  reader may see and only at or above the project's confidence threshold,
  so the rows of a group add up to its count and the counts to the
  concept's ``mention_count``. A row offers Reject to whoever
  ``link_review.review`` would let reject it: ``edit_issues`` for an issue,
  ``manage_wiki`` for a page, and ``manage_glossary`` too for a rule's
  mention; never for an explicit link.
- **Errors**: the glossary's refusals as sentences for people, translated.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from specivo.core.i18n import gettext as _
from specivo.models.provenance import ORIGIN_RULE
from specivo.services import glossary_access
from specivo.services.concept_extraction import confidence_threshold, extraction_enabled
from specivo.services.glossary_service import GlossaryFilters, GlossaryService
from specivo.services.glossary_terms import (
    CODE_ARCHIVED,
    CODE_INVALID_TERM,
    CODE_LIMIT,
    CODE_MERGE_SELF,
    CODE_NOT_CURATED,
    CODE_TERM_TAKEN,
)
from specivo.services.glossary_views import concepts_out, mentions_page
from specivo.services.permission_service import Permission, check_permission
from specivo.services.provenance import CODE_NOT_CONFIRMABLE, CONFIRMATION_EXPLICIT

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.core.exceptions import AppError
    from specivo.models.concept import EntityConcept
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.glossary import GlossaryConceptOut, GlossaryMentionOut

#: The kinds of concept a person picks from, in the order the form lists them.
KINDS = ("term", "feature", "external_system", "decision")
#: The kinds of source a concept's mentions are grouped by, in page order.
SOURCE_TYPES = ("issue", "wiki_page", "passage")
#: Mentions shown per group before "Show more".
MENTIONS_PER_PAGE = 20
#: Aliases a list row shows before "+N more".
ALIASES_IN_ROW = 4

_glossary = GlossaryService()


def kind_labels() -> dict[str, str]:
    """The kinds as people read them, translated."""
    return {
        "term": _("Term"),
        "feature": _("Feature"),
        "external_system": _("External system"),
        "decision": _("Decision"),
    }


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListQuery:
    """The list's filters as the reader set them: text, kind, extracted shown, archived instead."""

    q: str = ""
    kind: str = ""
    extracted: bool = False
    archived: bool = False

    def filters(self, extraction_on: bool) -> GlossaryFilters:
        """The service filters: extracted concepts only while the project extracts and the reader asked for them."""
        return GlossaryFilters(
            q=self.q or None,
            curated=None if (extraction_on and self.extracted) else True,
            kind=self.kind or None,
            archived=self.archived,
        )

    def pairs(self, extraction_on: bool) -> list[tuple[str, str]]:
        """The query string of these filters (the page's canonical URL, and its pager links)."""
        out: list[tuple[str, str]] = []
        if self.q:
            out.append(("q", self.q))
        if self.kind:
            out.append(("kind", self.kind))
        if self.extracted and extraction_on:
            out.append(("extracted", "1"))
        if self.archived:
            out.append(("archived", "1"))
        return out

    @property
    def filtered(self) -> bool:
        return bool(self.q or self.kind or self.archived)


def make_query(q: str, kind: str, extracted: str, archived: str) -> ListQuery:
    """A :class:`ListQuery` from the raw parameters; an unknown kind is no kind."""
    return ListQuery(
        q=q.strip()[:200],
        kind=kind if kind in KINDS else "",
        extracted=bool(extracted),
        archived=bool(archived),
    )


@dataclass(slots=True)
class LetterGroup:
    """Concepts whose names start with one letter ("#" for a digit or a sign)."""

    letter: str
    rows: list[GlossaryConceptOut] = field(default_factory=list)


def letter_of(name: str) -> str:
    """The index letter of *name*: its first character in upper case if it is a letter, else "#"."""
    first = name.strip()[:1]
    return first.upper() if first.isalpha() else "#"


def by_letter(rows: list[GlossaryConceptOut]) -> list[LetterGroup]:
    """*rows* (already in name order) under their index letters, in the same order."""
    groups: list[LetterGroup] = []
    for row in rows:
        letter = letter_of(row.name)
        if not groups or groups[-1].letter != letter:
            groups.append(LetterGroup(letter))
        groups[-1].rows.append(row)
    return groups


@dataclass(frozen=True, slots=True)
class ListPage:
    groups: list[LetterGroup]
    total: int
    any_concept: bool
    extraction_on: bool


async def list_page(
    session: AsyncSession, reader: User, project: Project, query: ListQuery, *, offset: int, limit: int
) -> ListPage:
    """One page of the glossary list for *reader*; ``any_concept`` tells an empty glossary from an empty filter."""
    extraction_on = extraction_enabled(project.settings)
    rows, total = await _glossary.page(
        session, reader, project, query.filters(extraction_on), offset=offset, limit=limit
    )
    any_concept = total > 0
    if not any_concept and (query.filtered or offset):
        _rows, everything = await _glossary.page(
            session, reader, project, GlossaryFilters(curated=None), offset=0, limit=1
        )
        any_concept = everything > 0
    shaped = await concepts_out(session, reader, project, rows)
    return ListPage(by_letter(shaped), total, any_concept, extraction_on)


# ---------------------------------------------------------------------------
# One concept and its mentions
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Abilities:
    """What the reader may do on a concept page."""

    manage: bool
    reject_issue: bool
    reject_page: bool

    def may_reject(self, mention: GlossaryMentionOut) -> bool:
        """Whether the Reject button shows on *mention* (the checks ``link_review.review`` makes)."""
        shape = mention.provenance or {}
        if shape.get("confirmation", CONFIRMATION_EXPLICIT) == CONFIRMATION_EXPLICIT:
            return False
        if shape.get("origin") == ORIGIN_RULE and not self.manage:
            return False
        if mention.source.type == "passage":
            return False  # a passage mention is not reviewed one by one yet
        return self.reject_issue if mention.source.type == "issue" else self.reject_page


async def abilities(session: AsyncSession, reader: User, project: Project) -> Abilities:
    """The reader's write permissions in *project* that the concept page asks about (none for the anonymous user)."""
    if reader.is_anonymous:
        return Abilities(manage=False, reject_issue=False, reject_page=False)
    return Abilities(
        manage=await glossary_access.can_manage(session, reader, project.id),
        reject_issue=await check_permission(reader, project.id, Permission.EDIT_ISSUES, session),
        reject_page=await check_permission(reader, project.id, Permission.MANAGE_WIKI, session),
    )


@dataclass(frozen=True, slots=True)
class MentionRow:
    mention: GlossaryMentionOut
    label: str | None
    can_reject: bool

    @property
    def edge(self) -> str:
        return self.mention.id


@dataclass(frozen=True, slots=True)
class MentionGroup:
    """One page of a concept's mentions of one kind of source, with the group's total."""

    source_type: str
    rows: list[MentionRow]
    total: int
    page: int

    @property
    def has_more(self) -> bool:
        return self.page * MENTIONS_PER_PAGE < self.total


async def mention_group(
    session: AsyncSession,
    reader: User,
    project: Project,
    concept: EntityConcept,
    source_type: str,
    can: Abilities,
    page: int = 1,
) -> MentionGroup:
    """Page *page* of *concept*'s mentions in sources of *source_type* that *reader* may see."""
    from specivo.services.link_provenance import describe_label

    mentions, total = await mentions_page(
        session,
        reader,
        concept,
        offset=(page - 1) * MENTIONS_PER_PAGE,
        limit=MENTIONS_PER_PAGE,
        source_type=source_type,
        min_confidence=confidence_threshold(project.settings),
    )
    rows = [MentionRow(m, describe_label(m.provenance), can.may_reject(m)) for m in mentions]
    return MentionGroup(source_type, rows, total, page)


async def mention_groups(
    session: AsyncSession, reader: User, project: Project, concept: EntityConcept, can: Abilities
) -> list[MentionGroup]:
    """The first page of each kind of source, in page order."""
    return [await mention_group(session, reader, project, concept, kind, can) for kind in SOURCE_TYPES]


async def concept_out(
    session: AsyncSession, reader: User, project: Project, concept: EntityConcept
) -> GlossaryConceptOut:
    return (await concepts_out(session, reader, project, [concept]))[0]


async def concept_context(
    session: AsyncSession, reader: User, project: Project, concept: EntityConcept
) -> dict[str, Any]:
    """Everything the concept page and its partials render: the concept, its mentions, what the reader may do."""
    can = await abilities(session, reader, project)
    groups = await mention_groups(session, reader, project, concept, can)
    return {
        "concept": await concept_out(session, reader, project, concept),
        "groups": groups,
        "mention_total": sum(group.total for group in groups),
        "can": can,
        "extraction_on": extraction_enabled(project.settings),
    }


# ---------------------------------------------------------------------------
# Refusals as sentences
# ---------------------------------------------------------------------------


def _taken(exc: AppError) -> str:
    details = exc.details or {}
    term = str(details.get("term", ""))
    holder = details.get("concept")
    if holder:
        return _("“%(term)s” is already a name or alias of “%(concept)s”.") % {"term": term, "concept": holder}
    return _("“%(term)s” is already in use in this glossary.") % {"term": term}


_MESSAGES: dict[str, Callable[[AppError], str]] = {
    CODE_TERM_TAKEN: _taken,
    CODE_INVALID_TERM: lambda _exc: _("A name or alias has 2 to 200 characters, with at least one letter or digit."),
    CODE_LIMIT: lambda _exc: _(
        "That is more than the glossary holds: 50 names and aliases per concept, 2,000 per project."
    ),
    CODE_NOT_CURATED: lambda _exc: _("Promote this concept before you change it, or merge into a curated one."),
    CODE_ARCHIVED: lambda _exc: _("Restore the archived concept first."),
    CODE_MERGE_SELF: lambda _exc: _("A concept cannot be merged into itself."),
    CODE_NOT_CONFIRMABLE: lambda _exc: _("This mention was made on purpose and cannot be rejected here."),
}


def error_text(exc: AppError) -> str:
    """*exc* as a sentence for the page; an unexpected refusal keeps its own message."""
    message = _MESSAGES.get(exc.code)
    return message(exc) if message is not None else exc.message
