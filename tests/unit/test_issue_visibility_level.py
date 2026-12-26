"""Issue visibility levels: ``issues_visibility`` read together with ``view_private_issues``."""

from __future__ import annotations

import pytest

from specivo.models.role import RoleBuiltin
from specivo.services.issue_visibility_level import ALL_WITH_PRIVATE, best_level, level_of, role_level, stricter
from specivo.services.permission_catalogue import NON_MEMBER_ALLOWED, requires_closure
from specivo.services.permission_kinds import PERMISSION_KINDS, PermissionKind
from specivo.services.permission_service import Permission, ResolvedRole

pytestmark = pytest.mark.unit

_BOTH = ["view_issues", "view_private_issues"]


@pytest.mark.parametrize(
    ("visibility", "permissions", "expected"),
    [
        ("default", _BOTH, ALL_WITH_PRIVATE),
        ("all", _BOTH, ALL_WITH_PRIVATE),
        ("all", ["*"], ALL_WITH_PRIVATE),
        ("own", _BOTH, "own"),
        ("own", ["*"], "own"),
        ("default", ["view_issues"], "default"),
        ("default", ["view_private_issues"], None),
        (None, _BOTH, None),
    ],
)
def test_level_of(visibility: str | None, permissions: list[str], expected: str | None) -> None:
    assert level_of(visibility, permissions, membership=True) == expected


def test_only_membership_roles_reach_the_private_level() -> None:
    assert level_of("default", _BOTH, membership=False) == "default"
    member = ResolvedRole(id=1, name="Member", permissions=frozenset(_BOTH), issues_visibility="default")
    non_member = ResolvedRole(
        id=2,
        name="Non member",
        permissions=frozenset(_BOTH),
        issues_visibility="default",
        builtin=RoleBuiltin.NON_MEMBER,
    )
    anonymous = ResolvedRole(
        id=None, name="Anonymous", permissions=frozenset(_BOTH), issues_visibility="default", transient=True
    )
    assert role_level(member) == ALL_WITH_PRIVATE
    assert role_level(non_member) == "default"
    assert role_level(anonymous) == "default"


def test_best_level_precedence() -> None:
    assert best_level([]) is None
    assert best_level([None]) is None
    assert best_level(["own", "default"]) == "default"
    assert best_level(["own", "all", "default"]) == "all"
    assert best_level(["own", ALL_WITH_PRIVATE, "all"]) == ALL_WITH_PRIVATE


def test_permission_in_catalogue() -> None:
    permission = Permission.VIEW_PRIVATE_ISSUES
    assert requires_closure(permission) == frozenset({Permission.VIEW_ISSUES})
    assert permission not in NON_MEMBER_ALLOWED
    assert PERMISSION_KINDS[permission] is PermissionKind.READ


def test_stricter_takes_the_less_permissive_level() -> None:
    assert stricter(ALL_WITH_PRIVATE, "all") == "all"
    assert stricter("own", ALL_WITH_PRIVATE) == "own"
    assert stricter(ALL_WITH_PRIVATE, ALL_WITH_PRIVATE) == ALL_WITH_PRIVATE
    assert stricter("all", "default") == "default"
    assert stricter(None, "all") is None
    assert stricter("own", None) is None
