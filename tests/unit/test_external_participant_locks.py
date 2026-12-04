"""The lock a request takes on the external people it names is a key-share lock, not an exclusive one."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from specivo.models.meeting import ExternalParticipant
from specivo.services.external_participant_service import key_share_locked


def test_named_people_are_key_share_locked() -> None:
    sql = str(key_share_locked(select(ExternalParticipant.id)).compile(dialect=postgresql.dialect()))
    assert sql.endswith("FOR KEY SHARE OF external_participants")
