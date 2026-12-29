"""Whom ``audit_search_text.shown_details`` shows the text an agent typed."""

from __future__ import annotations

import pytest

from specivo.models.security_audit import SecurityAuditLog
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.audit_search_text import shown_details, typed_query
from specivo.testing.factories.user import ServiceAccountFactory, UserFactory

pytestmark = pytest.mark.unit

PERSON, FORMER, AGENT = 1, 2, 3


def _row(user_id: int, on_behalf_of: int | None = None) -> SecurityAuditLog:
    details = {"tool": "who_knows", "query": "otters"}
    if on_behalf_of is not None:
        details["on_behalf_of"] = on_behalf_of
    return SecurityAuditLog(user_id=user_id, details=details)


def _shown(row: SecurityAuditLog, viewer_id: int, **kw: bool) -> bool:
    details = shown_details(row, UserFactory.build(id=viewer_id, **kw))
    assert details["tool"] == "who_knows"
    assert ("query" in details) or ("on_behalf_of" not in details)
    return "query" in details


def test_a_persons_own_key_shows_them_what_it_typed() -> None:
    assert _shown(_row(PERSON), PERSON)
    assert not _shown(_row(PERSON), FORMER)


def test_after_an_agent_changed_hands_each_person_reads_what_was_typed_for_them() -> None:
    row = _row(AGENT, on_behalf_of=FORMER)
    assert _shown(row, FORMER)
    assert not _shown(row, PERSON)


def test_an_agent_reads_as_the_person_it_works_for_now() -> None:
    agent = ServiceAccountFactory.build(id=AGENT)
    with acting_principal.bound(ActingPrincipal(actor_id=AGENT, on_behalf_of_id=PERSON)):
        assert "query" in shown_details(_row(AGENT, on_behalf_of=PERSON), agent)
        assert "query" not in shown_details(_row(AGENT, on_behalf_of=FORMER), agent)


def test_a_row_that_names_no_person_shows_to_no_one_but_the_account_and_administrators() -> None:
    row = _row(AGENT)
    assert not _shown(row, PERSON)
    assert _shown(row, AGENT)
    assert _shown(row, PERSON, is_admin=True)


def test_an_administrators_project_limited_key_is_not_shown_it() -> None:
    with bound_scope(ProjectScope(frozenset({1}))):
        assert not _shown(_row(AGENT, on_behalf_of=FORMER), PERSON, is_admin=True)


def test_a_stored_query_names_the_person_an_agent_typed_it_for() -> None:
    assert typed_query("otters", PERSON) == {"query": "otters"}
    with acting_principal.bound(ActingPrincipal(actor_id=AGENT, on_behalf_of_id=PERSON)):
        assert typed_query("otters", AGENT) == {"query": "otters", "on_behalf_of": PERSON}
        assert typed_query(None, AGENT) == {"query": None}
    # A person's own key, and an agent that acts for nobody.
    for principal in (
        ActingPrincipal(actor_id=PERSON, on_behalf_of_id=PERSON),
        ActingPrincipal(actor_id=PERSON, autonomous=True),
    ):
        with acting_principal.bound(principal):
            assert typed_query("otters", PERSON) == {"query": "otters"}
