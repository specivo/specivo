"""The audit row of a presented credential that was refused (``auth_failure``), on the shared audit throttle.

Used by the REST authentication (``specivo.core.security``), the MCP key
checks (``specivo.mcp.auth``) and the realtime socket's ticket check.
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def audit_refused_credential(
    session: AsyncSession,
    reason: str,
    *,
    source: str | None = None,
    api_key_id: int | None = None,
    **request_columns: str | None,
) -> None:
    """Record a presented credential that was refused as ``auth_failure``; never raises.

    Throttled per client address (an IPv6 /64), *source* and *reason*
    (``specivo.services.audit_throttle.write_per_address``): one row a
    minute, the next one carrying ``details["suppressed"]``, the number left
    out, or a summary row once the address stops. Inside a request the row
    is held and written after the response by ``AuditBatchMiddleware``;
    elsewhere in a session of its own on *session*'s engine, so a refusal's
    rollback never takes it along. Without Valkey every refusal is written.
    The REST path (no *source*), MCP (``mcp``) and the realtime socket
    (``realtime``) are throttled apart. *request_columns* (``ip_address``,
    ``request_id``, ``user_agent``) win over the bound audit context's.

    *api_key_id* names a key that exists and was refused (inactive, expired,
    or used from an address its allowlist forbids: ``refused_api_key_id``).
    It goes into ``details`` and the throttle key, so two keys refused from
    one address are counted apart; the number of such keys per address is
    bounded by the number of real keys. Never pass it for an unknown key or a
    bad token: the id would be the sender's to choose.
    """
    try:
        from specivo.services import audit_throttle
        from specivo.services.security_audit_service import AuditEvent

        details: dict[str, str | int] = {"reason": reason}
        name = reason
        if source is not None:
            details["source"] = source
            name = f"{source}:{reason}"
        if api_key_id is not None:
            details["api_key_id"] = api_key_id
            name = f"{name}:{api_key_id}"
        await audit_throttle.write_per_address(
            session, AuditEvent.AUTH_FAILURE, name, details=details, user_id=None, **request_columns
        )
    except Exception:
        logger.warning("Security audit logging failed for a refused credential", exc_info=True)
