"""One rule for long-lived credentials: ``account_status.may_use_api_key``.

The API key check (``require_api_key_account``) and the calendar feed lookup
(``calendar_feed_service.owner_may_use``) must give the same answer for every
account state, so the two can never drift apart.
"""

from __future__ import annotations

import pytest

from specivo.core.account_status import may_use_api_key, require_api_key_account
from specivo.core.exceptions import AppError
from specivo.models.user import User
from specivo.services.calendar_feed_service import owner_may_use
from tests.factories.user import UserFactory

CASES = [
    ("rule_active", "active", True),
    ("rule_locked", "locked", True),
    ("rule_pending", "pending_verification", True),
    ("rule_deactivated", "deactivated", False),
    ("$rule_system", "active", False),
]


def _require_allows(user: User) -> bool:
    try:
        require_api_key_account(user)
    except AppError as exc:
        assert exc.status_code == 401
        assert exc.code == "api_key_invalid"
        return False
    return True


@pytest.mark.parametrize(("login", "status", "allowed"), CASES)
def test_the_key_check_and_the_feed_lookup_give_the_same_answer(login: str, status: str, allowed: bool) -> None:
    user = UserFactory.build(login=login, status=status)
    assert may_use_api_key(user) is allowed
    assert _require_allows(user) is allowed
    assert owner_may_use(user) is allowed


def test_the_anonymous_user_may_not_use_credentials() -> None:
    user = UserFactory.build(login="rule_anonymous", status="active", is_anonymous=True)
    assert may_use_api_key(user) is False
    assert owner_may_use(user) is False
    assert _require_allows(user) is False
