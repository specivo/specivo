"""Check migration 0233 (account email domains in A-labels) on data, inside the test's transaction."""

from __future__ import annotations

import logging
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories.user import UserFactory

pytestmark = pytest.mark.integration

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0233_email_domain_a_labels.py"

#: login -> (stored before, expected after)
_ROWS = {
    "mig0261u": ("Mig0261.U@Bücher.example", "Mig0261.U@xn--bcher-kva.example"),
    "mig0261case": ("mig0261-case@Example.COM", "mig0261-case@example.com"),
    # Spellings IDNA would map onto another address are left as they are.
    "mig0261dot": ("mig0261-dot@example.com.", "mig0261-dot@example.com."),
    "mig0261wide": ("mig0261-wide@\uff45xample.com", "mig0261-wide@\uff45xample.com"),
    "mig0261plain": ("mig0261-plain@example.com", "mig0261-plain@example.com"),
    # Two accounts, one mailbox: the A-label one stays, the U-label one is left unchanged.
    "mig0261pairA": ("mig0261-pair@xn--bcher-kva.example", "mig0261-pair@xn--bcher-kva.example"),
    "mig0261pairU": ("mig0261-pair@bücher.example", "mig0261-pair@bücher.example"),
    # A domain IDNA cannot encode is left as it is.
    "mig0261bad": ("mig0261-bad@☃.example", "mig0261-bad@☃.example"),
    # The local part is never touched.
    "mig0261local": ("Mig0261-Kate@bücher.example", "Mig0261-Kate@xn--bcher-kva.example"),
}


def _emails(connection: Connection) -> dict[str, str]:
    rows = connection.execute(text("SELECT login, email FROM users WHERE login = ANY(:l)"), {"l": list(_ROWS)})
    return dict(rows.tuples().all())


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    assert migration["revision"] == "0233"
    assert migration["down_revision"] == "0232"
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        after = _emails(connection)
        assert after == {login: expected for login, (_before, expected) in _ROWS.items()}
        # Idempotent: a second run changes nothing.
        migration["upgrade"]()
        assert _emails(connection) == after
        migration["downgrade"]()
        assert _emails(connection) == after


async def test_upgrade_rewrites_domains_and_reports_collisions(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    users = {login: UserFactory.build(login=login, email=before) for login, (before, _after) in _ROWS.items()}
    db_session.add_all(users.values())
    await db_session.flush()
    connection = await db_session.connection()

    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        await connection.run_sync(_exercise)

    messages = [r.getMessage() for r in caplog.records if r.name == "alembic.runtime.migration"]
    collisions = [m for m in messages if "same mailbox" in m]
    pair_u, pair_a = users["mig0261pairU"].id, users["mig0261pairA"].id
    assert collisions and all(f"user {pair_u} and user {pair_a}" in message for message in collisions)
    for login in ("mig0261bad", "mig0261dot", "mig0261wide"):
        assert any(f"user {users[login].id} has a domain" in m for m in messages)
    # Ids only: no address reaches the log.
    assert not [m for m in messages if "mig0261" in m.lower() or "@" in m]


async def test_upgrade_reads_in_batches(db_session: AsyncSession) -> None:
    """Rows past the first batch are rewritten too."""
    users = [UserFactory.build(login=f"mig0261b{n}", email=f"mig0261-b{n}@Bücher.example") for n in range(5)]
    db_session.add_all(users)
    await db_session.flush()
    connection = await db_session.connection()

    def run(sync: Connection) -> list[str]:
        migration = run_path(str(_MIGRATION))
        migration["upgrade"].__globals__["_BATCH"] = 2
        with Operations.context(MigrationContext.configure(sync)):
            migration["upgrade"]()
        ids = [u.id for u in users]
        return list(sync.execute(text("SELECT email FROM users WHERE id = ANY(:i) ORDER BY id"), {"i": ids}).scalars())

    emails = await connection.run_sync(run)
    assert emails == [f"mig0261-b{n}@xn--bcher-kva.example" for n in range(5)]
