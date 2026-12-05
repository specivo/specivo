"""factory_boy factory and helper for decisions of the decision log.

A decision built here bypasses ``DecisionService.create``: :func:`add_decision`
advances the project's ``decision_sequence`` the way the service does, so a
later create through the service gets the next free number.

Usage::

    decision = await add_decision(db, project=project, author=author, title="Use PostgreSQL")
"""

from __future__ import annotations

from typing import Any

import factory
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.project import Project
from specivo.models.user import User


class DecisionFactory(factory.Factory):
    class Meta:
        model = Decision

    project_id = 1
    number = factory.Sequence(lambda n: n + 1)
    title = factory.Sequence(lambda n: f"Decision {n}")
    statement = "We keep one shared database server."
    rationale = None
    status = "accepted"
    decided_on = None
    needs_implementation = True
    author_id = None


async def add_decision(session: AsyncSession, *, project: Project, author: User, **fields: Any) -> Decision:
    """A decision numbered next in *project* (the project's counter advances), flushed."""
    number = await session.scalar(
        update(Project)
        .where(Project.id == project.id)
        .values(decision_sequence=Project.decision_sequence + 1)
        .returning(Project.decision_sequence)
    )
    decision: Decision = DecisionFactory.build(project_id=project.id, number=number, author_id=author.id, **fields)
    session.add(decision)
    await session.flush()
    return decision
