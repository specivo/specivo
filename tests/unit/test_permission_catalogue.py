"""The permission catalogue: complete, acyclic, and consistent with every role the product seeds."""

from __future__ import annotations

import pytest

from specivo.cli.seed import _DEFAULT_ROLES
from specivo.core.exceptions import ValidationError
from specivo.services.permission_catalogue import (
    CATALOGUE_ORDER,
    FULL_ACCESS,
    NON_MEMBER_ALLOWED,
    PERMISSION_GROUPS,
    PERMISSION_REQUIRES,
    catalogue_payload,
    normalise_permissions,
    not_allowed_for_non_member,
    requires_closure,
)
from specivo.services.permission_service import Permission

pytestmark = pytest.mark.unit

# Roles the migrations create rather than the seed (0046 Automation, 0032 Non member).
_AUTOMATION = ["view_issues", "edit_issues", "add_issue_notes"]
_NON_MEMBER = ["view_issues"]


def test_every_permission_is_in_exactly_one_group() -> None:
    keys = [info.key for group in PERMISSION_GROUPS for info in group.permissions]
    assert len(keys) == len(set(keys))
    assert set(keys) == set(Permission)
    assert len(CATALOGUE_ORDER) == len(Permission) == 39


def test_group_keys_are_unique() -> None:
    keys = [group.key for group in PERMISSION_GROUPS]
    assert len(keys) == len(set(keys))


def test_unenforced_permissions_are_marked() -> None:
    unenforced = {info.key for group in PERMISSION_GROUPS for info in group.permissions if not info.enforced}
    assert unenforced == {
        Permission.MANAGE_SUBTASKS,
        Permission.DELETE_OWN_NOTES,
        Permission.DELETE_NOTES,
        Permission.INGEST_CONVERSATIONS,
    }


def test_requires_map_is_valid_and_acyclic() -> None:
    for key, prerequisites in PERMISSION_REQUIRES.items():
        assert isinstance(key, Permission)
        assert prerequisites and all(isinstance(p, Permission) for p in prerequisites)
        assert key not in requires_closure(key), f"{key} depends on itself"


def test_closure_is_transitive() -> None:
    assert requires_closure(Permission.DELETE_WIKI_PAGES) == {Permission.MANAGE_WIKI, Permission.VIEW_WIKI}
    assert requires_closure(Permission.MANAGE_RECURRING_TASKS) == {Permission.ADD_ISSUES, Permission.VIEW_ISSUES}
    assert requires_closure(Permission.EDIT_OWN_NOTES) == {Permission.ADD_ISSUE_NOTES, Permission.VIEW_ISSUES}
    assert requires_closure(Permission.VIEW_ISSUES) == frozenset()


def test_non_member_allowed_is_closed_under_requires() -> None:
    for permission in NON_MEMBER_ALLOWED:
        assert requires_closure(permission) <= NON_MEMBER_ALLOWED, permission
    assert len(NON_MEMBER_ALLOWED) == 13


@pytest.mark.parametrize(
    "permissions",
    [pytest.param(role["permissions"], id=role["name"]) for role in _DEFAULT_ROLES]
    + [pytest.param(_AUTOMATION, id="Automation"), pytest.param(_NON_MEMBER, id="Non member")],
)
def test_seeded_roles_are_closed(permissions: list[str]) -> None:
    """A first save of an untouched role adds nothing."""
    assert set(normalise_permissions(permissions)) == set(permissions)


def test_seeded_developer_can_edit_the_wiki() -> None:
    developer = next(r for r in _DEFAULT_ROLES if r["name"] == "Developer")
    assert "manage_wiki" in developer["permissions"]


def test_non_member_seed_is_within_the_ceiling() -> None:
    assert not_allowed_for_non_member(_NON_MEMBER) == []


class TestNormalise:
    def test_adds_the_closure(self) -> None:
        assert normalise_permissions(["delete_wiki_pages"]) == ["view_wiki", "manage_wiki", "delete_wiki_pages"]

    def test_full_access_collapses(self) -> None:
        assert normalise_permissions(["view_issues", FULL_ACCESS, "log_time"]) == [FULL_ACCESS]

    def test_full_access_wins_over_unknown_keys(self) -> None:
        assert normalise_permissions(["nope", FULL_ACCESS]) == [FULL_ACCESS]

    def test_unknown_key_raises(self) -> None:
        with pytest.raises(ValidationError) as excinfo:
            normalise_permissions(["view_issues", "fly", "teleport"])
        assert excinfo.value.field == "permissions"
        assert excinfo.value.details == {"unknown": ["fly", "teleport"]}

    def test_dedupes_and_orders_by_catalogue(self) -> None:
        result = normalise_permissions(["manage_project", "log_time", "view_issues", "log_time", "add_issues"])
        assert result == ["view_issues", "add_issues", "view_time_entries", "log_time", "manage_project"]

    def test_empty(self) -> None:
        assert normalise_permissions([]) == []


class TestNonMemberCeiling:
    def test_full_access_is_refused_first(self) -> None:
        assert not_allowed_for_non_member(["delete_issues", FULL_ACCESS]) == [FULL_ACCESS, "delete_issues"]

    def test_allowed_set_passes(self) -> None:
        assert not_allowed_for_non_member([p.value for p in NON_MEMBER_ALLOWED]) == []

    def test_management_and_delete_are_refused(self) -> None:
        refused = not_allowed_for_non_member(["view_issues", "manage_members", "delete_wiki_pages", "manage_wiki"])
        assert refused == ["delete_wiki_pages", "manage_members"]


