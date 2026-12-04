"""The own-issue rule (``specivo.services.issue_ownership``) in its Python, SQLAlchemy and raw SQL forms."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from specivo.services import issue_ownership

pytestmark = pytest.mark.unit

ME = 7
OTHER = 8
PERSON = 20
NEXT_PERSON = 21


def _user(*, agent: bool = False, works_for: int | None = None, anonymous: bool = False) -> SimpleNamespace:
    return SimpleNamespace(id=ME, is_anonymous=anonymous, is_service_account=agent, works_for_id=works_for)


@pytest.mark.parametrize(
    ("user", "author_id", "assigned_to_id", "on_behalf_of_id", "expected"),
    [
        # A person: authorship always counts, and what an agent created for them.
        (_user(), ME, None, None, True),
        (_user(), ME, None, OTHER, True),
        (_user(), OTHER, None, ME, True),
        (_user(), OTHER, ME, None, True),
        (_user(), OTHER, None, None, False),
        # An agent working for PERSON: its authorship only for PERSON.
        (_user(agent=True, works_for=PERSON), ME, None, PERSON, True),
        (_user(agent=True, works_for=NEXT_PERSON), ME, None, PERSON, False),
        (_user(agent=True, works_for=PERSON), ME, None, None, False),
        (_user(agent=True, works_for=NEXT_PERSON), ME, ME, PERSON, True),  # assigned to it
        # An autonomous agent: what it created for nobody.
        (_user(agent=True), ME, None, None, True),
        (_user(agent=True), ME, None, PERSON, False),
        # The anonymous user owns nothing.
        (_user(anonymous=True), ME, ME, ME, False),
    ],
)
def test_owns(user, author_id, assigned_to_id, on_behalf_of_id, expected):
    fields = {"author_id": author_id, "assigned_to_id": assigned_to_id, "on_behalf_of_id": on_behalf_of_id}
    assert issue_ownership.owns(user, **fields) is expected


def test_created_leaves_out_the_assignee():
    assert issue_ownership.created(_user(), author_id=OTHER, on_behalf_of_id=None) is False
    assert issue_ownership.created(_user(), author_id=OTHER, on_behalf_of_id=ME) is True


def _sql(user: SimpleNamespace) -> str:
    clause = issue_ownership.own_clause(user)  # type: ignore[arg-type]
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_own_clause_of_a_person_counts_authorship_alone():
    sql = _sql(_user())
    assert "issues.author_id = 7" in sql and "on_behalf_of_id = 7" in sql and "assigned_to_id = 7" in sql
    assert "IS NULL" not in sql and str(PERSON) not in sql


def test_own_clause_of_an_agent_ties_authorship_to_its_person():
    assert "issues.author_id = 7 AND issues.on_behalf_of_id = 20" in _sql(_user(agent=True, works_for=PERSON))
    assert "issues.author_id = 7 AND issues.on_behalf_of_id IS NULL" in _sql(_user(agent=True))


def test_own_clause_of_the_anonymous_user_is_false():
    assert _sql(_user(anonymous=True)) == "false"


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        (_user(), {"own_any_authorship": True, "own_authored_for": None}),
        (_user(agent=True, works_for=PERSON), {"own_any_authorship": False, "own_authored_for": PERSON}),
        (_user(agent=True), {"own_any_authorship": False, "own_authored_for": None}),
    ],
)
def test_own_sql_params(user, expected):
    assert issue_ownership.own_sql_params(user) == expected
    sql = issue_ownership.own_sql("i")
    assert ":own_any_authorship" in sql and ":own_authored_for" in sql and "i.on_behalf_of_id" in sql
