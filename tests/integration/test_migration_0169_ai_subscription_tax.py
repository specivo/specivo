"""Tax columns are optional and the downgrade preserves the gross subscription and account."""

from decimal import Decimal

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from tests.integration.test_migration_0062_ai_subscriptions import _alembic, _execute

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


async def test_tax_migration_preserves_existing_data_in_both_directions():
    upgrade = ScriptDirectory.from_config(Config("alembic.ini")).get_revision("0169")
    assert upgrade is not None and isinstance(upgrade.down_revision, str)
    predecessor = upgrade.down_revision
    account_id = subscription_id = None
    try:
        _alembic("downgrade", predecessor)
        [(account_id,)] = await _execute("""
            INSERT INTO ai_billing_accounts (slug, name, kind, payer)
            VALUES ('tax-migration-plan', 'Tax migration plan', 'subscription', 'employer')
            RETURNING id
        """)
        [(subscription_id,)] = await _execute(
            """
            INSERT INTO ai_subscriptions
                (provider, plan_key, plan_name, seat_count, amount, currency_code, billing_period, starts_on,
                 billing_account_id)
            VALUES ('testlab', 'custom', 'Tax migration plan', 2, 112, 'USD', 'month', '2026-01-01', :account)
            RETURNING id
        """,
            account=account_id,
        )
        _alembic("upgrade", "head")
        assert await _execute("SELECT amount, tax_amount FROM ai_subscriptions WHERE id = :id", id=subscription_id) == [
            (Decimal(112), None)
        ]
        assert await _execute(
            "SELECT tax_recoverable_share FROM ai_billing_accounts WHERE id = :id", id=account_id
        ) == [(None,)]

        await _execute("UPDATE ai_subscriptions SET tax_amount = 12 WHERE id = :id", id=subscription_id)
        await _execute("UPDATE ai_billing_accounts SET tax_recoverable_share = .5 WHERE id = :id", id=account_id)
        _alembic("downgrade", predecessor)
        assert await _execute(
            "SELECT amount, billing_account_id FROM ai_subscriptions WHERE id = :id", id=subscription_id
        ) == [(Decimal(112), account_id)]
    finally:
        _alembic("upgrade", "head")
        if subscription_id is not None:
            await _execute("DELETE FROM ai_subscriptions WHERE id = :id", id=subscription_id)
        if account_id is not None:
            await _execute("DELETE FROM ai_billing_accounts WHERE id = :id", id=account_id)
