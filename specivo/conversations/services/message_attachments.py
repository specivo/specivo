"""The attachments of chat messages: stored with a message, hidden and removed with it, read a page at a time.

A redaction of a message hides the file name and the text of **every**
attachment, also when it hid only a part of the message: a voice transcript
usually repeats the message's own text, so what is left of it would give the
words away. The placeholder is what stays here (:func:`hide`); what was there
goes to the redaction (its ``attachments``), which only
:mod:`~specivo.conversations.services.transcript_redaction` reads.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from typing import Any

from sqlalchemy import ColumnElement, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.message import FILENAME_MAX, PassageAttachment
from specivo.conversations.models.passage import REDACTED_PLACEHOLDER, Passage
from specivo.conversations.schemas.ingest import AttachmentIn
from specivo.conversations.services import chat_text
from specivo.conversations.services.passage_reads import words_like

#: How many characters of text the attachments of one message keep together.
MAX_TEXT = 30_000
_VALUES = ("attachment_kind", "filename", "content_type", "size", "duration_ms", "external_file_id", "text")


def _of(kind: str, passage_ids: Collection[uuid.UUID]) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return PassageAttachment.kind == kind, PassageAttachment.passage_id.in_(sorted(passage_ids))


async def by_passage(
    session: AsyncSession, kind: str, passage_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[PassageAttachment]]:
    """The attachments of *passage_ids* in the order sent; passages without any are left out."""
    if not passage_ids:
        return {}
    rows = await session.scalars(
        select(PassageAttachment)
        .where(*_of(kind, passage_ids))
        .order_by(PassageAttachment.passage_id, PassageAttachment.position)
        .execution_options(populate_existing=True)
    )
    found: dict[uuid.UUID, list[PassageAttachment]] = defaultdict(list)
    for row in rows:
        found[row.passage_id].append(row)
    return dict(found)


def _rows(passage: Passage, sent: Sequence[AttachmentIn]) -> tuple[list[PassageAttachment], bool]:
    """The rows of what was *sent*; whether a text of it was cut."""
    rows, any_cut, left = [], False, MAX_TEXT
    for position, one in enumerate(sent, start=1):
        text, cut = chat_text.clean_and_cut(one.text or "")
        any_cut = any_cut or cut or len(text) > left
        text = text[:left].rstrip()
        left -= len(text)
        rows.append(
            PassageAttachment(
                kind=passage.kind,
                passage_id=passage.id,
                position=position,
                conversation_id=passage.conversation_id,
                attachment_kind=one.kind,
                filename=chat_text.one_line(one.filename, FILENAME_MAX),
                content_type=one.content_type,
                size=one.size,
                duration_ms=one.duration_ms,
                external_file_id=one.external_file_id,
                text=text or None,
            )
        )
    return rows, any_cut


async def add(session: AsyncSession, passage: Passage, sent: Sequence[AttachmentIn]) -> bool:
    """Store what a new message brought; whether a text of it was cut."""
    rows, cut = _rows(passage, sent)
    session.add_all(rows)
    await session.flush()
    return cut


async def replace(session: AsyncSession, passage: Passage, sent: Sequence[AttachmentIn]) -> tuple[bool, bool]:
    """Make the attachments what an edit sent: whether that changed them, and whether a text of it was cut."""
    rows, cut = _rows(passage, sent)
    current = (await by_passage(session, passage.kind, [passage.id])).get(passage.id, [])
    if [_values(row) for row in rows] == [_values(row) for row in current]:
        return False, cut
    await remove(session, passage)
    session.add_all(rows)
    await session.flush()
    return True, cut


def _values(row: PassageAttachment) -> list[Any]:
    return [getattr(row, name) for name in _VALUES]


async def remove(session: AsyncSession, passage: Passage) -> None:
    for row in (await by_passage(session, passage.kind, [passage.id])).get(passage.id, []):
        session.expunge(row)
    await session.execute(
        delete(PassageAttachment).where(*_of(passage.kind, [passage.id])).execution_options(synchronize_session=False)
    )


async def hide(session: AsyncSession, passage: Passage) -> list[dict[str, Any]]:
    """Put the placeholder in place of the names and texts of *passage*'s attachments; what they were."""
    hidden: list[dict[str, Any]] = []
    for row in (await by_passage(session, passage.kind, [passage.id])).get(passage.id, []):
        words = {"filename": row.filename, "text": row.text}
        if all(value in (None, REDACTED_PLACEHOLDER) for value in words.values()):
            continue
        hidden.append({"position": row.position, **words})
        row.filename = REDACTED_PLACEHOLDER if row.filename is not None else None
        row.text = REDACTED_PLACEHOLDER if row.text is not None else None
    await session.flush()
    return hidden


def contains(words: str) -> ColumnElement[bool]:
    """Whether a passage has an attachment whose text or name holds *words* (``passage_reads.words_like``)."""
    return exists(
        select(PassageAttachment.position).where(
            PassageAttachment.kind == Passage.kind,
            PassageAttachment.passage_id == Passage.id,
            or_(
                words_like(PassageAttachment.text, words),
                words_like(PassageAttachment.filename, words),
            ),
        )
    )
