"""Shared set-up of the incoming mail page tests: log rows, users, a project with a mailed comment."""

from __future__ import annotations

import hashlib
import itertools
import os
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.inbound_mail import storage
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

_counter = itertools.count(1)


async def log_row(
    db: AsyncSession, *, raw: bytes | None = None, received_at: datetime | None = None, **values: Any
) -> InboundMessage:
    """A committed message row (processed unless *values* say otherwise); with *raw* the file is stored."""
    n = next(_counter)
    digest = hashlib.sha256(f"pages-{n}-{os.getpid()}-{utcnow().isoformat()}".encode()).hexdigest()
    path, size, sha = None, 0, digest
    if raw is not None:
        sha = hashlib.sha256(raw).hexdigest()
        storage.write_raw(raw, sha)
        path, size = storage.file_name(sha), len(raw)
    row = InboundMessage(
        received_at=received_at or utcnow(),
        message_id_hash=digest,
        raw_sha256=sha,
        raw_size=size,
        raw_path=path,
        **{"status": "processed", "processed_at": utcnow(), **values},
    )
    db.add(row)
    await db.commit()
    return row


async def person(db: AsyncSession, **fields: Any) -> User:
    """An active person (not an administrator unless *fields* say so)."""
    user = UserFactory.build(status="active", **fields)
    db.add(user)
    await db.flush()
    return user


async def project_with_comments(db: AsyncSession, author: User, readers: list[User]) -> tuple[Issue, Journal, Journal]:
    """A private project whose issue has a comment by *author* that came by mail, and one from the web."""
    project = ProjectFactory.build(is_public=False)
    status = StatusFactory.build(name=f"Open {project.key}")
    priority = PriorityFactory.build(name=f"Normal {project.key}")
    role = Role(name=f"Viewers {project.key}", permissions=["view_issues"], issues_visibility="all")
    db.add_all([project, status, priority, role])
    await db.flush()
    tracker = TrackerFactory.build(name=f"Task {project.key}", default_status_id=status.id)
    db.add_all([tracker, EnabledModule(project_id=project.id, name="issue_tracking")])
    await db.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        author_id=author.id,
        status_id=status.id,
        priority_id=priority.id,
        tracker_id=tracker.id,
        subject="Login page times out",
    )
    db.add(issue)
    await db.flush()
    mailed = Journal(
        issue_id=issue.id,
        project_id=project.id,
        user_id=author.id,
        notes="Confirmed on the staging site.",
        sequence=1,
        source="email",
    )
    typed = Journal(
        issue_id=issue.id, project_id=project.id, user_id=author.id, notes="Deployed the fix.", sequence=2, source="web"
    )
    db.add_all([mailed, typed])
    for user in {u.id: u for u in [author, *readers]}.values():
        member = Member(project_id=project.id, user_id=user.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    return issue, mailed, typed
