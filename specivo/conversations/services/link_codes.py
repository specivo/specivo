"""The one-time code that links an account of a chat source to the user who made it.

A user makes a code signed in, sends it to the bot from the account, and the
bot passes it on (:mod:`specivo.conversations.services.chat_accounts`). A
user has one open code: a new one replaces it, using it deletes it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.identity import LinkCode
from specivo.conversations.schemas.chat_people import LinkCodeOut
from specivo.conversations.services.one_time_codes import CODE_LIFETIME, hash_code, new_code
from specivo.conversations.services.redaction_rights import api_key_not_allowed
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User


def require_signed_in(actor: User) -> None:
    """403 for any API key: whose an account is, only the person says, and it outlives the key."""
    principal = ports.access().principal(actor)
    if principal is not None and principal.api_key_id is not None:
        raise api_key_not_allowed(_("Only a person signed in can link or unlink a chat account; API keys cannot."))


async def create(session: AsyncSession, actor: User) -> LinkCodeOut:
    """A new code for *actor*, in place of the one they had."""
    require_signed_in(actor)
    people = ports.people()
    if await people.find_user(session, (), user_id=actor.id, login=None) is None:
        raise PermissionDeniedError(_("Only a person can link a chat account"))
    await people.lock_users(session, {actor.id})
    code = new_code()
    expires_at = datetime.now(UTC) + CODE_LIFETIME
    fresh = {"code_hash": hash_code(code), "expires_at": expires_at}
    await session.execute(
        insert(LinkCode)
        .values(user_id=actor.id, **fresh)
        .on_conflict_do_update(index_elements=[LinkCode.user_id], set_={**fresh, "created_at": func.now()})
    )
    return LinkCodeOut(code=code, expires_at=expires_at)


async def find_usable(session: AsyncSession, code: str, *, locked: bool = False) -> LinkCode | None:
    """The code's row while it is open and not expired; *locked* until the end."""
    stmt = select(LinkCode).where(LinkCode.code_hash == hash_code(code)).execution_options(populate_existing=True)
    if locked:
        stmt = stmt.with_for_update()
    row = await session.scalar(stmt)
    return row if row is not None and row.expires_at > datetime.now(UTC) else None
