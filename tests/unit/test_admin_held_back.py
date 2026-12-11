"""``acting_principal.admin_held_back`` and the admin shortcuts of ``api_key_scope`` that read it."""

from __future__ import annotations

import pytest

from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.api_key_scope import ProjectScope, acts_as_admin, admin_reaches, bound_scope, is_global_admin
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = pytest.mark.unit

PERSON = 50


def _agent(*, admin: bool = True, works_for: int | None = PERSON):
    return ServiceAccountFactory.build(id=7, is_admin=admin, works_for_id=works_for)


def _principal(*, person_is_admin: bool = False, on_behalf_of: int | None = PERSON) -> ActingPrincipal:
    return ActingPrincipal(
        actor_id=7,
        api_key_id=1,
        on_behalf_of_id=on_behalf_of,
        autonomous=on_behalf_of is None,
        person_is_admin=person_is_admin,
    )


def _rights(user) -> tuple[bool, bool, bool]:
    return acts_as_admin(user), is_global_admin(user), admin_reaches(user, 3)


def test_an_admin_agent_for_a_non_admin_person_holds_no_admin_rights() -> None:
    agent = _agent()
    with acting_principal.bound(_principal()):
        assert acting_principal.admin_held_back(agent) is not None
        assert _rights(agent) == (False, False, False)


def test_a_principal_whose_person_was_never_read_fails_closed() -> None:
    """``person_is_admin`` starts False: nothing grants admin rights before the person is read."""
    agent = _agent()
    with acting_principal.bound(ActingPrincipal(actor_id=7, api_key_id=1, on_behalf_of_id=PERSON)):
        assert _rights(agent) == (False, False, False)


def test_an_admin_agent_for_an_admin_person_keeps_them() -> None:
    agent = _agent()
    with acting_principal.bound(_principal(person_is_admin=True)):
        assert acting_principal.admin_held_back(agent) is None
        assert _rights(agent) == (True, True, True)


def test_an_autonomous_admin_agent_keeps_them() -> None:
    agent = _agent(works_for=None)
    with acting_principal.bound(_principal(on_behalf_of=None)):
        assert _rights(agent) == (True, True, True)


def test_a_signed_in_admin_and_a_persons_own_key_keep_them() -> None:
    admin = AdminUserFactory.build(id=7)
    assert _rights(admin) == (True, True, True)
    with acting_principal.bound(ActingPrincipal(actor_id=7, api_key_id=1, on_behalf_of_id=7)):
        assert _rights(admin) == (True, True, True)


def test_only_the_principals_actor_is_held_back() -> None:
    """The person the agent works for, checked in the same call, keeps their own rights."""
    person = AdminUserFactory.build(id=PERSON)
    with acting_principal.bound(_principal()):
        assert _rights(person) == (True, True, True)


def test_a_non_admin_is_never_an_admin() -> None:
    user = UserFactory.build(id=7, is_admin=False)
    with acting_principal.bound(_principal(person_is_admin=True)):
        assert _rights(user) == (False, False, False)


def test_the_project_limit_still_applies_to_a_kept_admin() -> None:
    agent = _agent()
    with acting_principal.bound(_principal(person_is_admin=True)), bound_scope(ProjectScope(frozenset({3}))):
        assert acts_as_admin(agent)
        assert not is_global_admin(agent)
        assert admin_reaches(agent, 3) and not admin_reaches(agent, 4)


def test_an_admin_agent_signed_in_with_no_principal_fails_closed() -> None:
    """Defence in depth: should a service account ever get a session, its person is not assumed an admin."""
    agent = _agent()
    with acting_principal.signed_in(agent.id):
        held = acting_principal.admin_held_back(agent)
        assert held is not None and held.on_behalf_of_id == PERSON
        assert _rights(agent) == (False, False, False)
    # An autonomous admin agent keeps them, signed in or not.
    autonomous = _agent(works_for=None)
    with acting_principal.signed_in(autonomous.id):
        assert _rights(autonomous) == (True, True, True)


def test_a_stored_admin_agent_checked_by_somebody_else_keeps_its_own_rules() -> None:
    """Only the signed-in account itself is concerned; another account's check is unchanged."""
    agent = _agent()
    assert _rights(agent) == (True, True, True)
    with acting_principal.signed_in(PERSON):
        assert _rights(agent) == (True, True, True)
