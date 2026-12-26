"""The limits a :class:`~specivo.realtime.hub.Hub` enforces (re-exported from ``specivo.realtime.hub``)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HubLimits:
    max_connections: int = 1000
    max_connections_per_user: int = 10
    max_subscriptions: int = 50
    send_queue_size: int = 100
    heartbeat_seconds: float = 25.0
    grant_ttl_seconds: float = 300.0
    grant_refresh_concurrency: int = 8
    grant_read_timeout_seconds: float = 5.0

    @classmethod
    def from_settings(cls) -> HubLimits:
        from specivo.core.config import get_settings

        s = get_settings()
        return cls(
            max_connections=s.realtime_max_connections,
            max_connections_per_user=s.realtime_max_connections_per_user,
            max_subscriptions=s.realtime_max_subscriptions,
            send_queue_size=s.realtime_send_queue_size,
            heartbeat_seconds=s.realtime_heartbeat_seconds,
            grant_ttl_seconds=s.realtime_grant_ttl_seconds,
            grant_refresh_concurrency=s.realtime_grant_refresh_concurrency,
        )