def test_payload_shape() -> None:
    payload = catalogue_payload()
    # "Not used yet" permissions are listed but not counted.
    assert sum(len(g["permissions"]) for g in payload["groups"]) == 39
    assert payload["total"] == 35
    assert [g["key"] for g in payload["groups"]] == [
        "issues",
        "comments",
        "wiki",
        "meetings",
        "conversations",
        "planning",
        "time",
        "ai_usage",
        "project",
    ]
    wiki = next(g for g in payload["groups"] if g["key"] == "wiki")
    assert wiki["module"] == "wiki"
    delete = next(p for p in wiki["permissions"] if p["key"] == "delete_wiki_pages")
    assert delete == {
        "key": "delete_wiki_pages",
        "label": "Delete wiki pages",
        "description": "Delete wiki pages.",
        "enforced": True,
        "requires": ["view_wiki", "manage_wiki"],
    }
    assert all(isinstance(p["label"], str) for g in payload["groups"] for p in g["permissions"])
    assert set(payload["non_member_allowed"]) == {p.value for p in NON_MEMBER_ALLOWED}


def test_total_counts_only_enforced_permissions() -> None:
    payload = catalogue_payload()
    listed = [p for g in payload["groups"] for p in g["permissions"]]
    unused = {p["key"] for p in listed if not p["enforced"]}
    assert unused == {"manage_subtasks", "delete_own_notes", "delete_notes", "ingest_conversations"}
    assert payload["total"] == len(listed) - len(unused)


def test_descriptions_address_the_reader() -> None:
    """Descriptions speak to the administrator as "you", never of "the user"."""
    for group in catalogue_payload()["groups"]:
        for p in group["permissions"]:
            assert "the user" not in p["description"].lower(), p["key"]
    comments = next(g for g in catalogue_payload()["groups"] if g["key"] == "comments")
    edit_own = next(p for p in comments["permissions"] if p["key"] == "edit_own_notes")
    assert edit_own["description"] == "Add and remove attachments on your own comments."


def test_meetings_group_is_gated_by_its_module_and_closed_to_non_members() -> None:
    from specivo.services.permission_catalogue import NON_MEMBER_ALLOWED, PERMISSION_MODULES, requires_closure

    meetings = {Permission.VIEW_MEETINGS, Permission.MANAGE_MEETINGS, Permission.DELETE_MEETINGS}
    assert {key for key in meetings if PERMISSION_MODULES[key.value] == "meetings"} == meetings
    assert not meetings & NON_MEMBER_ALLOWED
    assert requires_closure(Permission.DELETE_MEETINGS) == {Permission.MANAGE_MEETINGS, Permission.VIEW_MEETINGS}


def test_conversations_group_is_gated_by_its_module_and_closed_to_non_members() -> None:
    from specivo.services.permission_catalogue import NON_MEMBER_ALLOWED, PERMISSION_MODULES, requires_closure
    from specivo.services.permission_service import ANONYMOUS_PERMISSION_CEILING

    group = {
        Permission.VIEW_CONVERSATIONS,
        Permission.MANAGE_CONVERSATIONS,
        Permission.INGEST_CONVERSATIONS,
        Permission.DELETE_CONVERSATIONS,
    }
    assert {key for key in group if PERMISSION_MODULES[key.value] == "conversations"} == group
    assert not group & NON_MEMBER_ALLOWED
    assert not group & set(ANONYMOUS_PERMISSION_CEILING)
    assert requires_closure(Permission.DELETE_CONVERSATIONS) == {
        Permission.MANAGE_CONVERSATIONS,
        Permission.VIEW_CONVERSATIONS,
    }
    assert not requires_closure(Permission.INGEST_CONVERSATIONS)  # a bot sends messages and reads nothing


def test_manage_decisions_needs_view_issues_and_is_closed_to_non_members() -> None:
    from specivo.services.permission_catalogue import PERMISSION_MODULES

    assert PERMISSION_MODULES[Permission.MANAGE_DECISIONS.value] == "issue_tracking"
    assert requires_closure(Permission.MANAGE_DECISIONS) == {Permission.VIEW_ISSUES}
    assert Permission.MANAGE_DECISIONS not in NON_MEMBER_ALLOWED


def test_manage_clients_needs_view_issues_and_is_closed_to_non_members() -> None:
    from specivo.services.permission_catalogue import PERMISSION_MODULES

    assert PERMISSION_MODULES[Permission.MANAGE_CLIENTS.value] == "issue_tracking"
    assert requires_closure(Permission.MANAGE_CLIENTS) == {Permission.VIEW_ISSUES}
    assert Permission.MANAGE_CLIENTS not in NON_MEMBER_ALLOWED


def test_manage_glossary_needs_view_wiki_and_is_closed_to_non_members() -> None:
    from specivo.services.permission_catalogue import PERMISSION_MODULES

    assert PERMISSION_MODULES[Permission.MANAGE_GLOSSARY.value] == "wiki"
    assert requires_closure(Permission.MANAGE_GLOSSARY) == {Permission.VIEW_WIKI}
    assert Permission.MANAGE_GLOSSARY not in NON_MEMBER_ALLOWED
