"""Hooks other features fill in when a transcript is edited: excerpts, passage links and the search index.

Transcript review (:mod:`specivo.conversations.services.transcript_review`) calls these at
fixed points, inside the edit's transaction and under the owner's and the
conversation's row locks; until a feature registers its hooks they do
nothing. Passage ids are UUIDs.

**Excerpts** of the conversation follow first, always
(:mod:`~specivo.conversations.services.excerpt_hooks`): their parts move,
shrink or go with the passages, an excerpt left without parts is removed
(core is told, ``register_excerpts_removed``), and the excerpts a change
touched are normalised again before the re-index hooks run. Core's passage
links, decisions and action items point at excerpts, so most of what they
need follows from there; the hooks below see the change after the parts did.

Passage links (:class:`PassageLinkHooks`), as the protocol was written for
links on passages before excerpts (core's implementation now keeps only
what excerpts cannot: the delete refusal, and the issue-key rule's links)
    - **split**: the links of the passage stay on the part that holds the
      linked span, the first part for a link without a span
      (:meth:`PassageLinkHooks.on_split`, given the cut offset so a span on
      the second part can be moved and rebased);
    - **merge**: the links of the second passage move to the first, their
      spans shifted by the length of the first part and the joining space
      (:meth:`PassageLinkHooks.on_merge`), before the second passage is
      deleted; the hook reads both texts (still the old ones) to keep each
      link quoting its own words;
    - **delete**: refused with 409 ``passage_has_links`` while the passage
      carries a link that blocks it, as the hook decides
      (:meth:`PassageLinkHooks.has_links`); the links it still has go with it
      (:meth:`PassageLinkHooks.on_delete`). Links have no foreign key to
      passages, which live in another schema, so nothing cascades.
    - **replace import**: every passage of the conversation goes, and its
      links with it (:meth:`PassageLinkHooks.on_clear`).

      Both are given the user who deletes, so the hook can record what it
      removed that nobody could have unlinked by hand.
    - **redact**: code points ``start..end`` of the text were replaced by
      the placeholder (:meth:`PassageLinkHooks.on_redact`). A span wholly
      before stays; one wholly after moves by the change in length; one that
      overlaps the hidden range is widened or cut to cover the placeholder
      instead, so it never points into text that is gone. A link stores no
      copy of the quoted words: a quote is always read from the passage.
    - **edit**: the text changed from *old_text* to *new_text*
      (:meth:`PassageLinkHooks.on_edit`). A span whose exact words are still
      there moves with them (:func:`~specivo.conversations.services.transcript_text.remap_spans`);
      a span whose words changed is dropped, so the link covers the whole
      passage, and the link records when (``span_dropped_at``). Never
      refused: an edit corrects the transcript, a link must not block it.

After an import (:data:`Imported`)
    Called with the conversation's id once an import (replace or append) has
    stored its passages, so derived data (the issue-key rule of passage
    links, later the search index) can follow.

After a purge (:data:`Purged`)
    Called with the conversation's id once a redaction of it was purged, in
    the purge's transaction, so a copy of the transcript kept outside this
    package (the speech service's transcript waiting for an import) goes with
    the words. A purged redaction also refuses every later import.

Search (:data:`Reindex`)
    What a source sends, edits or deletes in a chat is told by
    :mod:`~specivo.conversations.services.ingest_hooks` instead, once per batch.
    Called after every change of a transcript with the ids of the passages changed or added
    and of those removed, so the search index can follow. Passage search
    indexes ``passages.text`` only, never the history or the redaction
    tables. After a redaction the passage's id comes as changed: the hook
    must replace its chunks **and their embeddings** in the same
    transaction (not only queue a new embedding), so no snippet, keyword or
    vector of the hidden text survives
    (:mod:`specivo.conversations.services.transcript_redaction`).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.services import excerpt_hooks

if TYPE_CHECKING:
    from specivo.models.user import User


class PassageLinkHooks(Protocol):
    """How passage links follow a transcript edit; see the module docstring. Offsets count code points."""

    async def has_links(self, session: AsyncSession, passage_id: uuid.UUID) -> bool:
        """Whether the passage carries a link, a decision or an action item (a delete is then refused)."""
        ...

    async def on_split(
        self, session: AsyncSession, passage_id: uuid.UUID, new_passage_id: uuid.UUID, cut: int, second_offset: int
    ) -> None:
        """Passage *passage_id* was split at code point *cut* of its old text; the rest is *new_passage_id*.

        A span starting at or after *cut* belongs to the new passage, whose
        text begins at *second_offset* of the old text (the whitespace at the
        cut is trimmed), so its offsets drop by *second_offset*.
        """
        ...

    async def on_merge(self, session: AsyncSession, first_id: uuid.UUID, second_id: uuid.UUID, shift: int) -> None:
        """Passage *second_id* is merged into *first_id*; its spans start *shift* code points later. Before delete."""
        ...

    async def on_redact(self, session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:
        """Code points *start*..*end* of the passage's old text are now a placeholder of *length* code points."""
        ...

    async def on_edit(self, session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:
        """The passage's text changed from *old_text* to *new_text* (already stored): carry or drop its spans."""
        ...

    async def on_delete(self, session: AsyncSession, passage_ids: Sequence[uuid.UUID], actor: User) -> None:
        """Passages *passage_ids* are deleted by *actor* (a delete, a merge): remove what still points at them."""
        ...

    async def on_clear(self, session: AsyncSession, conversation_id: int, actor: User) -> None:
        """Every passage of the conversation is deleted by *actor* (a replace import)."""
        ...


#: Texts *actor* wrote in a change: ``(passage id, old text, new text)``; an imported passage has ``""`` as old text.
#: Only an edit of a passage's text and an import write words; a split, merge, speaker change, redaction
#: or undo of one moves or restores words someone else wrote and passes none.
Written = Sequence[tuple[uuid.UUID, str, str]]

#: Derived data follows a change: ``(session, conversation_id, changed ids, removed ids, actor, written)``.
#: *actor* made the change (derived data that acts on someone's rights acts on theirs, for the words they wrote).
Reindex = Callable[[AsyncSession, int, Sequence[uuid.UUID], Sequence[uuid.UUID], "User", Written], Awaitable[None]]

#: Derived data follows an import: ``(session, conversation_id, actor, written)``; *actor* imported the
#: passages of *written*.
Imported = Callable[[AsyncSession, int, "User", Written], Awaitable[None]]

#: A redaction of the conversation was purged: ``(session, conversation_id)``.
Purged = Callable[[AsyncSession, int], Awaitable[None]]

_link_hooks: list[PassageLinkHooks] = []
_reindex: list[Reindex] = []
_imported: list[Imported] = []
_purged: list[Purged] = []


def _registered[H](hooks: list[H]) -> list[H]:
    """*hooks*, after core registered its own (passage links register from core's adapters)."""
    ports.ensure_core()
    return list(hooks)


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


def register_purged(hook: Purged) -> None:
    """Call *hook* after every purge of a redaction."""
    if hook not in _purged:
        _purged.append(hook)


def unregister_purged(hook: Purged) -> None:
    """Remove a hook registered with :func:`register_purged` (tests)."""
    if hook in _purged:
        _purged.remove(hook)


async def has_links(session: AsyncSession, passage_id: uuid.UUID) -> bool:
    """Whether any registered hook finds a link on the passage."""
    for hooks in _registered(_link_hooks):
        if await hooks.has_links(session, passage_id):
            return True
    return False


async def on_split(
    session: AsyncSession, passage_id: uuid.UUID, new_passage_id: uuid.UUID, cut: int, second_offset: int
) -> None:
    ports.ensure_core()
    await excerpt_hooks.on_split(session, passage_id, new_passage_id, second_offset)
    for hooks in _registered(_link_hooks):
        await hooks.on_split(session, passage_id, new_passage_id, cut, second_offset)


async def on_merge(session: AsyncSession, first_id: uuid.UUID, second_id: uuid.UUID, shift: int) -> None:
    ports.ensure_core()
    await excerpt_hooks.on_merge(session, first_id, second_id, shift)
    for hooks in _registered(_link_hooks):
        await hooks.on_merge(session, first_id, second_id, shift)


async def on_redact(session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:
    ports.ensure_core()
    await excerpt_hooks.on_redact(session, passage_id, start, end, length)
    for hooks in _registered(_link_hooks):
        await hooks.on_redact(session, passage_id, start, end, length)


async def on_edit(session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:
    ports.ensure_core()
    await excerpt_hooks.on_edit(session, passage_id, old_text, new_text)
    for hooks in _registered(_link_hooks):
        await hooks.on_edit(session, passage_id, old_text, new_text)


async def on_delete(session: AsyncSession, passage_ids: Sequence[uuid.UUID], actor: User) -> None:
    ports.ensure_core()
    await excerpt_hooks.on_delete(session, passage_ids, actor)
    for hooks in _registered(_link_hooks):
        await hooks.on_delete(session, passage_ids, actor)


async def on_clear(session: AsyncSession, conversation_id: int, actor: User) -> None:
    ports.ensure_core()
    await excerpt_hooks.on_clear(session, conversation_id, actor)
    for hooks in _registered(_link_hooks):
        await hooks.on_clear(session, conversation_id, actor)


async def reindex(
    session: AsyncSession,
    conversation_id: int,
    changed: Sequence[uuid.UUID],
    removed: Sequence[uuid.UUID],
    actor: User,
    written: Written = (),
) -> None:
    await excerpt_hooks.settle(session, conversation_id)
    for hook in _registered(_reindex):
        await hook(session, conversation_id, changed, removed, actor, written)


async def imported(session: AsyncSession, conversation_id: int, actor: User, written: Written) -> None:
    for hook in _registered(_imported):
        await hook(session, conversation_id, actor, written)


async def purged(session: AsyncSession, conversation_id: int) -> None:
    for hook in _registered(_purged):
        await hook(session, conversation_id)
