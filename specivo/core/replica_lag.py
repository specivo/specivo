"""Sample the standby once per process and expire observations between checks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

CHECK_SECONDS = 5
PROBE_TIMEOUT_SECONDS = 2

# The standby's checkpoint describes its last restartpoint. After a
# promotion the primary's live WAL timeline can advance before its checkpoint.
_PRIMARY = text("""
    SELECT pg_current_wal_flush_lsn()::text, clock_timestamp(), system_identifier, timeline_id,
           timeline_id = (pg_split_walfile_name(pg_walfile_name(pg_current_wal_insert_lsn()))).timeline_id
    FROM pg_control_system(), pg_control_checkpoint()
""")
_REPLAY = text("""
    WITH standby AS (
        SELECT pg_is_in_recovery() AS in_recovery,
               system_identifier = :system_id AND timeline_id = :timeline
                   AND min_recovery_end_timeline IN (0, timeline_id) AS same_history
        FROM pg_control_system(), pg_control_checkpoint(), pg_control_recovery()
    )
    SELECT in_recovery, same_history,
           EXTRACT(EPOCH FROM CAST(:primary_time AS timestamptz) - pg_last_xact_replay_timestamp())::float,
           CASE WHEN in_recovery AND same_history THEN
               pg_last_wal_receive_lsn() <= pg_last_wal_replay_lsn()
                   AND pg_last_wal_replay_lsn() >= CAST(CAST(:primary_lsn AS text) AS pg_lsn)
           END
    FROM standby
""")


@dataclass
class ReplicaLag:
    max_lag: float
    state: str = "starting"
    good_checks: int = 0
    valid_until: float = 0.0

    @property
    def status(self) -> str:
        if self.state == "ok" and monotonic() >= self.valid_until:
            return "unknown"
        return self.state

    def reject(self, state: str) -> None:
        self.state = state
        self.good_checks = 0
        self.valid_until = 0.0

    async def check(self, primary: AsyncEngine, replica: AsyncEngine) -> None:
        started = monotonic()
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                async with primary.connect() as conn:
                    lsn, primary_time, system_id, timeline, stable = (await conn.execute(_PRIMARY)).one()
                if not stable:
                    self.reject("unknown")
                    return
                async with replica.connect() as conn:
                    result = await conn.execute(
                        _REPLAY,
                        {
                            "primary_lsn": lsn,
                            "primary_time": primary_time,
                            "system_id": system_id,
                            "timeline": timeline,
                        },
                    )
                    standby, same_history, age, caught_up = result.one()
        except Exception:  # noqa: BLE001 - drivers can raise at connect or checkout; report no connection details
            self.reject("unreachable")
            return

        if not standby or not same_history or age is None or (age < 0 and not caught_up):
            self.reject("unknown")
            return

        # A standby that replayed the primary's sampled LSN is current as of
        # that sample, even if the primary has been idle for hours. When it
        # is behind, the age of its last replayed transaction bounds the age
        # of newer commits. Expire the bound even if the next check stalls.
        lag = 0.0 if caught_up else age
        valid_until = started + min(self.max_lag - lag, CHECK_SECONDS + PROBE_TIMEOUT_SECONDS)
        if valid_until <= monotonic():
            self.reject("lagging")
            return
        self.valid_until = valid_until
        self.good_checks = min(self.good_checks + 1, 2)
        self.state = "ok" if self.good_checks == 2 else "recovering"

    async def run(self, primary: AsyncEngine, replica: AsyncEngine) -> None:
        while True:
            started = monotonic()
            await self.check(primary, replica)
            await asyncio.sleep(max(0, CHECK_SECONDS - (monotonic() - started)))
