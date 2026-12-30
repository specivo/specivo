"""The accounts whose events are not stored: those who asked for it, and those whose data was erased.

- ``identities.do_not_record``: set by an administrator, or by the person
  through the bot (:func:`set_by_bot`). What was stored before stays. Once
  they are recorded again, an import of older history leaves out what they
  wrote before that (:func:`recorded_since`).
- ``conv.erasure_blocks``: accounts of an erased person, by a keyed hash of
  the source and the account's id, since the id itself is erased. They hold
  while the erasure runs, and for good (``kept``) when the request says so or
  the person asked not to be recorded, before the erasure or during it
  (:func:`keep`): that wish outlives their data. Each request has rows of its
  own, so the end of one lifts nothing another needs.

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
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.erasure import RUNNING, ErasureBlock, ErasureRequest
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.policy import EVENT_DO_NOT_RECORD_CHANGED
from specivo.conversations.schemas.chat_people import RecordingPreferenceOut
from specivo.core.config import get_settings
from specivo.core.sql_ids import id_in, values_in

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


async def recorded_since(session: AsyncSession, source_id: int, accounts: Collection[str]) -> dict[str, datetime]:
    """Of those *accounts* that were not recorded once: since when they are recorded again."""
    rows = await session.execute(
        select(ChatIdentity.external_user_id, ChatIdentity.recorded_since).where(
            ChatIdentity.source_id == source_id,
            ChatIdentity.recorded_since.is_not(None),
            values_in(ChatIdentity.external_user_id, accounts),
        )
    )
    return {account: since for account, since in rows.tuples() if since is not None}


async def is_blocked(session: AsyncSession, source_id: int, external_user_id: str) -> bool:
    key = account_key(source_id, external_user_id)
    return bool(await session.scalar(select(exists().where(ErasureBlock.key_hash == key))))


async def _blocks(session: AsyncSession, source_id: int, external_user_id: str) -> list[ErasureBlock]:
    rows = await session.scalars(
        select(ErasureBlock)
        .where(ErasureBlock.key_hash == account_key(source_id, external_user_id))
        .order_by(ErasureBlock.request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def keep(session: AsyncSession, source_id: int, external_user_id: str, actor: User, by: str) -> bool:
    """The person does not want to be recorded: a block there is stays for good. False when there is none (any more)."""
    blocks = await _blocks(session, source_id, external_user_id)
    if blocks and not any(block.kept for block in blocks):
        for block in blocks:
            block.kept = True
        await session.flush()
        await _audit(session, source_id, actor, {"identity_id": None, "do_not_record": True, "by": by})
    return bool(blocks)


async def lift(session: AsyncSession, source_id: int, external_user_id: str) -> bool:
    """Record an erased account again; False while a request still works on it."""
    blocks = await _blocks(session, source_id, external_user_id)
    if await session.scalar(
        select(
            exists().where(id_in(ErasureRequest.id, [b.request_id for b in blocks]), ErasureRequest.status == RUNNING)
        )
    ):
        return False
    for block in blocks:
        await session.delete(block)
    await session.flush()
    return True


async def set_preference(session: AsyncSession, identity: ChatIdentity, value: bool, actor: User, by: str) -> None:
    """Store whether the account is recorded; the caller holds the source's lock. Audited without the account's id."""
    if identity.do_not_record == value:
        return
    identity.do_not_record = value
    if not value:
        identity.recorded_since = datetime.now(UTC)
    await session.flush()
    await _audit(session, identity.source_id, actor, {"identity_id": identity.id, "do_not_record": value, "by": by})


async def _audit(session: AsyncSession, source_id: int, actor: User, details: dict[str, Any]) -> None:
    await ports.journal().audit_source(session, source_id, actor, EVENT_DO_NOT_RECORD_CHANGED, details)


def preference_out(external_user_id: str, *, do_not_record: bool) -> RecordingPreferenceOut:
    return RecordingPreferenceOut(external_user_id=external_user_id, do_not_record=do_not_record)
