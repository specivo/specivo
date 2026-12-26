"""Search for an agent working for a person: the person's visibility, in SQL next to the agent's.

Search computes one row per reachable project in ``user_visibility``.
For a bound agent, it intersects both readers' projects there, including
the check that the person is active. It keeps both issue visibility levels:
an issue can belong to one reader without belonging to the other.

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


def visibility_cte(user: User, body: str) -> str:
    """Build the visibility CTE, intersecting project reach once for bound agents."""
    if bound_person_id(user) is None:
        return f"WITH user_visibility AS ({body})"
    person_body = body.replace(":current_user_id", f":{PERSON_PARAM}").replace(
        ":viewer_is_anonymous", ":person_is_anonymous"
    )
    return f"""WITH actor_visibility AS ({body}),
            person_visibility AS ({person_body}),
            user_visibility AS MATERIALIZED (
                SELECT av.project_id, av.visibility_level,
                       pv.visibility_level AS person_level,
                       av.can_view_wiki AND pv.can_view_wiki AS can_view_wiki
                FROM actor_visibility av
                JOIN person_visibility pv ON pv.project_id = av.project_id
                WHERE {_ACTIVE}
            )"""  # noqa: S608


def issue_sql(user: User, alias: str) -> str:
    """`` AND ...`` admitting issue row *alias* for the person too (a person owns what they authored, are
    assigned or had created for them, ``issue_ownership``); empty when *user* is not bound."""
    if bound_person_id(user) is None:
        return ""
    own = (
        f"({alias}.assigned_to_id = :{PERSON_PARAM} OR {alias}.on_behalf_of_id = :{PERSON_PARAM}"
        f" OR {alias}.author_id = :{PERSON_PARAM})"
    )
    return f" AND {issue_level_sql(alias, own, 'person_level')}"


def issue_level_sql(alias: str, own: str, level: str = "visibility_level") -> str:
    """Issue visibility against a reader's project levels and independent ownership rule.

    The project sets are uncorrelated so PostgreSQL can hash them once per
    statement. Only the private flag and ownership need the candidate row.
    Level 3 (``view_private_issues``) admits private issues of others too.
    """
    project = f"{alias}.project_id"
    return f"""(({alias}.is_private = false
                 AND {project} IN (SELECT project_id FROM user_visibility WHERE {level} >= 2))
                OR {project} IN (SELECT project_id FROM user_visibility WHERE {level} >= 3)
                OR ({own}
                    AND {project} IN (SELECT project_id FROM user_visibility WHERE {level} > 0)))"""  # noqa: S608


def decision_issue_condition(user: User) -> str:
    """The project-level issue permission a decision needs from both readers."""
    if bound_person_id(user) is None:
        return "visibility_level > 0"
    return "visibility_level > 0 AND person_level > 0"
