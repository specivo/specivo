"""Every permission is classified as a read, a write, or a write that gates reads too.

The kind decides how an agent is bound to the person it works for
(``specivo.services.permission_kinds``). A new permission must be added to
``PERMISSION_KINDS`` by hand: these tests fail until it is.
"""

from __future__ import annotations

import pytest

from specivo.services import agent_read_guard
from specivo.services.permission_kinds import PERMISSION_KINDS, PermissionKind, binds_every_check, kind_of
from specivo.services.permission_service import Permission, _is_read

pytestmark = pytest.mark.unit

READ = PermissionKind.READ
GATING = PermissionKind.WRITE_GATING_READS


def test_every_permission_is_classified() -> None:
    missing = set(Permission) - set(PERMISSION_KINDS)
    assert not missing, f"classify these in permission_kinds.PERMISSION_KINDS: {sorted(missing)}"
    assert set(PERMISSION_KINDS) == set(Permission)


def test_the_read_permissions_are_the_reviewed_ones() -> None:
    """Changing this list changes what binds an agent on every check: review it with the security rules."""
    reads = {p for p, kind in PERMISSION_KINDS.items() if kind is READ}
    assert reads == {
        Permission.VIEW_ISSUES,
        Permission.VIEW_PRIVATE_NOTES,
        Permission.VIEW_PRIVATE_ISSUES,
        Permission.VIEW_WIKI,
        Permission.VIEW_MEETINGS,
        Permission.VIEW_CONVERSATIONS,
        Permission.VIEW_TIME_ENTRIES,
        Permission.VIEW_AI_USAGE,
    }


def test_the_writes_that_gate_reads_are_the_reviewed_ones() -> None:
    """Each of these gates a read that checks the person through ``agent_read_guard``."""
    gating = {p for p, kind in PERMISSION_KINDS.items() if kind is GATING}
    assert gating == {
        Permission.MANAGE_PROJECT,
        Permission.DELETE_WIKI_PAGES,
        Permission.MANAGE_RECURRING_TASKS,
        Permission.MANAGE_GLOSSARY,
        Permission.MANAGE_CLIENTS,
        Permission.ADD_ISSUES,
        Permission.MANAGE_MEETINGS,
    }


@pytest.mark.parametrize("permission", list(Permission))
def test_the_read_binding_follows_the_kind_not_the_name(permission: Permission) -> None:
    assert _is_read(permission) is (kind_of(permission) is READ)
    assert _is_read(str(permission)) is _is_read(permission)


def test_an_unknown_key_binds_like_a_read() -> None:
    assert binds_every_check("view_something_new") is True
    assert binds_every_check("manage_something_new") is True
    with pytest.raises(ValueError, match="manage_something_new"):
        kind_of("manage_something_new")


async def test_the_read_guard_refuses_a_write_permission_that_gates_no_read() -> None:
    with pytest.raises(ValueError, match="WRITE_GATING_READS"):
        await agent_read_guard.require(None, None, Permission.EDIT_ISSUES, 1)  # type: ignore[arg-type]
