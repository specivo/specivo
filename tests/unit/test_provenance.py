"""Provenance as pure logic: the acting principal's resolution, stamps, and the derived states.

- ``acting_principal.resolve``: a person's own key acts on behalf of that
  person; a service account on behalf of its ``works_for_id``, or
  autonomously without one; the Celery helpers bind "for a user" and
  "autonomous" and restore what was there;
- ``provenance.stamp``: ``person`` for the signed-in person, ``agent`` with
  the actor's key principal, ``unknown`` with no creator when neither proves
  who acted (never an assumed person), nothing borrowed from a principal of
  somebody else, a run's ``llm`` stamp from the task's principal;
- ``provenance.confirmation`` and ``provenance.acting`` for every origin and
  column combination.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from specivo.models.provenance import ORIGIN_CHECK_SQL, ORIGINS
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.provenance import (
    ACTING_AUTONOMOUS,
    ACTING_NOT_APPLICABLE,
    ACTING_ON_BEHALF_OF,
    ACTING_UNKNOWN,
    CONFIRMATION_AGENT_CONFIRMED,
    CONFIRMATION_CONFIRMED,
    CONFIRMATION_EXPLICIT,
    CONFIRMATION_REJECTED,
    CONFIRMATION_UNCONFIRMED,
    Stamp,
    acting,
    confirmation,
    confirmation_stamp,
    stamp,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 3, 4, 5, 6, tzinfo=UTC)


def _user(user_id: int, *, service: bool = False, works_for: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, is_service_account=service, works_for_id=works_for)


def _key(key_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=key_id)


class TestResolve:
    def test_a_person_s_own_key_acts_on_behalf_of_that_person(self) -> None:
        principal = acting_principal.resolve(_user(7), _key(70), agent_session_id=700)
        assert principal == ActingPrincipal(
            actor_id=7, api_key_id=70, agent_session_id=700, on_behalf_of_id=7, autonomous=False
        )
        assert not principal.acts_for_someone_else

    def test_a_service_account_acts_for_the_person_it_works_for(self) -> None:
        principal = acting_principal.resolve(_user(8, service=True, works_for=3), _key(80))
        assert principal == ActingPrincipal(actor_id=8, api_key_id=80, on_behalf_of_id=3, autonomous=False)
        assert principal.acts_for_someone_else

    def test_a_service_account_that_works_for_nobody_is_autonomous(self) -> None:
        principal = acting_principal.resolve(_user(9, service=True), _key(90))
        assert principal.on_behalf_of_id is None
        assert principal.autonomous is True
        assert not principal.acts_for_someone_else

    def test_a_browser_session_has_no_principal(self) -> None:
        assert acting_principal.current() is None
        assert acting_principal.principal_for(7) is None

    def test_task_helpers_bind_and_restore(self) -> None:
        with acting_principal.for_user(5):
            assert acting_principal.current() == ActingPrincipal(actor_id=None, on_behalf_of_id=5)
            with acting_principal.autonomous():
                assert acting_principal.current() == ActingPrincipal(actor_id=None, autonomous=True)
            assert acting_principal.current() == ActingPrincipal(actor_id=None, on_behalf_of_id=5)
        assert acting_principal.current() is None

    def test_activate_is_dropped_with_its_context(self) -> None:
        token = acting_principal.start_context()
        acting_principal.activate(_user(7), _key(70))
        assert acting_principal.principal_for(7) is not None
        acting_principal.end_context(token)
        assert acting_principal.current() is None

    def test_a_signed_in_person_is_dropped_with_its_context(self) -> None:
        token = acting_principal.start_context()
        acting_principal.sign_in(_user(7))
        assert acting_principal.is_signed_in(7)
        assert not acting_principal.is_signed_in(4)
        acting_principal.end_context(token)
        assert not acting_principal.is_signed_in(7)


class TestStamp:
    def test_a_person_in_a_browser(self) -> None:
        with acting_principal.signed_in(7):
            assert stamp(_user(7)) == Stamp(origin="person", created_by_id=7)

    def test_nobody_signed_in_and_no_principal_is_unknown_with_no_creator(self, caplog) -> None:
        """Outside a request, a task or command that set no principal claims nobody, and says so in the log."""
        with caplog.at_level("WARNING", logger="specivo.services.provenance"):
            assert stamp(_user(7)) == Stamp(origin="unknown")
        assert "origin 'unknown'" in caplog.text
        # Somebody else signed in does not make the actor a person either.
        with acting_principal.signed_in(4):
            assert stamp(_user(7)) == Stamp(origin="unknown")
        # Nor does a task acting for the actor: the task did not prove the actor did it.
        with acting_principal.for_user(7):
            assert stamp(_user(7)) == Stamp(origin="unknown")

    def test_an_agent_through_a_person_s_key(self) -> None:
        with acting_principal.bound(acting_principal.resolve(_user(7), _key(70), 700)):
            assert stamp(_user(7)) == Stamp(
                origin="agent",
                created_by_id=7,
                created_via_api_key_id=70,
                created_agent_session_id=700,
                created_on_behalf_of_id=7,
            )

    def test_a_service_account_working_for_somebody(self) -> None:
        with acting_principal.bound(acting_principal.resolve(_user(8, service=True, works_for=3), _key(80))):
            assert stamp(_user(8)) == Stamp(
                origin="agent", created_by_id=8, created_via_api_key_id=80, created_on_behalf_of_id=3
            )

    def test_an_autonomous_service_account(self) -> None:
        with acting_principal.bound(acting_principal.resolve(_user(9, service=True), _key(90))):
            assert stamp(_user(9)) == Stamp(
                origin="agent", created_by_id=9, created_via_api_key_id=90, created_autonomous=True
            )

    def test_a_principal_of_somebody_else_is_never_borrowed(self) -> None:
        with acting_principal.bound(acting_principal.resolve(_user(7), _key(70))):
            assert stamp(_user(4)) == Stamp(origin="unknown")

    def test_text_links_carry_no_creator(self) -> None:
        with acting_principal.bound(acting_principal.resolve(_user(7), _key(70))):
            assert stamp(_user(7), "text") == Stamp(origin="text")

    def test_a_model_run_started_by_a_person_and_one_by_the_scheduler(self) -> None:
        with acting_principal.for_user(5):
            assert stamp(None, "llm", "small-model") == Stamp(
                origin="llm", origin_detail="small-model", created_on_behalf_of_id=5
            )
        with acting_principal.autonomous():
            assert stamp(None, "llm", "small-model") == Stamp(
                origin="llm", origin_detail="small-model", created_autonomous=True
            )
        # No task principal at all: nothing is claimed, it reads as unknown.
        assert stamp(None, "llm") == Stamp(origin="llm")

    def test_an_import_borrows_nothing(self) -> None:
        with acting_principal.autonomous():
            assert stamp(None, "import", "bundle") == Stamp(origin="import", origin_detail="bundle")

    def test_refuses_an_unknown_origin_and_a_deliberate_act_without_actor(self) -> None:
        with pytest.raises(ValueError):
            stamp(_user(7), "guess")
        with pytest.raises(ValueError):
            stamp(None)

    def test_confirmation_stamp_records_the_key_only_for_the_actor_s_own_call(self) -> None:
        with acting_principal.signed_in(7):
            browser = confirmation_stamp(_user(7))
        assert (browser.confirmed_by_id, browser.confirmed_via_api_key_id, browser.confirmed_on_behalf_of_id) == (
            7,
            None,
            None,
        )
        assert browser.confirmed_channel_unknown is False
        # Neither signed in nor through a key: who is known, the channel is not.
        assert confirmation_stamp(_user(7)).confirmed_channel_unknown is True
        # A login token is the person, but not a browser: the channel is not known either.
        with acting_principal.signed_in(7, by_token=True):
            token = confirmation_stamp(_user(7))
            assert stamp(_user(7)) == Stamp(origin="person", created_by_id=7)
        assert (token.confirmed_by_id, token.confirmed_via_api_key_id, token.confirmed_channel_unknown) == (
            7,
            None,
            True,
        )
        with acting_principal.bound(acting_principal.resolve(_user(8, service=True, works_for=3), _key(80))):
            agent = confirmation_stamp(_user(8))
        assert (agent.confirmed_by_id, agent.confirmed_via_api_key_id, agent.confirmed_on_behalf_of_id) == (8, 80, 3)


class TestChannels:
    def test_a_browser_session_a_login_token_and_a_key(self) -> None:
        with acting_principal.signed_in(7):
            assert acting_principal.in_browser(7)
            assert not acting_principal.through_key_or_token(7)
        with acting_principal.signed_in(7, by_token=True):
            assert acting_principal.is_signed_in(7)
            assert not acting_principal.in_browser(7)
            assert acting_principal.through_key_or_token(7)
            assert not acting_principal.through_key_or_token(4)
        with acting_principal.bound(acting_principal.resolve(_user(7), _key(70))):
            assert acting_principal.through_key(7) and acting_principal.through_key_or_token(7)
            assert not acting_principal.in_browser(7)
        # Code with no request is neither.
        assert not acting_principal.through_key_or_token(7)
        assert not acting_principal.in_browser(7)

    def test_the_token_mark_is_dropped_with_its_context(self) -> None:
        token = acting_principal.start_context()
        acting_principal.sign_in(_user(7), by_token=True)
        assert acting_principal.through_key_or_token(7)
        acting_principal.end_context(token)
        assert not acting_principal.through_key_or_token(7)
        assert not acting_principal.is_signed_in(7)


class TestConfirmation:
    @pytest.mark.parametrize("origin", ["person", "agent", "text", "import", "unknown"])
    def test_explicit_origins(self, origin: str) -> None:
        assert confirmation(origin, None, None) == CONFIRMATION_EXPLICIT
        assert confirmation(origin, NOW, 5) == CONFIRMATION_EXPLICIT

    @pytest.mark.parametrize("origin", ["rule", "similarity", "llm"])
    def test_confirmable_origins(self, origin: str) -> None:
        assert confirmation(origin, None, None) == CONFIRMATION_UNCONFIRMED
        assert confirmation(origin, NOW, None) == CONFIRMATION_CONFIRMED
        # Accepted through a key, on behalf of a person or not: never "confirmed by a person".
        assert confirmation(origin, NOW, 5) == CONFIRMATION_AGENT_CONFIRMED
        # Accepted before provenance: who is known, the channel is not.
        assert confirmation(origin, NOW, None, channel_unknown=True) == "confirmed_channel_unknown"

    @pytest.mark.parametrize("origin", ["rule", "llm"])
    def test_rejected_wins(self, origin: str) -> None:
        assert confirmation(origin, None, None, rejected_at=NOW) == CONFIRMATION_REJECTED
        assert confirmation(origin, NOW, None, rejected_at=NOW) == CONFIRMATION_REJECTED


class TestActing:
    @pytest.mark.parametrize("origin", ["agent", "llm", "rule", "unknown"])
    def test_the_three_states_are_distinguishable(self, origin: str) -> None:
        assert acting(origin, 3, False) == ACTING_ON_BEHALF_OF
        assert acting(origin, None, True) == ACTING_AUTONOMOUS
        assert acting(origin, None, False) == ACTING_UNKNOWN

    @pytest.mark.parametrize("origin", ["person", "text", "similarity", "import"])
    def test_other_origins_do_not_act_for_anyone(self, origin: str) -> None:
        assert acting(origin, None, False) == ACTING_NOT_APPLICABLE


def test_the_check_names_every_origin() -> None:
    assert all(f"'{origin}'" in ORIGIN_CHECK_SQL for origin in ORIGINS)
