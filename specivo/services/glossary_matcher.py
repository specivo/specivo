"""Glossary matching: which curated concepts an issue or wiki page mentions, found by rule, with no model.

Behaviour (wiki "Knowledge Meetings and Scheduling - Graph Improvements",
heading "3. Curated glossary", "Matching"):

- **Text**: the source's text as the search index reads it, with code and
  URLs masked (``glossary_text``). Spans are offsets into that text.
- **Normalisation**: both sides in NFKC, case-folded unless the term has
  ``match_case``; a space of a term matches any white space within one
  paragraph (not across a blank line).
- **Boundaries**: a match needs a neighbour on each side that is not a
  letter, digit or underscore ("sso" is not found in "crossover" or
  "sso_enabled"; it is in "SSO," "(SSO)" and "SSO's"). A side of a term in a
  script written without spaces (Thai, Lao, Khmer, Myanmar, Chinese,
  Japanese; ``similar_issues``) needs no boundary.
- **Overlap**: of overlapping matches the longest wins ("single sign-on"
  over "sign-on"), then the first, then a term that matches case.
- **No guess**: a folded term two concepts would both claim matches neither
  (no edge rather than a guess).

The pure part is :func:`compile_terms` and :func:`find_matches`; the stored
mentions (``concept_mentions`` with origin ``rule``, detail ``glossary``) are
written by ``glossary_matching``.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from specivo.services.glossary_text import Folded, fold, fold_term, mask_code_and_urls
from specivo.services.similar_issues import UNSEGMENTED_SCRIPT_RE

#: Bump when the matching rules change: every project is matched again (``glossary_matching.backfill``).
MATCHER_VERSION = 1

#: Characters on each side of the first match kept as the mention's passage.
PASSAGE_CONTEXT = 80

_END = ""
_WORD_BEFORE = r"(?<!\w.)"  # after the first character: the character before it is not a word character
_WORD_AFTER = r"(?!\w)"


@dataclass(frozen=True, slots=True)
class TermSpec:
    """A term to match: the concept it names, the text as written, and whether case matters."""

    concept_id: int
    term: str
    match_case: bool = False


@dataclass(frozen=True, slots=True)
class Match:
    """One match in the source text: ``text[start:end]`` names concept *concept_id*."""

    start: int
    end: int
    concept_id: int


@dataclass(slots=True)
class _Side:
    """The terms of one case mode: folded key -> concept, and the pattern that finds them."""

    casefold: bool
    keys: dict[str, int] = field(default_factory=dict)
    pattern: re.Pattern[str] | None = None


@dataclass(slots=True)
class CompiledTerms:
    """A project's terms, ready for :func:`find_matches` (see :func:`compile_terms`)."""

    insensitive: _Side
    sensitive: _Side
    ambiguous: frozenset[str] = frozenset()

    @property
    def empty(self) -> bool:
        return self.insensitive.pattern is None and self.sensitive.pattern is None


def _spaceless(ch: str) -> bool:
    return UNSEGMENTED_SCRIPT_RE.match(ch) is not None


#: A space of a term: white space within one paragraph (at most one line break, never a blank line).
#: Atomic, so a long run of white space is consumed once and never re-split on failure (which made
#: terms with several spaces backtrack polynomially). Folded keys never hold two spaces in a row or
#: end on one, so the next item is never white space and taking the whole run loses no match.
_SPACE = r"(?>[^\S\n]+(?:\n[^\S\n]*)?|\n[^\S\n]*)"


def _literal(ch: str) -> str:
    return _SPACE if ch == " " else re.escape(ch)


def _chain(ch: str, child: dict[str, dict]) -> tuple[list[str], dict[str, dict]]:
    """The characters from *ch* down a run of single-child nodes (no term ends inside it), and the node after it."""
    chain = [ch]
    while _END not in child and len(child) == 1:
        ((next_ch, child),) = child.items()
        chain.append(next_ch)
    return chain, child


def _emit(node: dict[str, dict], top: bool = False) -> str:
    """The regex of one trie node: its branches (longer first), then the end of a term."""
    branches: list[str] = []
    for ch in sorted(k for k in node if k != _END):
        chain, child = _chain(ch, node[ch])
        head = _literal(chain[0])
        if top and not _spaceless(chain[0]):
            head += _WORD_BEFORE
        branches.append(head + "".join(_literal(c) for c in chain[1:]) + _emit(child))
    if _END in node:
        branches.append(node[_END])  # type: ignore[arg-type]  # the end marker holds the boundary assertion
    if len(branches) == 1:
        return branches[0]
    return "(?:" + "|".join(branches) + ")"


def _trie_pattern(keys: Iterable[str]) -> str:
    root: dict[str, dict] = {}
    for key in keys:
        node = root
        for ch in key:
            node = node.setdefault(ch, {})
        node[_END] = "" if _spaceless(key[-1]) else _WORD_AFTER  # type: ignore[assignment]
    return _emit(root, top=True)


