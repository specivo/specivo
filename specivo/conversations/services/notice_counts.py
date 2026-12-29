"""How many chats were told what: the recording notice, counted by language for administrators."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import KIND_CHAT, STATUS_ARCHIVED, Conversation
from specivo.conversations.models.notice import NoticeText


@dataclass(frozen=True, slots=True)
class LanguageCount:
    """The chats whose last notice was in one language; *out_of_date*: not in its active version."""

    chats: int = 0
    out_of_date: int = 0


@dataclass(frozen=True, slots=True)
class NoticeCounts:
    languages: dict[str, LanguageCount] = field(default_factory=dict)
    #: Connected chats that were told nothing yet.
    untold: int = 0

    @property
    def out_of_date(self) -> int:
        return sum(count.out_of_date for count in self.languages.values())

    def of(self, language: str) -> LanguageCount:
        return self.languages.get(language, LanguageCount())


async def count_chats(session: AsyncSession) -> NoticeCounts:
    """Count the connected chats that are not archived, by the state ``chat_notice.shown`` gives each of them."""
    current = and_(NoticeText.language == Conversation.notice_language, NoticeText.active)
    # Null without an active text of the language: out of date too.
    outdated = NoticeText.version.is_distinct_from(Conversation.notice_version)
    rows = await session.execute(
        select(Conversation.notice_language, func.count(), func.count().filter(outdated))
        .outerjoin(NoticeText, current)
        .where(
            Conversation.kind == KIND_CHAT,
            Conversation.source_id.is_not(None),
            Conversation.status != STATUS_ARCHIVED,
        )
        .group_by(Conversation.notice_language)
    )
    languages: dict[str, LanguageCount] = {}
    untold = 0
    for language, chats, out_of_date in rows.tuples():
        if language is None:
            untold = chats
        else:
            languages[language] = LanguageCount(chats, out_of_date)
    return NoticeCounts(languages, untold)
