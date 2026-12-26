"""Issue visibility levels: a role's ``issues_visibility`` read together with ``view_private_issues``.

A role's level in a project is what its holders see of the project's issues:

* ``own``: only their own issues (``issue_ownership``);
* ``default`` / ``all``: issues that are not private, plus their own private ones;
* :data:`ALL_WITH_PRIVATE`: every issue, other people's private ones too. A
  membership role reaches it when it grants ``view_issues`` and
  ``view_private_issues`` and its visibility is ``all`` or ``default``. With
  ``own`` the permission adds nothing, and the Non member and anonymous roles
  never reach it (they are not memberships).

The level is derived, never stored: ``roles.issues_visibility`` keeps its three
values. ``IssueService`` turns a level into its clause (``_visibility_clause``),
its Python check (``_visible_at``) and notification recipients
(``users_who_can_view``); search mirrors it in SQL (level 3 of
``search_person_binding.issue_level_sql``).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any

from specivo.models.role import RoleBuiltin
from specivo.services.permission_service import Permission, ResolvedRole, role_grants

#: The level of a role that also shows other people's private issues.
ALL_WITH_PRIVATE = "all_with_private"

#: From the most permissive level to the least.
_PRECEDENCE: tuple[str, ...] = (ALL_WITH_PRIVATE, "all", "default", "own")
_WIDE: frozenset[str] = frozenset({"all", "default"})


def level_of(visibility: str | None, permissions: Collection[Any], *, membership: bool) -> str | None:
    """The level a role with *visibility* and *permissions* gives; None when it grants no ``view_issues``."""
    if visibility is None or not role_grants(permissions, Permission.VIEW_ISSUES):
        return None
    if membership and visibility in _WIDE and role_grants(permissions, Permission.VIEW_PRIVATE_ISSUES):
        return ALL_WITH_PRIVATE
    return visibility


def role_level(role: ResolvedRole) -> str | None:
    """:func:`level_of` for a resolved role: only a membership role (custom, not transient) sees private issues."""
    membership = role.builtin == RoleBuiltin.CUSTOM and not role.transient
    return level_of(role.issues_visibility, role.permissions, membership=membership)


def best_level(levels: Iterable[str | None]) -> str | None:
    """The most permissive of *levels* (None entries ignored), or None when there is none."""
    seen = {level for level in levels if level is not None}
    return next((level for level in _PRECEDENCE if level in seen), None)


def stricter(a: str | None, b: str | None) -> str | None:
    """The less permissive of levels *a* and *b* (an agent and its person); None when either is None."""
    if a is None or b is None:
        return None
    return max(a, b, key=_PRECEDENCE.index)
