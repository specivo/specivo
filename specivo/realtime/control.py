"""Control messages for the hubs: session ended, user disabled, access changed.

The producers' side of the control messages listed in the domain events
design. They travel on the realtime channel like any event, are consumed by
every hub and never reach a client:

* :func:`sessions_revoked` (``control.session_revoked``): sent at once, from
  ``specivo.core.security.mark_sessions_revoked``, which every sign-out,
  revocation, password change and deactivation goes through. Every hub closes
  the sockets of those sessions with 4401.
* :func:`user_disabled` (``control.user_disabled``): queued on the session,
  sent after commit. Every hub closes the user's sockets with 4401 and
  re-resolves grants for agents working for that user. Used where an account
  is deactivated or locked.
* :func:`access_changed` (``control.access_changed``): queued on the session,
  sent after commit, from the services that change memberships, roles, group
  membership or a project's visibility. Every hub re-resolves the matching
  grants at once (``project_id`` and/or ``user_id``; neither: every grant), so
  a subscription that lost its access is reported removed without waiting for
  the next event.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.realtime.envelope import MessageType
from specivo.realtime.events import LiveEvent
from specivo.realtime.publisher import publish, publish_now


async def sessions_revoked(session_ids: Iterable[uuid.UUID | str], *, user_id: int | None = None) -> None:
    """Tell every hub that these login sessions ended. Never raises."""
    for session_id in dict.fromkeys(str(sid) for sid in session_ids):
        payload: dict[str, object] = {"session_id": session_id}
        if user_id is not None:
            payload["user_id"] = user_id
        await publish_now(LiveEvent(MessageType.CONTROL_SESSION_REVOKED, payload=payload))


def user_disabled(session: AsyncSession, user_id: int) -> None:
    """Close the user's sockets once *session* commits (deactivated or locked)."""
    publish(session, LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": user_id}))


def access_changed(session: AsyncSession, *, project_id: int | None = None, user_id: int | None = None) -> None:
    """Re-resolve matching grants once *session* commits; with neither argument, every grant."""
    payload: dict[str, int] = {}
    if project_id is not None:
        payload["project_id"] = project_id
    if user_id is not None:
        payload["user_id"] = user_id
    publish(session, LiveEvent(MessageType.CONTROL_ACCESS_CHANGED, payload=payload))
