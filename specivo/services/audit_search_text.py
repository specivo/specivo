"""Who is shown the text an agent typed into a search, in the steps read from the audit log.

What was typed can hold anything: the name of a restricted chat, its address,
words of it. No filter finds all of that, so the ``query`` of a row is shown
only to the person the agent worked for (a key's own person, when it acts for
nobody) and to administrators. A project manager is shown the step without it.
The session page, its REST twin, the Agents tab of an issue and the evidence
trail follow this rule.

Of the tools that take a query only ``specivo_who_knows`` writes its row under
a project; the rows of ordinary searches name none, so a manager is not shown
them at all.

Every writer of a query (``specivo_search``, ``specivo_who_knows``, REST and
web search) takes its details from :func:`typed_query`, which adds the person
the agent worked for: an agent may be given to another person while its session
goes on, and what was typed stays with the one it was typed for.

Accepted limit: a row that names no person (written before that detail was
stored, or by an account that acts for nobody) shows its text in an evidence
trail to the person of the write the trail belongs to, who may have got the
agent after the search. Hiding such rows would take the text out of every
older trail; they end with the audit log's retention.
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


def typed_query(query: str | None, actor_id: int) -> dict[str, Any]:
    """The details of a row that stores what *actor_id* typed: the *query*, and whom an agent typed it for."""
    from specivo.services.acting_principal import person_acted_for

    person = person_acted_for(actor_id) if query else None
    return {QUERY: query} if person is None else {QUERY: query, ON_BEHALF_OF: person}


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


__all__ = ["ON_BEHALF_OF", "QUERY", "person_of", "shown_details", "typed_query"]
