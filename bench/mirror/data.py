"""The data of the mirror load check: projects with a connected repository each, links, comments and a delivery log.

Projects and connections are made by the application's services, so the
settings, the memberships of ``$git`` and the secrets are what an install has;
the many rows are loaded with SQL. Half of the links, and of the delivery log,
belong to the first repository (the worst case for everything that looks at
one repository); the rest is spread over the others.
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass
from typing import Any

from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, async_sessionmaker

from bench.generate import BENCH_PASSWORD, _check_fresh, migrate_and_seed

logger = logging.getLogger("bench.mirror")

#: One repository with half of everything, and the twenty of the spread burst.
OTHERS = 20
ADMIN_LOGIN = "mload-admin"
HOST = "github.com"
#: Forge ids of the preloaded issues start here; the load run takes ids above ``NEW_IDS``.
PRELOADED_IDS = 1_000_000
NEW_IDS = 900_000_000
#: The backlog of one repository when it is full (``ISSUE_MIRROR_BACKLOG_MAX``).
BACKLOG = 1_000


@dataclass(frozen=True, slots=True)
class Repository:
    """One connected repository and its webhook secret in clear."""

    integration_id: int
    project_id: int
    project_key: str
    public_id: str
    name: str
    secret: str
    forge_id: int


_ADMIN = """
    INSERT INTO users (login, email, password_hash, display_name, language, timezone, status, is_admin,
                       email_verified_at)
    VALUES (:login, 'mload-admin@example.test', :password_hash, 'Load Admin', 'en', 'UTC', 'active', true, now())"""

#: Per repository: ``issues`` preloaded issues with a link, a source reference and, for every second one, a comment.
_ISSUES = """
    INSERT INTO issues (id, project_id, project_key, sequence_number, tracker_id, status_id, priority_id, author_id,
                        subject, description, issue_metadata, is_private, created_at, updated_at, lock_version,
                        root_id, lft, rgt, done_ratio)
    SELECT :base + g, p.id, p.key, g, :tracker, t.default_status_id, :priority, :git,
           'Mirrored issue ' || g, 'Reported on the forge. ' || repeat(md5(g::text) || ' ', 12), '{}', g % 20 = 0,
           now() - (:issues - g) * interval '5 minutes', now() - (:issues - g) * interval '5 minutes', 1,
           :base + g, 1, 2, 0
    FROM generate_series(1, :issues) g, projects p, trackers t WHERE p.id = :project AND t.id = :tracker"""
_LINKS = """
    INSERT INTO mirrored_issues (project_id, integration_id, issue_id, provider, host, external_repo_id, external_id,
                                 external_number, repo_full_name, external_url, reporter_login, external_state,
                                 provider_updated_at, applied, link_state, created_at, updated_at)
    SELECT i.project_id, :integration, i.id, 'github', :host, :forge_id, (:first_id + i.sequence_number)::text,
           i.sequence_number, :repo, 'https://' || :host || '/' || :repo || '/issues/' || i.sequence_number,
           'casey-example', 'open', i.created_at,
           jsonb_build_object('subject', md5(i.id::text) || md5('s' || i.id),
                              'description', md5('d' || i.id) || md5('e' || i.id)),
           'linked', i.created_at, i.created_at
    FROM issues i WHERE i.project_id = :project"""
_SOURCE_REFS = """
    INSERT INTO issue_source_refs (issue_id, source_system, ref, label, is_primary)
    SELECT id, 'github', :repo || '#' || sequence_number, 'GitHub ' || :repo || '#' || sequence_number, true
    FROM issues WHERE project_id = :project"""
_JOURNALS = """
    INSERT INTO journals (issue_id, project_id, user_id, notes, is_private, sequence, created_at, updated_at)
    SELECT id, project_id, :git, 'A comment of the forge ' || md5(id::text), false, 1, created_at, created_at
    FROM issues WHERE project_id = :project AND sequence_number % 2 = 0"""
_COMMENTS = """
    INSERT INTO mirrored_comments (mirrored_issue_id, supplied_under, external_id, provider_created_at, author_id,
                                   journal_id, provider_updated_at, taken)
    SELECT l.id, l.external_id, (:first_id + j.id)::text, j.created_at, '58010002', j.id, j.created_at, md5(j.notes)
    FROM journals j JOIN mirrored_issues l ON l.issue_id = j.issue_id WHERE j.project_id = :project"""
#: The delivery log: a month of done deliveries, one in fifty older, one in a hundred failed, some of them
#: deletions given up, and one in ten a push that kept its payload.
_LOG = """
    INSERT INTO repository_deliveries (integration_id, delivery_id, provider, event, status, detail, reason, payload,
                                       received_at, processed_at, attempts)
    SELECT :integration, 'log-' || g, 'github',
           CASE WHEN g % 10 = 0 THEN 'push' WHEN g % 3 = 0 THEN 'issue_comment' ELSE 'issues' END,
           CASE WHEN g % 100 = 1 THEN 'failed' WHEN g % 7 = 1 THEN 'ignored' ELSE 'processed' END,
           'Done.',
           CASE WHEN g % 100 = 1 THEN 'attempts_exhausted' WHEN g % 700 = 8 THEN 'backlog_full'
                WHEN g % 7 = 1 THEN 'action_not_mirrored' END,
           CASE WHEN g % 10 = 0 THEN jsonb_build_object('ref', 'refs/heads/main', 'commits',
                    (SELECT jsonb_agg(jsonb_build_object('id', md5(g::text || n), 'message', repeat(md5(n::text), 4)))
                     FROM generate_series(1, 8) n))
                WHEN g % 1000 = 101 THEN jsonb_build_object('action', 'deleted', 'issue',
                    jsonb_build_object('id', 500000000 + g)) END,
           at, at + interval '1 second', 1
    FROM (SELECT g, now() - CASE WHEN g % 50 = 0 THEN interval '31 days'
                                 ELSE (g::float / :rows) * interval '29 days' END AS at
          FROM generate_series(1, :rows) g) d"""

#: A full backlog: new issues of the repository that wait for the hourly window, and are due.
#: A minute ago, because the database and this process may not have the same clock.
BACKLOG_ROWS = """
    INSERT INTO repository_deliveries (integration_id, delivery_id, provider, event, status, detail, reason, payload,
                                       received_at, attempts, next_attempt_at)
    SELECT :integration, :label || g, 'github', 'issues', 'accepted', 'The hourly limit is reached.', 'hourly_limit',
           jsonb_set(jsonb_set(:payload, '{issue,id}', to_jsonb(:first_id + g)),
                     '{issue,number}', to_jsonb(:first_number + g)),
           now(), 0, now() - interval '1 minute'
    FROM generate_series(1, :rows) g"""


async def is_filled(engine: AsyncEngine, *, links: int, deliveries: int, untouched: bool) -> bool:
    """Whether the database holds this module's data, of that size; False when it is empty.

    Anything else is refused: another dataset (the run writes new webhook secrets), other sizes, and,
    with *untouched*, data a load run has already changed.
    """
    async with engine.connect() as conn:
        if await conn.scalar(text("SELECT to_regclass('public.repository_integrations')")) is None:
            return False
        found = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM repository_integrations) AS repositories,"
                    " (SELECT count(*) FROM repository_integrations WHERE repo_full_name NOT LIKE 'acme/widgets-%')"
                    " AS foreign_ones,"
                    " (SELECT count(*) FROM users WHERE login = :admin) AS admins,"
                    " (SELECT count(*) FROM issue_source_refs WHERE ref ~ '^acme/widgets-[0-9]+#[0-9]{1,7}$') AS links,"
                    " (SELECT count(*) FROM repository_deliveries WHERE delivery_id LIKE 'log-%') AS deliveries,"
                    " (SELECT count(*) FROM repository_deliveries WHERE delivery_id LIKE 'load-%') AS sent"
                ),
                {"admin": ADMIN_LOGIN},
            )
        ).one()
    if not found.repositories:
        return False
    if found.foreign_ones or not found.admins:
        raise SystemExit("the bench database holds other data: run `make bench-down` first")
    if (found.links, found.deliveries) != (_total(links), _total(deliveries)):
        raise SystemExit(
            f"the bench database holds {found.links} links and {found.deliveries} deliveries, not"
            f" {_total(links)} and {_total(deliveries)}: run `make bench-down` first"
        )
    if untouched and found.sent:
        raise SystemExit("a load run has changed this data: run `make bench-down` first, or use --plans-only")
    return True


def _total(rows: int) -> int:
    """How many of *rows* are loaded: half to the first repository, the rest in equal parts."""
    return rows // 2 + rows // 2 // OTHERS * OTHERS


async def generate(engine: AsyncEngine, *, links: int, deliveries: int) -> None:
    """Migrate, seed and fill the empty bench database; the first repository gets half of everything."""
    async with engine.connect() as conn:
        await _check_fresh(conn)
    migrate_and_seed()
    await _connect_repositories(engine)
    repositories = await load_repositories(engine)
    shares = [(repositories[0], links // 2, deliveries // 2)]
    shares += [(r, links // 2 // OTHERS, deliveries // 2 // OTHERS) for r in repositories[1:]]
    async with engine.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
        base = 0
        for repository, issues, rows in shares:
            await _load(conn, repository, base=base, issues=issues, rows=rows)
            logger.info("%s: %d links, %d log rows", repository.name, issues, rows)
            base += issues
        await conn.exec_driver_sql(
            "SELECT setval(pg_get_serial_sequence('issues', 'id'), (SELECT max(id) FROM issues))"
        )
        await conn.exec_driver_sql(
            "UPDATE projects p SET issue_sequence = (SELECT coalesce(max(sequence_number), 0) FROM issues i"
            " WHERE i.project_id = p.id)"
        )
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        await conn.exec_driver_sql("VACUUM (ANALYZE)")


async def load_repositories(engine: AsyncEngine) -> list[Repository]:
    """The connected repositories, the large one first, each with a new secret.

    The bench takes a new ``SECRET_KEY`` per run, so the stored secrets of an
    earlier run cannot be read any more.
    """
    from specivo.core import secret_box
    from specivo.services.repository_service import REPO_INTEGRATION_SECRET_PURPOSE

    found: list[Repository] = []
    async with engine.begin() as conn:
        rows = await conn.execute(
            text(
                "SELECT i.id, i.project_id, p.key, i.public_id, i.repo_full_name, i.external_repo_id"
                " FROM repository_integrations i JOIN projects p ON p.id = i.project_id ORDER BY i.id"
            )
        )
        for row in rows.all():
            secret = secrets.token_hex(32)
            await conn.execute(
                text("UPDATE repository_integrations SET secret_encrypted = :secret WHERE id = :id"),
                {"secret": secret_box.encrypt(secret, REPO_INTEGRATION_SECRET_PURPOSE), "id": row.id},
            )
            found.append(
                Repository(
                    row.id,
                    row.project_id,
                    row.key,
                    str(row.public_id),
                    row.repo_full_name,
                    secret,
                    int(row.external_repo_id),
                )
            )
    return found


async def _connect_repositories(engine: AsyncEngine) -> None:
    """Make the administrator, and per repository a public project with mirroring on."""
    from specivo.models.user import User
    from specivo.schemas.project import ProjectCreate
    from specivo.schemas.repository import RepositoryIntegrationCreate
    from specivo.services.auth_utils import hash_password
    from specivo.services.project_service import ProjectService
    from specivo.services.repository_service import RepositoryIntegrationService

    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        await session.execute(text(_ADMIN), {"login": ADMIN_LOGIN, "password_hash": hash_password(BENCH_PASSWORD)})
        admin_id = await session.scalar(text("SELECT id FROM users WHERE login = :l"), {"l": ADMIN_LOGIN})
        admin = await session.get_one(User, admin_id)
        tracker_id = await session.scalar(text("SELECT min(id) FROM trackers WHERE default_status_id IS NOT NULL"))
        for n in range(OTHERS + 1):
            project = await ProjectService().create(
                session,
                ProjectCreate(name=f"Load {n}", identifier=f"load-{n}", key=f"LOAD{n}", is_public=True),
            )
            name = f"acme/widgets-{n}"
            body: dict[str, Any] = {
                "provider": "github",
                "repo_full_name": name,
                "repo_url": f"https://{HOST}/{name}",
                "settings": {
                    "issue_mirror": {"enabled": True, "tracker_id": tracker_id, "notify_user_ids": [admin_id]}
                },
            }
            data = RepositoryIntegrationCreate.model_validate(body)
            integration, _secret = await RepositoryIntegrationService().create(session, project.id, data, admin)
            integration.external_repo_id = str(7_000 + n)
            integration.external_repo_private = False
        await session.commit()


async def _load(conn: AsyncConnection, repository: Repository, *, base: int, issues: int, rows: int) -> None:
    lookups = (
        await conn.execute(
            text(
                "SELECT (SELECT min(id) FROM trackers WHERE default_status_id IS NOT NULL) AS tracker,"
                " (SELECT min(id) FROM issue_priorities) AS priority,"
                " (SELECT id FROM users WHERE login = '$git') AS git"
            )
        )
    ).one()
    params: dict[str, Any] = {
        "base": base,
        "issues": issues,
        "rows": rows,
        "project": repository.project_id,
        "integration": repository.integration_id,
        "host": HOST,
        "forge_id": str(repository.forge_id),
        "first_id": PRELOADED_IDS + base,
        "repo": repository.name,
        "tracker": lookups.tracker,
        "priority": lookups.priority,
        "git": lookups.git,
    }
    for sql in (_ISSUES, _LINKS, _SOURCE_REFS, _JOURNALS, _COMMENTS, _LOG):
        await conn.execute(typed(sql), params)


#: The SQL types of the parameters above, which PostgreSQL cannot tell where they stand.
_TYPES = {
    "base": "bigint", "first_id": "bigint", "first_number": "int", "issues": "int", "rows": "int", "project": "int",
    "integration": "int", "tracker": "int", "priority": "int", "git": "int", "host": "text", "forge_id": "text",
    "repo": "text", "label": "text", "payload": "jsonb",
}  # fmt: skip


def typed(sql: str) -> TextClause:
    """*sql* with a cast around each of its parameters."""
    return text(re.sub(r"(?<!:):([a-z_]+)", lambda m: f"CAST(:{m[1]} AS {_TYPES[m[1]]})", sql))
