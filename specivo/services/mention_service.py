"""MentionService: parse @mentions and record who was mentioned in a comment.

Notifying the mentioned users is the notification writer's job
(:mod:`specivo.services.notification_writer`), from the domain event of the
comment or of the description change.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.journal import Journal
from specivo.models.reaction import Mention
from specivo.models.user import User
from specivo.services.anonymous_user_service import real_users_clause

logger = logging.getLogger(__name__)

# Regex to find @mentions: matches @username where username is alphanumeric, dots, hyphens, underscores
_MENTION_RE = re.compile(r"@([\w.-]+)")


class MentionService:
    """Service layer for @mention parsing and records."""

    def parse_mentions(self, text: str) -> list[str]:
        """Extract unique usernames from @mentions in text.

        Returns a list of unique usernames (without the @ prefix).
        """
        return list(dict.fromkeys(_MENTION_RE.findall(text)))

    async def mentioned_users(self, session: AsyncSession, text: str | None, actor: User | None) -> list[User]:
        """The active, real users named with ``@login`` in *text*, in order of appearance, without *actor*.

        Reads nothing when *text* names nobody.
        """
        return await self.users_by_logins(session, self.parse_mentions(text or ""), actor)

    async def users_by_logins(self, session: AsyncSession, logins: Sequence[str], actor: User | None) -> list[User]:
        """The active, real users with these *logins*, in the order given, without *actor*. One query, or none."""
        if not logins:
            return []
        result = await session.execute(
            select(User).where(User.login.in_(list(logins)), User.status == "active", real_users_clause())
        )
        users_by_login: dict[str, User] = {u.login: u for u in result.scalars().all()}
        found = (users_by_login.get(login) for login in dict.fromkeys(logins))
        return [user for user in found if user is not None and (actor is None or user.id != actor.id)]

    async def process_mentions(
        self,
        session: AsyncSession,
        journal: Journal,
        text: str,
        actor: User,
    ) -> list[Mention]:
        """Record a ``Mention`` for each active user named with ``@login`` in *text*.

        Unknown logins and a self-mention are skipped. Whether the mentioned
        users can see the issue is not checked here: the mention is recorded
        either way, and the notification writer notifies only those who can.
        ``JournalService.add_comment`` calls this for every comment.

        Returns the created Mention records.
        """
        created_mentions = [
            Mention(journal_id=journal.id, user_id=user.id) for user in await self.mentioned_users(session, text, actor)
        ]
        if created_mentions:
            session.add_all(created_mentions)
            await session.flush()
            logger.debug("Processed %d mention(s) in journal %d", len(created_mentions), journal.id)
        return created_mentions
