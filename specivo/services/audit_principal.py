"""What an audit row says about the principal of a request made through an API key.

Shared by the audit writers that record administrative actions (embedding
model retires, the credential broker), so their rows say alike which key
acted, in which agent session, and for whom.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.services import acting_principal

if TYPE_CHECKING:
    from specivo.models.user import User

__all__ = ["principal_details"]


def principal_details(actor: User) -> dict[str, Any]:
    """The key, its agent session, and ``on_behalf_of`` or ``autonomous``; empty outside a key's request."""
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        return {}
    out: dict[str, Any] = {"api_key_id": principal.api_key_id}
    if principal.agent_session_id is not None:
        out["agent_session"] = principal.agent_session_id
    if principal.acts_for_someone_else:
        out["on_behalf_of"] = principal.on_behalf_of_id
    elif principal.autonomous:
        out["autonomous"] = True
    return out
