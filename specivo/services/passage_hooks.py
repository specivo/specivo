"""Hooks other features fill in when a transcript is edited: passage links and the search index.

Transcript review (:mod:`specivo.services.transcript_review`) calls these at
fixed points, inside the edit's transaction and under the meeting's row lock;
until a feature registers its hooks they do nothing.

Passage links (:class:`PassageLinkHooks`)
    - **split**: the links of the passage stay on the part that holds the
      linked span, the first part for a link without a span
      (:meth:`PassageLinkHooks.on_split`, given the cut offset so a span on
      the second part can be moved and rebased);
    - **merge**: the links of the second passage move to the first, their
      spans shifted by the length of the first part and the joining space
      (:meth:`PassageLinkHooks.on_merge`), before the second passage is
      deleted;
    - **delete**: refused with 409 ``passage_has_links`` while the passage
      carries a link (:meth:`PassageLinkHooks.has_links`).
    - **redact**: code points ``start..end`` of the text were replaced by
      the placeholder (:meth:`PassageLinkHooks.on_redact`). A span wholly
      before stays; one wholly after moves by the change in length; one that
      overlaps the hidden range is widened or cut to cover the placeholder
      instead, so it never points into text that is gone. A link stores no
      copy of the quoted words: a quote is always read from the passage.

After an import (:data:`Imported`)
    Called with the meeting's id once an import (replace or append) has
    stored its passages, so derived data (the issue-key rule of passage
    links, later the search index) can follow.

Search (:data:`Reindex`)
    Called after every change with the ids of the passages changed or added
    and of those removed, so the search index can follow. Passage search
    indexes ``passages.text`` only, never the history or the redaction
    tables. After a redaction the passage's id comes as changed: the hook
    must replace its chunks **and their embeddings** in the same
    transaction (not only queue a new embedding), so no snippet, keyword or
    vector of the hidden text survives
    (:mod:`specivo.services.transcript_redaction`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


class PassageLinkHooks(Protocol):
    """How passage links follow a transcript edit; see the module docstring. Offsets count code points."""

    async def has_links(self, session: AsyncSession, passage_id: int) -> bool:
        """Whether the passage carries a link, a decision or an action item (a delete is then refused)."""
        ...

    async def on_split(
        self, session: AsyncSession, passage_id: int, new_passage_id: int, cut: int, second_offset: int
    ) -> None:
        """Passage *passage_id* was split at code point *cut* of its old text; the rest is *new_passage_id*.

        A span starting at or after *cut* belongs to the new passage, whose
        text begins at *second_offset* of the old text (the whitespace at the
        cut is trimmed), so its offsets drop by *second_offset*.
        """
        ...

    async def on_merge(self, session: AsyncSession, first_id: int, second_id: int, shift: int) -> None:
        """Passage *second_id* is merged into *first_id*; its spans start *shift* code points later. Before delete."""
        ...

    async def on_redact(self, session: AsyncSession, passage_id: int, start: int, end: int, length: int) -> None:
        """Code points *start*..*end* of the passage's old text are now a placeholder of *length* code points."""
        ...


#: The search index follows a change: ``(session, meeting_id, changed passage ids, removed passage ids)``.
Reindex = Callable[[AsyncSession, int, Sequence[int], Sequence[int]], Awaitable[None]]

#: Derived data follows an import: ``(session, meeting_id)``.
Imported = Callable[[AsyncSession, int], Awaitable[None]]

_link_hooks: list[PassageLinkHooks] = []
_reindex: list[Reindex] = []
_imported: list[Imported] = []


def register_link_hooks(hooks: PassageLinkHooks) -> None:
    """Make transcript edits carry passage links along (the passage link feature calls this once)."""
    if hooks not in _link_hooks:
        _link_hooks.append(hooks)


def unregister_link_hooks(hooks: PassageLinkHooks) -> None:
    """Remove hooks registered with :func:`register_link_hooks` (tests)."""
    if hooks in _link_hooks:
        _link_hooks.remove(hooks)


def register_reindex(hook: Reindex) -> None:
    """Call *hook* after every transcript edit (the passage search feature calls this once)."""
    if hook not in _reindex:
        _reindex.append(hook)


def unregister_reindex(hook: Reindex) -> None:
    """Remove a hook registered with :func:`register_reindex` (tests)."""
    if hook in _reindex:
        _reindex.remove(hook)


def register_imported(hook: Imported) -> None:
    """Call *hook* after every transcript import."""
    if hook not in _imported:
        _imported.append(hook)


def unregister_imported(hook: Imported) -> None:
    """Remove a hook registered with :func:`register_imported` (tests)."""
    if hook in _imported:
        _imported.remove(hook)


async def has_links(session: AsyncSession, passage_id: int) -> bool:
    """Whether any registered hook finds a link on the passage."""
    for hooks in _link_hooks:
        if await hooks.has_links(session, passage_id):
            return True
    return False


async def on_split(session: AsyncSession, passage_id: int, new_passage_id: int, cut: int, second_offset: int) -> None:
    for hooks in _link_hooks:
        await hooks.on_split(session, passage_id, new_passage_id, cut, second_offset)


async def on_merge(session: AsyncSession, first_id: int, second_id: int, shift: int) -> None:
    for hooks in _link_hooks:
        await hooks.on_merge(session, first_id, second_id, shift)


async def on_redact(session: AsyncSession, passage_id: int, start: int, end: int, length: int) -> None:
    for hooks in _link_hooks:
        await hooks.on_redact(session, passage_id, start, end, length)


async def reindex(session: AsyncSession, meeting_id: int, changed: Sequence[int], removed: Sequence[int]) -> None:
    for hook in _reindex:
        await hook(session, meeting_id, changed, removed)


async def imported(session: AsyncSession, meeting_id: int) -> None:
    for hook in _imported:
        await hook(session, meeting_id)
