"""Migration 0230 clears rows purged before it with the same SQL the purge uses from now on."""

from pathlib import Path
from runpy import run_path

from specivo.services.inbound_mail import retention

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0230_inbound_mail_admin.py"


def test_the_migration_and_the_purge_clear_the_same_way() -> None:
    migration = run_path(str(_MIGRATION))

    assert migration["_AUTH_VERDICTS"] == retention.AUTH_VERDICTS_SQL
    assert migration["_DETAILS_WITHOUT_FILENAMES"] == retention.DETAILS_WITHOUT_FILENAMES_SQL
    cleared = {key for key, value in retention.raw_purged_values().items() if value is None or value == []}
    assert cleared == {"raw_path", "message_id", "subject", "from_name", "from_address", "envelope_from", "envelope_to"}
    for column in cleared - {"raw_path"}:
        assert f"{column} = " in migration["_CLEAR_PURGED_ROWS"]
