"""Sample the standby once per process and expire observations between checks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

CHECK_SECONDS = 5
PROBE_TIMEOUT_SECONDS = 2

_PRIMARY = text("SELECT pg_current_wal_flush_lsn()::text, clock_timestamp()")
_REPLAY = text("""
    SELECT pg_is_in_recovery(),
           EXTRACT(EPOCH FROM CAST(:primary_time AS timestamptz) - pg_last_xact_replay_timestamp())::float,
           pg_last_wal_receive_lsn() <= pg_last_wal_replay_lsn()
               AND pg_last_wal_replay_lsn() >= CAST(CAST(:primary_lsn AS text) AS pg_lsn)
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
                    lsn, primary_time = (await conn.execute(_PRIMARY)).one()
                async with replica.connect() as conn:
                    result = await conn.execute(_REPLAY, {"primary_lsn": lsn, "primary_time": primary_time})
                    standby, age, caught_up = result.one()
        except Exception:  # noqa: BLE001 - drivers can raise at connect or checkout; report no connection details
            self.reject("unreachable")
            return

        if not standby or age is None or (age < 0 and not caught_up):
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
