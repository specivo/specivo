"""The plans of the mirror's statements on the large tables.

Each step runs a real code path (a delivery processed, the sweeper, the
settings page, a rename) and captures its statements. Every distinct
statement that names a table of the mirror is then explained with ``ANALYZE``
in a transaction that is rolled back, and checked: no sequential scan on
those tables, and how many rows of them it looked at.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from bench.capture import Statement, StatementCapture
from bench.mirror import forge
from bench.mirror.data import ADMIN_LOGIN, NEW_IDS, PRELOADED_IDS, Repository

TABLES = ("mirrored_issues", "mirrored_comments", "repository_deliveries")
_NAMED = re.compile(r"\b(" + "|".join(TABLES) + r")\b")
#: A statement that wants this share of a table may read all of it: no index makes that cheaper.
BULK = 0.2
_FORGE_IDS = NEW_IDS * 3


@dataclass(slots=True)
class Plan:
    """What one statement did, as its plan says."""

    step: str
    sql: str
    ms: float
    #: Tables read from end to end for a few of their rows, and those read so for a large part of them.
    seq_scans: list[str] = field(default_factory=list)
    bulk_scans: list[str] = field(default_factory=list)
    rows_read: int = 0
    scans: list[str] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__slots__}


def read_plan(plan: Plan, node: dict[str, Any]) -> None:
    """Add what *node* and the nodes below it did with the mirror's tables."""
    kind, table = node["Node Type"], node.get("Relation Name")
    loops = node.get("Actual Loops", 1)
    if table in TABLES and "Scan" in kind:
        filtered = node.get("Rows Removed by Filter", 0) + node.get("Rows Removed by Index Recheck", 0)
        rows = round((node.get("Actual Rows", 0) + filtered) * loops)
        plan.rows_read += rows
        if kind.endswith("Seq Scan") and loops:
            wanted = node.get("Actual Rows", 0) * loops
            (plan.bulk_scans if wanted >= rows * BULK else plan.seq_scans).append(table)
        plan.scans.append(f"{kind} {node.get('Index Name') or table}: {rows}")
    elif kind == "Bitmap Index Scan":
        plan.scans.append(f"{kind} {node['Index Name']}")
    for child in node.get("Plans", []):
        read_plan(plan, child)


async def explain(engine: AsyncEngine, step: str, statement: Statement) -> Plan:
    plan = Plan(step, " ".join(statement.sql.split()), round(statement.ms, 1))
    # A plain INSERT reads nothing, and run again it would only hit its own unique key.
    plain_insert = statement.sql.lstrip().startswith("INSERT") and "SELECT" not in statement.sql
    options = "FORMAT JSON" if plain_insert else "ANALYZE, BUFFERS, FORMAT JSON"
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            rows = await conn.exec_driver_sql(f"EXPLAIN ({options}) {statement.sql}", statement.parameters)
            found = rows.scalar_one()
            root = (json.loads(found) if isinstance(found, str) else found)[0]
            read_plan(plan, root["Plan"])
            plan.ms = max(plan.ms, round(root.get("Execution Time", 0), 1))
        except Exception as exc:  # noqa: BLE001 - a plan that cannot be taken is reported, not fatal
            plan.error = f"{type(exc).__name__}: {str(exc).splitlines()[0][:300]}"
        finally:
            await transaction.rollback()
    return plan


@contextmanager
def hourly_limit(issues: int) -> Iterator[None]:
    """Let a repository mirror *issues* an hour in this process."""
    from specivo.core.config import get_settings

    settings = get_settings()
    before = settings.issue_mirror_issues_per_hour
    settings.issue_mirror_issues_per_hour = issues
    try:
        yield
    finally:
        settings.issue_mirror_issues_per_hour = before


