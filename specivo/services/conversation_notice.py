"""Who records the chats and where people ask: the two settings that fill the recording notice.

They have an endpoint of their own, because a change makes new versions of
the notice texts that use them, in the same transaction.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.notice import NoticeSettings, NoticeSettingsOut
from specivo.models.setting import Setting
from specivo.models.user import User
from specivo.services.settings_service import lock_settings_writes, upsert_settings

#: The setting of each placeholder.
SETTING_KEYS = {
    "organisation": "conversation_notice_organisation",
    "contact": "conversation_notice_contact",
}


async def read_details(session: AsyncSession) -> dict[str, str | None]:
    """The value of each placeholder, None while nobody has set it."""
    rows = await session.execute(select(Setting.key, Setting.value).where(Setting.key.in_(SETTING_KEYS.values())))
    values = {key: value for key, value in rows.all()}
    return {name: values.get(key) for name, key in SETTING_KEYS.items()}


async def save_details(session: AsyncSession, data: NoticeSettings, actor: User) -> NoticeSettingsOut:
    """Store both; the notices that use a changed one get a new version."""
    await lock_settings_writes(session)
    before = await read_details(session)
    wanted = data.model_dump()
    changed = [name for name, value in wanted.items() if before[name] != value]
    if changed:
        await upsert_settings(session, {SETTING_KEYS[name]: wanted[name] for name in changed})
        await conversations.notice_texts.republish(session, changed, actor)
    return NoticeSettingsOut(**wanted)
