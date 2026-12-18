"""Search for an agent working for a person: the person's visibility, in SQL next to the agent's.

Raw search SQL decides visibility with one CTE of the caller's projects
(``search_service``, ``user_visibility``). An agent working for a person
reads only what both may see (``acting_principal.read_binding``), so for
such an agent the search adds a second CTE, ``person_visibility``, built from
the same SQL with the person in place of the caller, and every issue, comment,
wiki, attachment and decision predicate also asks it. A person who is an
administrator sees everything (nothing is added); one who is not active
sees nothing.

Only the principal is read here (synchronously): its ``person_is_admin`` is
set when the agent's key authenticates (``acting_principal.activate_checked``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.services import acting_principal

if TYPE_CHECKING:
    from specivo.models.user import User

#: The bound parameter holding the person's user id.
PERSON_PARAM = "person_user_id"
_ACTIVE = f"EXISTS (SELECT 1 FROM users pu WHERE pu.id = :{PERSON_PARAM} AND pu.status = 'active')"  # noqa: S608


def bound_person_id(user: User) -> int | None:
    """The person whose visibility binds *user*'s search in this call, or None (not an agent, or an admin person)."""
    principal = acting_principal.principal_for(user.id)
    if principal is None or not principal.acts_for_someone_else or principal.person_is_admin:
        return None
    return principal.on_behalf_of_id


def params(user: User) -> dict[str, Any]:
    """The bind parameters the person's predicates read (none when *user* is not bound)."""
    person_id = bound_person_id(user)
    return {} if person_id is None else {PERSON_PARAM: person_id, "person_is_anonymous": False}


def person_cte(user: User, body: str) -> str:
    """``, person_visibility AS (...)``: the caller's CTE *body* for the person; empty when *user* is not bound."""
    if bound_person_id(user) is None:
        return ""
    person_body = body.replace(":current_user_id", f":{PERSON_PARAM}").replace(
        ":viewer_is_anonymous", ":person_is_anonymous"
    )
    return f", person_visibility AS ({person_body})"


def issue_sql(user: User, alias: str) -> str:
    """`` AND ...`` admitting issue row *alias* for the person too (a person owns what they authored, are
    assigned or had created for them, ``issue_ownership``); empty when *user* is not bound."""
    if bound_person_id(user) is None:
        return ""
    own = (
        f"({alias}.assigned_to_id = :{PERSON_PARAM} OR {alias}.on_behalf_of_id = :{PERSON_PARAM}"
        f" OR {alias}.author_id = :{PERSON_PARAM})"
    )
    return f""" AND {_ACTIVE} AND EXISTS (SELECT 1 FROM person_visibility pv
                    WHERE pv.project_id = {alias}.project_id
                    AND ((pv.visibility_level >= 2 AND ({alias}.is_private = false OR {own}))
                         OR (pv.visibility_level = 1 AND {own})))"""  # noqa: S608


def project_sql(user: User, project_id_column: str, condition: str) -> str:
    """`` AND ...`` admitting *project_id_column* when the person's ``pv`` row meets *condition*; empty when
    *user* is not bound."""
    if bound_person_id(user) is None:
        return ""
    return (
        f" AND {_ACTIVE} AND EXISTS (SELECT 1 FROM person_visibility pv"  # noqa: S608
        f" WHERE pv.project_id = {project_id_column} AND {condition})"
    )


def wiki_sql(user: User, project_id_column: str) -> str:
    """`` AND ...`` admitting the wiki of *project_id_column* for the person too; empty when *user* is not bound."""
    return project_sql(user, project_id_column, "pv.can_view_wiki")
