"""The migration for copied comments upgrades and undoes cleanly on real rows.

Runs inside the test's transaction on the real schema (already at head): a
downgrade, then an upgrade again; the rollback undoes both.
"""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, select, text

from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredComment
from specivo.models.journal import Journal
from tests.fixtures.forge_hooks import comment_payload, issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import connect, deliver, post_issue

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0241_mirrored_comments.py"

_INDEX = "SELECT to_regclass('public.ix_repository_deliveries_deletions')"

mirror = support.mirror
queued = support.queued


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert connection.scalar(text("SELECT to_regclass('public.mirrored_comments')")) is None
        assert connection.scalar(text(_INDEX)) is None
        assert connection.scalar(text("SELECT count(*) FROM journals WHERE source = 'forge'")) == 0
        assert connection.scalar(text("SELECT count(*) FROM journals WHERE notes LIKE '%Firefox%'")) == 1
        waiting = connection.execute(
            text("SELECT status, payload FROM repository_deliveries WHERE delivery_id = 'ghm-waits'")
        ).one()
        assert tuple(waiting) == ("ignored", None)
        assert connection.scalar(text("SELECT count(*) FROM repository_integrations")) == 1
        assert (
            connection.scalar(text("SELECT settings #> '{issue_mirror,comments}' FROM repository_integrations")) is None
        )
        assert (
            connection.scalar(text("SELECT settings #> '{issue_mirror,enabled}' FROM repository_integrations")) is True
        )
        migration["upgrade"]()
    assert connection.scalar(text(_INDEX)) is not None
    connection.execute(text("UPDATE journals SET source = 'forge' WHERE notes LIKE '%Firefox%'"))
    assert connection.scalar(text("SELECT count(*) FROM mirrored_comments")) == 0


async def test_mirrored_comments_upgrade_and_downgrade(client, db_session, mirror, queued):
    integration = await connect(client, db_session, mirror)
    await deliver(client, db_session, mirror, integration, issues_payload(), queued)
    await deliver(client, db_session, mirror, integration, comment_payload(), queued)
    resp = await post_issue(
        client, mirror, integration, comment_payload(comment_id=12), delivery="ghm-waits", event="issue_comment"
    )
    assert resp.status_code == 202
    connection = await db_session.connection()
    await connection.run_sync(_exercise)


async def test_a_copy_goes_with_its_issue(client, db_session, mirror, queued):
    integration = await connect(client, db_session, mirror)
    await deliver(client, db_session, mirror, integration, issues_payload(), queued)
    await deliver(client, db_session, mirror, integration, comment_payload(), queued)
    issue = await db_session.scalar(select(Issue).where(Issue.project_id == mirror.project.id))
    await db_session.delete(issue)
    await db_session.commit()
    assert list(await db_session.scalars(select(MirroredComment.id))) == []
    assert list(await db_session.scalars(select(Journal.id).where(Journal.source == "forge"))) == []
