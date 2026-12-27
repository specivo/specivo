"""One-time codes that connect a chat to a project.

A person with ``manage_conversations`` makes a code and sends it to the bot
in the chat; the bot passes it on with its first report of the chat
(:mod:`specivo.conversations.services.source_chats`). Only the SHA-256 of a
code is stored: 25 characters of a 32-letter alphabet are 125 random bits,
so a slow hash adds nothing. A code works once, for
:data:`CODE_LIFETIME`, and only while the person who made it still may
connect chats to the project. That person becomes the chat's author; when an
agent acting for somebody makes a code, it is that somebody.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.source import ConnectCode
from specivo.conversations.schemas.source import ConnectCodeCreate, ConnectCodeOut

if TYPE_CHECKING:
    from specivo.models.user import User

CODE_LIFETIME = timedelta(minutes=30)
#: Unused codes are removed this long after they expired, when the project makes a new one.
_KEEP_UNUSED = timedelta(days=1)
#: No I, L, O or U: nothing to misread when a code is typed.
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_GROUPS, _GROUP = 5, 5


def _new_code() -> str:
    return "-".join("".join(secrets.choice(_ALPHABET) for _n in range(_GROUP)) for _g in range(_GROUPS))


def hash_code(code: str) -> str:
    """The stored form of *code*, however it was typed (case, spaces, dashes)."""
    plain = "".join(c for c in code.upper() if c.isalnum())
    return hashlib.sha256(plain.encode()).hexdigest()


async def create(session: AsyncSession, project_id: int, data: ConnectCodeCreate, actor: User) -> ConnectCodeOut:
    """A new code for the project; the caller has checked that *actor* manages its conversations."""
    await access.guard(session, actor, access.MANAGE, project_id)
    author = access.acts_for_person(actor) or actor.id
    await ports.people().lock_users(session, {author})
    if not await ports.access().lock_project(session, project_id):
        raise access.conversation_not_found()
    now = datetime.now(UTC)
    await session.execute(
        delete(ConnectCode).where(
            ConnectCode.project_id == project_id,
            ConnectCode.used_at.is_(None),
            ConnectCode.expires_at < now - _KEEP_UNUSED,
        )
    )
    code = _new_code()
    row = ConnectCode(
        code_hash=hash_code(code),
        project_id=project_id,
        access=data.access,
        created_by_id=author,
        expires_at=now + CODE_LIFETIME,
    )
    session.add(row)
    await session.flush()
    await ports.journal().audit_connect_code(session, row.id, project_id, actor, {"access": data.access})
    return ConnectCodeOut(code=code, access=data.access, expires_at=row.expires_at)


async def find_usable(session: AsyncSession, code: str, *, locked: bool = False) -> ConnectCode | None:
    """The code's row while it is unused, not expired and its maker still exists; *locked* until the end."""
    stmt = select(ConnectCode).where(ConnectCode.code_hash == hash_code(code))
    if locked:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = await session.scalar(stmt)
    if row is None or row.used_at is not None or row.created_by_id is None or row.expires_at <= datetime.now(UTC):
        return None
    return row


async def void(session: AsyncSession, code: str) -> None:
    """Use up *code*, if it still is good, without connecting anything."""
    row = await find_usable(session, code, locked=True)
    if row is not None:
        row.used_at = datetime.now(UTC)
        await session.flush()