def _flat_pattern(keys: Iterable[str]) -> str:
    """The same terms as a plain alternation, longest first (when the trie is too deep to compile)."""
    out = []
    for key in sorted(keys, key=lambda k: (-len(k), k)):
        head = _literal(key[0]) + ("" if _spaceless(key[0]) else _WORD_BEFORE)
        tail = "" if _spaceless(key[-1]) else _WORD_AFTER
        out.append(head + "".join(_literal(c) for c in key[1:]) + tail)
    return "(?:" + "|".join(out) + ")"


def _compile(keys: dict[str, int]) -> re.Pattern[str] | None:
    if not keys:
        return None
    # A lookahead finds the longest term starting at every position, overlapping ones included.
    try:
        return re.compile(f"(?=({_trie_pattern(keys)}))", re.DOTALL)
    except RecursionError, re.error:
        return re.compile(f"(?=({_flat_pattern(keys)}))", re.DOTALL)


def compile_terms(terms: Iterable[TermSpec]) -> CompiledTerms:
    """Compile *terms* for :func:`find_matches`.

    A term is folded as the text will be (:func:`glossary_text.fold_term`).
    A folded key two concepts would claim is dropped from both (no guess).
    """
    sides = {False: _Side(casefold=False), True: _Side(casefold=True)}
    ambiguous: dict[bool, set[str]] = {False: set(), True: set()}
    for spec in terms:
        side = sides[not spec.match_case]
        key = fold_term(spec.term, casefold=side.casefold)
        if not key:
            continue
        held = side.keys.get(key)
        if held is not None and held != spec.concept_id:
            ambiguous[side.casefold].add(key)
        side.keys[key] = spec.concept_id
    for casefold, side in sides.items():
        for key in ambiguous[casefold]:
            side.keys.pop(key, None)
        side.pattern = _compile(side.keys)
    return CompiledTerms(
        insensitive=sides[True], sensitive=sides[False], ambiguous=frozenset(ambiguous[True] | ambiguous[False])
    )


def _candidates(side: _Side, pattern: re.Pattern[str], folded: Folded) -> list[Match]:
    """Every term of *side* (its *pattern*) found in *folded* (overlapping), in source offsets."""
    out: list[Match] = []
    for m in pattern.finditer(folded.text):
        start, end = m.start(1), m.end(1)
        if end <= start:
            continue
        concept_id = side.keys.get(" ".join(m.group(1).split()))
        if concept_id is None:
            continue
        source_start, source_end = folded.source_span(start, end)
        out.append(Match(source_start, source_end, concept_id))
    return out


def _longest_first(candidates: list[Match]) -> list[Match]:
    """The matches that stay when overlapping ones compete: longest first, then leftmost; in text order."""
    kept_starts: list[int] = []
    kept: list[Match] = []
    for match in sorted(candidates, key=lambda m: (-(m.end - m.start), m.start)):
        i = bisect.bisect_right(kept_starts, match.start)
        if i > 0 and kept[i - 1].end > match.start:
            continue
        if i < len(kept) and kept[i].start < match.end:
            continue
        kept_starts.insert(i, match.start)
        kept.insert(i, match)
    return kept


def find_matches(text: str, compiled: CompiledTerms) -> list[Match]:
    """The glossary terms *text* mentions, in text order, with spans into *text* (see the module docstring)."""
    if not text or compiled.empty:
        return []
    masked = mask_code_and_urls(text)
    candidates: list[Match] = []
    # Terms that match case first: of two equal matches (sorting is stable) the one written as in the text wins.
    for side in (compiled.sensitive, compiled.insensitive):
        if side.pattern is not None:
            candidates += _candidates(side, side.pattern, fold(masked, casefold=side.casefold))
    return _longest_first(candidates)


@dataclass(frozen=True, slots=True)
class ConceptHit:
    """What a source says of one concept: how often its terms occur, and the first one with its passage."""

    concept_id: int
    match_count: int
    span_start: int
    span_end: int
    passage: str


def passage_of(text: str, start: int, end: int) -> str:
    """The excerpt of *text* around ``[start, end)``: up to ``PASSAGE_CONTEXT`` characters on each side."""
    return text[max(0, start - PASSAGE_CONTEXT) : end + PASSAGE_CONTEXT]


def hits_by_concept(text: str, compiled: CompiledTerms) -> dict[int, ConceptHit]:
    """Per concept *text* mentions: the count of its matches and the first match (span and passage)."""
    counts: dict[int, int] = {}
    first: dict[int, Match] = {}
    for match in find_matches(text, compiled):
        counts[match.concept_id] = counts.get(match.concept_id, 0) + 1
        first.setdefault(match.concept_id, match)
    return {
        concept_id: ConceptHit(concept_id, counts[concept_id], m.start, m.end, passage_of(text, m.start, m.end))
        for concept_id, m in first.items()
    }
