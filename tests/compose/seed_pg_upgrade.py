"""Seed a project and an issue for the PostgreSQL upgrade smoke test.

Run inside the api container: ``docker compose exec -T api python - < tests/compose/seed_pg_upgrade.py``.
The subject holds words that PostgreSQL 19 stems differently from 18
("organization", "evening"), so a search for them finds the issue on 19 only
after the search index was rebuilt.
"""

import asyncio

from sqlalchemy import select

from specivo.core.database import get_session_factory
from specivo.models.lookups import Tracker
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.schemas.project import ProjectCreate
from specivo.services.issue_service import IssueService
from specivo.services.project_service import ProjectService


async def main() -> None:
    async with get_session_factory()() as session:
        author = (await session.execute(select(User).order_by(User.id).limit(1))).scalar_one()
        tracker = (await session.execute(select(Tracker).order_by(Tracker.id).limit(1))).scalar_one()
        project = await ProjectService().create(
            session, ProjectCreate(name="Upgrade check", identifier="upgrade-check", key="UPG")
        )
        await IssueService().create(
            session,
            project,
            IssueCreate(
                project_key="UPG",
                tracker_id=tracker.id,
                subject="Organization chart for the evening shift",
                description="Seeded before the PostgreSQL upgrade.",
            ),
            author,
        )
        await session.commit()
    print("seeded")


asyncio.run(main())