class Steps:
    """The code paths, each run once in a session of its own."""

    def __init__(self, engine: AsyncEngine, repositories: list[Repository], run: int) -> None:
        self.engine = engine
        self.big, self.other = repositories[0], repositories[1]
        self.base = _FORGE_IDS + run * 100
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def _process(self, payload: dict[str, Any], event: str = "issues") -> None:
        """Record *payload* as the hook endpoint does, and process it as the worker does."""
        from specivo.models.repository import RepositoryIntegration
        from specivo.services.repository_delivery_intake import record_delivery
        from specivo.services.repository_hooks import process_delivery

        self.sent = getattr(self, "sent", 0) + 1
        async with self.sessions() as session:
            integration = await session.get_one(RepositoryIntegration, self.big.integration_id)
            row_id = await record_delivery(
                session, integration, delivery_id=f"plan-{self.base}-{self.sent}", event=event, status="accepted",
                payload=payload,
            )  # fmt: skip
            await session.commit()
            if row_id is None:
                raise RuntimeError("the delivery was not recorded")
            result = await process_delivery(session, row_id, 0)
            await session.commit()
            self.outcome = f"{result.status}: {result.detail}" if result is not None else "nothing done"

    def _issue(self, offset: int, action: str = "opened", **issue: Any) -> dict[str, Any]:
        return forge.issue_payload(self.big, self.base + offset, 30_000_000 + offset, action=action, **issue)

    def _old(self, number: int, action: str, **issue: Any) -> dict[str, Any]:
        """A payload about the preloaded issue *number* of the big repository."""
        return forge.issue_payload(self.big, PRELOADED_IDS + number, number, action=action, **issue)

    def deliveries(self) -> dict[str, Callable[[], Awaitable[None]]]:
        def send(payload: dict[str, Any], event: str = "issues") -> Callable[[], Awaitable[None]]:
            return lambda: self._process(payload, event)

        def comment(action: str) -> Callable[[], Awaitable[None]]:
            payload = forge.comment_payload(self.big, self.base + 1, 30_000_001, self.base + 50, action=action)
            return send(payload, "issue_comment")

        unknown = forge.comment_payload(self.big, self.base + 9, 30_000_009, self.base + 51, action="created")
        return {
            "new issue": send(self._issue(1)),
            "issue opened again": send(self._issue(1)),
            "issue edited": send(self._issue(1, "edited", title="Another title")),
            "issue closed": send(self._issue(1, "closed", state="closed", state_reason="completed")),
            "new comment": comment("created"),
            "comment edited": comment("edited"),
            "comment deleted": comment("deleted"),
            "comment on an unknown issue": send(unknown, "issue_comment"),
            "edit of a preloaded issue": send(self._old(400, "edited", title="Another title")),
            "edit of an unknown issue": send(self._issue(3, "edited", created_at="2020-01-01T00:00:00Z")),
            "issue deleted": send(self._old(401, "deleted")),
            "unknown issue deleted": send(self._issue(5, "deleted")),
        }

    async def over_the_limit(self) -> None:
        with hourly_limit(1):
            await self._process(self._issue(6))
            await self._process(self._issue(7))

    async def sweep(self) -> None:
        from specivo.services.repository_delivery_retry import claim_due

        async with self.sessions() as session:
            await claim_due(session)

    async def purge(self) -> None:
        from specivo.services.repository_hooks import purge_old_deliveries

        async with self.sessions() as session:
            await purge_old_deliveries(session)

    async def _with_admin(self, work: Callable[[AsyncSession, Any, Any], Awaitable[None]]) -> None:
        from specivo.models.repository import RepositoryIntegration
        from specivo.models.user import User

        async with self.sessions() as session:
            admin_id = await session.scalar(text("SELECT id FROM users WHERE login = :l"), {"l": ADMIN_LOGIN})
            admin = await session.get_one(User, admin_id)
            integration = await session.get_one(RepositoryIntegration, self.big.integration_id)
            await work(session, admin, integration)

    async def settings_page(self) -> None:
        async def work(session: AsyncSession, admin: Any, integration: Any) -> None:
            from specivo.services.issue_mirror.status import mirror_status_for
            from specivo.services.repository_service import RepositoryIntegrationService

            await mirror_status_for(session, [integration.id], admin)
            await RepositoryIntegrationService().list_deliveries(session, integration, offset=0, limit=25)

        await self._with_admin(work)

    async def try_rules(self) -> None:
        async def work(session: AsyncSession, admin: Any, integration: Any) -> None:
            from specivo.models.project import Project
            from specivo.schemas.repository import IssueMirrorTryIn
            from specivo.services.issue_mirror.trial import try_rules

            project = await session.get_one(Project, integration.project_id)
            await try_rules(session, integration, project, IssueMirrorTryIn(number=402), admin)

        await self._with_admin(work)

    async def issue_pages(self) -> None:
        from specivo.models.issue import Issue
        from specivo.services.issue_mirror.links import mirror_link_for_issue, mirror_links_for_issues

        async with self.sessions() as session:
            ids = list(await session.scalars(text("SELECT id FROM issues ORDER BY id LIMIT 100")))
            await mirror_link_for_issue(session, await session.get_one(Issue, ids[0]))
            await mirror_links_for_issues(session, ids)

    async def mirroring_off(self, repository: Repository) -> None:
        """What saving with mirroring off runs, and a new address of the repository; both rolled back."""
        from specivo.models.repository import MIRROR_EVENTS, RepositoryIntegration
        from specivo.services.issue_mirror.deletions import forget_given_up
        from specivo.services.issue_mirror.settings import restart
        from specivo.services.repository_delivery_retry import drop_waiting

        async with self.sessions() as session:
            integration = await session.get_one(RepositoryIntegration, repository.integration_id)
            await drop_waiting(session, integration.id, "Off.", "mirroring_off", events=MIRROR_EVENTS)
            await forget_given_up(session, integration.id)
            await restart(session, integration)
            await session.rollback()

    async def rename(self) -> None:
        """The small repository is renamed on the forge; rolled back."""
        from specivo.models.repository import RepositoryIntegration
        from specivo.services.issue_mirror.rename import _rename_links

        async with self.sessions() as session:
            integration = await session.get_one(RepositoryIntegration, self.other.integration_id)
            old = integration.current_repo_name
            integration.reported_repo_name = "acme/renamed-widgets"
            await session.flush()
            await _rename_links(session, integration, old, private=False)
            await session.rollback()

    def all(self) -> dict[str, Callable[[], Awaitable[None]]]:
        return {
            **self.deliveries(),
            "over the hourly limit": self.over_the_limit,
            "sweep": self.sweep,
            "retention": self.purge,
            "settings page and delivery log": self.settings_page,
            "try with an issue": self.try_rules,
            "issue page and list": self.issue_pages,
            "mirroring off, new address (small repository)": lambda: self.mirroring_off(self.other),
            "mirroring off, new address (large repository)": lambda: self.mirroring_off(self.big),
            "repository renamed": self.rename,
        }


async def run(engine: AsyncEngine, repositories: list[Repository], number: int) -> dict[str, Any]:
    """Every step's statements on the mirror's tables, explained; how many queries each step took."""
    steps = Steps(engine, repositories, number)
    capture = StatementCapture(engine)
    seen: dict[tuple[str, str], tuple[str, Statement]] = {}
    queries: dict[str, int] = {}
    outcomes: dict[str, str] = {}
    try:
        for name, step in steps.all().items():
            steps.outcome = ""
            capture.start()
            with hourly_limit(1_000_000):  # the backlog run has spent the hour's budget
                await step()
            found = [s for s in capture.stop() if s.is_query]
            queries[name] = len(found)
            outcomes[name] = steps.outcome
            for statement in found:
                # The same statement may have another plan for a repository of another size.
                key = (statement.sql, name if "repository)" in name else "")
                known = seen.get(key)
                if _NAMED.search(statement.sql) and (known is None or known[1].ms < statement.ms):
                    seen[key] = (name, statement)
        plans = [await explain(engine, name, statement) for name, statement in seen.values()]
    finally:
        capture.close()
    return {"queries": queries, "outcomes": outcomes, "plans": [plan.as_dict() for plan in plans]}
