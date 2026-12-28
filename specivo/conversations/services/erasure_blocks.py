"""The accounts whose events are not stored: those who asked for it, and those whose data was erased.

- ``identities.do_not_record``: set by an administrator, or by the person
  through the bot (:func:`set_by_bot`). What was stored before stays.
- ``conv.erasure_blocks``: accounts of an erased person, by a keyed hash of
  the source and the account's id, since the id itself is erased. They hold
  while the erasure runs, and for good when the request says so or the person
  had asked not to be recorded: that wish outlives their data.

Ingest reads both once per batch, under the source's shared lock, and drops
what the accounts send (:func:`unrecorded`). Every change here holds the
source's lock against batches, so no message is stored after an answer that
says it will not be. The hash needs the instance's ``SECRET_KEY``: with
another key, the blocked accounts are recorded again.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Collection
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.erasure import ErasureBlock
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.policy import EVENT_DO_NOT_RECORD_CHANGED
from specivo.conversations.schemas.chat_people import RecordingPreferenceOut
from specivo.core.config import get_settings
from specivo.core.sql_ids import values_in

if TYPE_CHECKING:
    from specivo.models.user import User

#: Why an event was dropped.
REASON_ERASED = "erased_person"
REASON_DO_NOT_RECORD = "do_not_record"

_LABEL = b"specivo-erased-account"


def account_key(source_id: int, external_user_id: str) -> str:
    """What stands for the account once its id is gone; nobody without the instance's secret can make it."""
    key = hmac.new(get_settings().secret_key.encode(), _LABEL, hashlib.sha256).digest()
    return hmac.new(key, json.dumps([source_id, external_user_id]).encode(), hashlib.sha256).hexdigest()


async def unrecorded(session: AsyncSession, source_id: int, accounts: Collection[str]) -> dict[str, str]:
    """Those of *accounts* that are not recorded, and why."""
    if not accounts:
        return {}
    asked = await session.scalars(
        select(ChatIdentity.external_user_id).where(
            ChatIdentity.source_id == source_id,
            ChatIdentity.do_not_record.is_(True),
            values_in(ChatIdentity.external_user_id, accounts),
        )
    )
    found = dict.fromkeys(asked.all(), REASON_DO_NOT_RECORD)
    keys = {account_key(source_id, account): account for account in accounts}
    blocked = await session.scalars(select(ErasureBlock.key_hash).where(values_in(ErasureBlock.key_hash, keys)))
    return found | {keys[key]: REASON_ERASED for key in blocked.all()}


async def is_blocked(session: AsyncSession, source_id: int, external_user_id: str) -> bool:
    return await session.get(ErasureBlock, account_key(source_id, external_user_id)) is not None


async def lift(session: AsyncSession, source_id: int, external_user_id: str) -> bool:
    """Record an erased account again; False while its erasure still runs."""
    block = await session.get(ErasureBlock, account_key(source_id, external_user_id), populate_existing=True)
    if block is not None and block.temporary:
        return False
    await session.execute(delete(ErasureBlock).where(ErasureBlock.key_hash == account_key(source_id, external_user_id)))
    return True


async def set_preference(session: AsyncSession, identity: ChatIdentity, value: bool, actor: User, by: str) -> None:
    """Store whether the account is recorded; the caller holds the source's lock. Audited without the account's id."""
    if identity.do_not_record == value:
        return
    identity.do_not_record = value
    await session.flush()
    await ports.journal().audit_source(
        session,
        identity.source_id,
        actor,
        EVENT_DO_NOT_RECORD_CHANGED,
        {"identity_id": identity.id, "do_not_record": value, "by": by},
    )


def preference_out(external_user_id: str, *, do_not_record: bool) -> RecordingPreferenceOut:
    return RecordingPreferenceOut(external_user_id=external_user_id, do_not_record=do_not_record)
