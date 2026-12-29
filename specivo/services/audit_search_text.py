"""Who is shown the text an agent typed into a search, in the steps read from the audit log.

What was typed can hold anything: the name of a restricted chat, its address,
words of it. No filter finds all of that, so the ``query`` of a row is shown
only to the person the agent worked for (a key's own person, when it acts for
nobody) and to administrators. A project manager is shown the step without it.
The session page, its REST twin, the Agents tab of an issue and the evidence
trail follow this rule.

Of the tools that take a query only ``specivo_who_knows`` writes its row under
a project; the rows of ordinary searches name none, so a manager is not shown
them at all. They do not store the person either: the evidence trail shows
them to the person of the write it belongs to.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from specivo.models.security_audit import SecurityAuditLog
    from specivo.models.user import User

#: The ``details`` keys of the typed text, and of the person the agent worked for when it typed it.
QUERY = "query"
ON_BEHALF_OF = "on_behalf_of"


def person_of(details: Mapping[str, Any]) -> int | None:
    """The person the row says the agent worked for; None when it says none."""
    person = details.get(ON_BEHALF_OF)
    return person if isinstance(person, int) else None


def shown_details(row: SecurityAuditLog, viewer: User) -> dict[str, Any]:
    """The details of *row* as *viewer* may see them: without the typed text, unless it is theirs to read.

    A row that does not say whom an agent account worked for (it worked for nobody, or the row is older
    than that detail) counts as the account's own: a person the agent works for is not shown its text.
    """
    from specivo.services.api_key_scope import is_global_admin
    from specivo.services.evidence_trail import is_own

    details = row.details or {}
    if QUERY not in details or is_global_admin(viewer) or is_own(viewer, row.user_id, person_of(details)):
        return details
    return {key: value for key, value in details.items() if key not in (QUERY, ON_BEHALF_OF)}


__all__ = ["ON_BEHALF_OF", "QUERY", "person_of", "shown_details"]
