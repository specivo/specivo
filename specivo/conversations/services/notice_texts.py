"""The texts of the recording notice: the defaults, publishing a version, and the one a bot posts.

Defaults
    The product's text, for every language its catalogue translates it to, is
    stored as version 1 when somebody first asks. A language without a
    translation has no text until an administrator writes one.
Languages
    A notice in the language asked for, else in its base language (``pt`` for
    ``pt-br``), else in the instance's default language, else in English.
Placeholders
    ``[organisation]`` and ``[contact]`` are filled from two settings of core
    (the port ``ProjectFacts.notice_details``) when the version is made, and
    the filled words are kept with it, so a version always says what a chat
    was told. While a text needs a setting that is empty, no bot gets it (409
    ``notice_incomplete``): a notice that does not say who records tells
    nobody anything. When a setting changes, the texts that use it become new
    versions, so the chats show an outdated notice.
Audit
    ``conversation_notice_changed``: the language and version of each new
    text, or which settings changed; never the text or a value.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.notice import NoticeText
from specivo.conversations.schemas.notice import NoticeOut, NoticeTextCreate, NoticeTextOut
from specivo.conversations.services import chat_text
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import activate, get_locale, instance_language
from specivo.core.i18n import gettext as _
from specivo.core.i18n import gettext_lazy as _l

if TYPE_CHECKING:
    from specivo.models.user import User

SOURCE_LANGUAGE = "en"
PLACEHOLDERS = ("organisation", "contact")
_PLACEHOLDER = re.compile(r"\[(" + "|".join(PLACEHOLDERS) + r")\]")

#: Anything short in brackets: what is nearly a placeholder is a typing error.
_BRACKETS = re.compile(r"\[([^\[\]]{1,40})\]")
_LANGUAGE = re.compile(r"[a-z0-9-]{2,35}")

DEFAULT_TEXT = _l(
    "This chat is recorded. Messages sent here are copied to the project workspace of [organisation] so that"
    " requests are tracked and answered. Voice messages are turned into text. The team working with you can read"
    " them. To have a message removed, reply to it with /forget. To stop your own messages being recorded, send"
    " /norecord to this bot in a private chat. Questions: [contact]."
)


async def current(session: AsyncSession, language: str | None) -> NoticeOut:
    """The notice to post in a chat that speaks *language*, filled in."""
    await _ensure_defaults(session)
    wanted = (language or "").lower().replace("_", "-")
    if not _LANGUAGE.fullmatch(wanted):
        wanted = ""
    order = [wanted, wanted.split("-")[0], instance_language(), SOURCE_LANGUAGE]
    rows = await session.scalars(select(NoticeText).where(NoticeText.active, NoticeText.language.in_(order)))
    found = {row.language: row for row in rows}
    row = next(found[code] for code in order if code in found)
    if row.filled_text is None:
        raise AppError(
            code="notice_incomplete",
            message=_("An administrator has to fill in the organisation and the contact of the recording notice."),
            status_code=409,
        )
    return NoticeOut(language=row.language, version=row.version, text=row.filled_text)


async def list_texts(
    session: AsyncSession, reader: User, language: str | None, active: bool | None, offset: int, limit: int
) -> tuple[list[NoticeTextOut], int]:
    """The texts by language, the newest version first."""
    await _ensure_defaults(session)
    stmt = select(NoticeText)
    if language is not None:
        stmt = stmt.where(NoticeText.language == language)
    if active is not None:
        stmt = stmt.where(NoticeText.active.is_(active))
    total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    page = stmt.order_by(NoticeText.language, NoticeText.version.desc()).offset(offset).limit(limit)
    return await to_out(session, list(await session.scalars(page)), reader), total


async def to_out(session: AsyncSession, rows: Sequence[NoticeText], reader: User) -> list[NoticeTextOut]:
    authors = {row.created_by_id for row in rows if row.created_by_id is not None}
    people = await ports.people().people_out(session, reader, authors)
    return [
        NoticeTextOut(
            language=row.language,
            version=row.version,
            text=row.text,
            filled_text=row.filled_text,
            active=row.active,
            created_by=people.get(row.created_by_id) if row.created_by_id is not None else None,
            created_at=row.created_at,
        )
        for row in rows
    ]


async def publish(session: AsyncSession, data: NoticeTextCreate, actor: User) -> tuple[NoticeText, bool]:
    """Make the text the active one of its language; the one that is, and False, when it says the same."""
    words = _checked(data.text)
    await ports.people().lock_users(session, {actor.id})
    await _lock(session)
    await _ensure_defaults(session)
    active = await session.scalar(select(NoticeText).where(NoticeText.language == data.language, NoticeText.active))
    if active is not None and active.text == words:
        return active, False
    filled = _fill(words, await ports.facts().notice_details(session))
    return await _add(session, data.language, words, filled, active, actor), True


async def filled_in(session: AsyncSession, raw: str) -> str | None:
    """The text *raw* as bots would post it, checked as :func:`publish` does; None while a setting it needs is empty."""
    return _fill(_checked(raw), await ports.facts().notice_details(session))


def _checked(raw: str) -> str:
    """The text as stored; 422 when it is empty or a placeholder is misspelt."""
    words = chat_text.clean(raw)
    if not words:
        raise ValidationError(_("The text is empty"), field="text")
    for name in _BRACKETS.findall(words):
        meant = name.strip().lower().replace("z", "s")
        if meant in PLACEHOLDERS and name != meant:
            raise ValidationError(_("Write the placeholders as [organisation] and [contact]"), field="text")
    return words


async def republish(session: AsyncSession, changed: Collection[str], actor: User) -> None:
    """After the settings *changed*: a new version of every active text that reads differently now."""
    await ports.people().lock_users(session, {actor.id})
    await _lock(session)
    await ports.journal().audit_notice_text(session, None, actor, {"settings": sorted(changed)})
    await _ensure_defaults(session)
    details = await ports.facts().notice_details(session)
    rows = await session.scalars(select(NoticeText).where(NoticeText.active).order_by(NoticeText.language))
    for row in list(rows):
        filled = _fill(row.text, details)
        if filled != row.filled_text:
            await _add(session, row.language, row.text, filled, row, actor)


async def active_versions(session: AsyncSession, languages: Collection[str]) -> dict[str, int]:
    """The version of the active text of each of *languages*."""
    if not languages:
        return {}
    rows = await session.execute(
        select(NoticeText.language, NoticeText.version).where(NoticeText.active, NoticeText.language.in_(languages))
    )
    return {language: version for language, version in rows.all()}


async def find_given(session: AsyncSession, language: str, version: int) -> NoticeText | None:
    """The version, if a bot can have got it."""
    return await session.scalar(
        select(NoticeText).where(
            NoticeText.language == language, NoticeText.version == version, NoticeText.filled_text.is_not(None)
        )
    )


def _fill(words: str, details: Mapping[str, str | None]) -> str | None:
    """*words* with the values of its placeholders; None when one is missing. A value is never filled itself."""
    if any(not details.get(name) for name in _PLACEHOLDER.findall(words)):
        return None
    return _PLACEHOLDER.sub(lambda found: details[found[1]] or "", words)


async def _lock(session: AsyncSession) -> None:
    """One change of the texts at a time, until the transaction ends; reading goes on."""
    await session.execute(text("LOCK TABLE conv.notice_texts IN SHARE ROW EXCLUSIVE MODE"))


async def _add(
    session: AsyncSession, language: str, words: str, filled: str | None, active: NoticeText | None, actor: User
) -> NoticeText:
    last = await session.scalar(select(func.max(NoticeText.version)).where(NoticeText.language == language))
    if active is not None:
        active.active = False
        await session.flush()
    row = NoticeText(language=language, version=(last or 0) + 1, text=words, filled_text=filled, created_by_id=actor.id)
    session.add(row)
    await session.flush()
    await session.refresh(row)
    details = {"language": language, "version": row.version}
    await ports.journal().audit_notice_text(session, row.id, actor, details)
    return row


def _default_in(language: str) -> str:
    """The default text in *language*; in English when its catalogue does not translate it."""
    before = get_locale()
    activate(language)
    try:
        return str(DEFAULT_TEXT)
    finally:
        activate(before)


async def _ensure_defaults(session: AsyncSession) -> None:
    """Store the default text of every language that has none yet and a translation."""
    known = set(await session.scalars(select(NoticeText.language).distinct()))
    missing = sorted({SOURCE_LANGUAGE, *get_settings().available_languages} - known)
    if not missing:
        return
    texts = {language: _default_in(language) for language in missing}
    source = _default_in(SOURCE_LANGUAGE)
    details = await ports.facts().notice_details(session)
    rows = [
        {"language": language, "version": 1, "text": words, "filled_text": _fill(words, details)}
        for language, words in texts.items()
        if language == SOURCE_LANGUAGE or words != source
    ]
    if rows:
        await session.execute(insert(NoticeText).values(rows).on_conflict_do_nothing())
