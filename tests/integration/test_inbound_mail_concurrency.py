"""Two workers never process the same inbound message at once: the row lock is held across connections.

Needs committed rows that two connections see, so it commits for real (no
rollback harness) and cleans up after itself; ``serial`` because it turns the
instance switch ``mail_in.enabled`` on for its duration.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage
from specivo.models.setting import Setting
from specivo.services.inbound_mail import pipeline
from specivo.services.inbound_mail.intake import accept
from specivo.services.inbound_mail.settings import ENABLED_KEY
from specivo.testing.inbound_mail import build_message, registered_handlers

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("mail_in_storage"),
]


async def test_a_second_worker_skips_a_message_the_first_holds(db_engine):
    first = AsyncSession(db_engine, expire_on_commit=False)
    second = AsyncSession(db_engine, expire_on_commit=False)
    message_id: int | None = None
    try:
        first.add(Setting(key=ENABLED_KEY, value="true"))
        await first.commit()
        message_id = (await accept(first, build_message(message_id="<concurrency@example.com>"))).message_id

        attempt = await pipeline._claim(first, message_id, utcnow())
        assert attempt == 1
        # The first worker now holds the row lock for its attempt ...
        assert await pipeline._locked_row(first, message_id, attempt) is not None
        # ... and a second worker, even one that thinks the claim is stale, skips the row.
        later = utcnow() + timedelta(seconds=pipeline.STALE_CLAIM_SECONDS + 1)
        with registered_handlers():
            assert await pipeline.process(second, message_id, now=later) is None
        await first.rollback()
        # Once released, the stale claim can be taken over.
        with registered_handlers():
            result = await pipeline.process(second, message_id, now=later)
        assert result is not None and result.status == "ignored"
    finally:
        await first.rollback()
        await second.rollback()
        async with AsyncSession(db_engine) as cleanup:
            if message_id is not None:
                await cleanup.execute(delete(InboundMessage).where(InboundMessage.id == message_id))
            await cleanup.execute(delete(Setting).where(Setting.key == ENABLED_KEY))
            await cleanup.commit()
        await first.close()
        await second.close()
