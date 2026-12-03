"""The conversations orphan sweep, audited: what ``conversations.api.sweep_orphans`` found, as audit events.

The sweep itself (:mod:`specivo.conversations.services.orphan_sweep`) finds
and repairs; this module writes each finding as one audit event in the same
transaction (no actor: a task did it), so a repair and its record commit
together. Event ``conversation_access_repaired`` for a repaired access,
``conversation_orphan_found`` for the rest; ``details`` carry the finding,
the conversation's id and kind, and ids, never text.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

ACCESS_REPAIRED = "access_repaired"
PROJECT_GONE = "project_gone"

_audit = SecurityAuditService()


async def sweep_and_audit(session: AsyncSession) -> int:
    """Run the sweep and audit every finding; how many there were."""
    findings = await conversations.sweep_orphans(session)
    for finding in findings:
        event = (
            AuditEvent.CONVERSATION_ACCESS_REPAIRED
            if finding.finding == ACCESS_REPAIRED
            else AuditEvent.CONVERSATION_ORPHAN_FOUND
        )
        await _audit.log_event(
            session,
            event,
            resource_type="conversation",
            resource_id=finding.conversation_id,
            # A gone project has no row to name; the id stays in the details.
            project_id=None if finding.finding == PROJECT_GONE else finding.project_id,
            details={
                "finding": finding.finding,
                "kind": finding.kind,
                "conversation_project_id": finding.project_id,
                **finding.details,
            },
        )
    return len(findings)
