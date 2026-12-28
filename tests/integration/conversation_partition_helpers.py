"""The partitions a test's first message needs, made as the workers make them at start, but with patience."""

from __future__ import annotations

from unittest.mock import patch

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.services import partitions

#: The product gives up after a second and tries again at the next run. A test has no next run: when
#: something else holds a passage table that long (autovacuum does), its messages would find no partition.
LOCK_TIMEOUT = "60s"


async def ensure_partitions(db: AsyncSession) -> None:
    with patch.object(partitions, "LOCK_TIMEOUT", LOCK_TIMEOUT):
        await conversations.ensure_partitions(db)
