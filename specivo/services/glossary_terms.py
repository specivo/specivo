"""Glossary terms as plain values: normalising a term, the limits, and the set of terms a concept should have.

Pure functions (see ``tests/unit/test_glossary_terms.py``); the service
(``glossary_service``) checks the result against the database.

A term is normalised the way concept extraction normalises a name
(``concept_extraction.normalize_name``: NFKC, case-folded, single spaces, no
edge punctuation or leading article), so "SSO", "sso" and the full-width
"ＳＳＯ" are one term, and a name the model finds meets the term people wrote.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from specivo.core.exceptions import AppError

#: The shortest and longest term, in characters, after cleaning.
TERM_MIN = 2
TERM_MAX = 200
#: The most terms (the name and its aliases) one concept has.
MAX_TERMS_PER_CONCEPT = 50
#: The most terms of a project's active (curated, not archived) concepts.
MAX_ACTIVE_TERMS_PER_PROJECT = 2_000
#: The longest description of a concept (Markdown).
DESCRIPTION_MAX = 10_000

CODE_LIMIT = "glossary_limit"
CODE_TERM_TAKEN = "glossary_term_taken"
CODE_INVALID_TERM = "glossary_invalid_term"
CODE_NOT_CURATED = "glossary_not_curated"
CODE_ARCHIVED = "glossary_archived"
CODE_MERGE_SELF = "glossary_merge_self"


@dataclass(frozen=True, slots=True)
class TermInput:
    """One term as it will be stored: the text as written (cleaned), its key, and whether case matters."""

    term: str
    normalized: str
    match_case: bool = False


def limit_error(message: str, **details: int) -> AppError:
    """The 422 ``glossary_limit`` of a write that would pass one of the limits."""
    return AppError(code=CODE_LIMIT, message=message, status_code=422, field="aliases", details=details or None)


def taken_error(term: str, holder: str | None, field: str = "aliases") -> AppError:
    """The 422 of a term another concept of the project holds, naming that concept when the caller may see it.

    *holder* None (a concept hidden from the caller, or a lost race) gives the
    same answer whoever holds the term, so it never tells that a hidden concept exists.
    """
    if holder is None:
        return AppError(
            code=CODE_TERM_TAKEN,
            message=f"'{term}' is already in use in this project's glossary",
            status_code=422,
            field=field,
            details={"term": term},
        )
    return AppError(
        code=CODE_TERM_TAKEN,
        message=f"'{term}' is already a term of the concept '{holder}'",
        status_code=422,
        field=field,
        details={"term": term, "concept": holder},
    )


def prepare_term(value: str, *, match_case: bool = False, field: str = "aliases") -> TermInput:
    """*value* cleaned and normalised; 422 ``glossary_invalid_term`` when it is too short, too long or empty."""
    from specivo.services.concept_extraction import clean_name, normalize_name

    raw = (value or "").strip()
    if len(raw) > TERM_MAX:
        raise _invalid(f"A term has at most {TERM_MAX} characters", field)
    cleaned = clean_name(raw, TERM_MAX)
    normalized = normalize_name(raw, TERM_MAX)
    if cleaned is None or normalized is None or len(cleaned) < TERM_MIN or len(normalized) < TERM_MIN:
        raise _invalid(f"A term has {TERM_MIN} to {TERM_MAX} characters, with at least one letter or digit", field)
    return TermInput(cleaned, normalized, match_case)


def desired_terms(name: TermInput, aliases: Iterable[TermInput]) -> list[TermInput]:
    """The terms a concept should have: its name first, then each alias once (an alias equal to the name dropped)."""
    out = [name]
    seen = {name.normalized}
    for alias in aliases:
        if alias.normalized not in seen:
            seen.add(alias.normalized)
            out.append(alias)
    return out


def check_concept_limit(terms: list[TermInput] | int) -> None:
    """422 ``glossary_limit`` when a concept would have more than ``MAX_TERMS_PER_CONCEPT`` terms."""
    count = terms if isinstance(terms, int) else len(terms)
    if count > MAX_TERMS_PER_CONCEPT:
        raise limit_error(
            f"A concept has at most {MAX_TERMS_PER_CONCEPT} terms (its name and aliases)",
            limit=MAX_TERMS_PER_CONCEPT,
            count=count,
        )


def check_project_limit(active: int, adding: int) -> None:
    """422 ``glossary_limit`` when the project's active terms would pass ``MAX_ACTIVE_TERMS_PER_PROJECT``."""
    if adding > 0 and active + adding > MAX_ACTIVE_TERMS_PER_PROJECT:
        raise limit_error(
            f"A project's glossary has at most {MAX_ACTIVE_TERMS_PER_PROJECT} active terms",
            limit=MAX_ACTIVE_TERMS_PER_PROJECT,
            count=active + adding,
        )


def _invalid(message: str, field: str) -> AppError:
    return AppError(code=CODE_INVALID_TERM, message=message, status_code=422, field=field)
