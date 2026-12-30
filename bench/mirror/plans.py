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
from bench.mirror.data import ADMIN_LOGIN, BACKLOG, BACKLOG_ROWS, NEW_IDS, PRELOADED_IDS, Repository, typed

TABLES = ("mirrored_issues", "mirrored_comments", "repository_deliveries")
_NAMED = re.compile(r"\b(" + "|".join(TABLES) + r")\b")
_FORGE_IDS = NEW_IDS * 3


@dataclass(slots=True)
class Plan:
    """What one statement did, as its plan says."""

    step: str
    sql: str
    ms: float
    seq_scans: list[str] = field(default_factory=list)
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
            plan.seq_scans.append(table)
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

    #: How each delivery must end; "accepted" waits.
    EXPECTED = {
        "comment on an unknown issue": "accepted",
        "edit of an unknown issue": "ignored",
        "unknown issue deleted": "ignored",
        "over the hourly limit": "accepted",
    }  # fmt: skip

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
            "issue transferred": send(
                {
                    **self._old(403, "transferred"),
                    "changes": {
                        "new_issue": {"id": self.base + 60, "number": 60},
                        "new_repository": {"id": 99, "full_name": "acme/not-connected", "private": False},
                    },
                }
            ),
            "issue deleted": send(self._old(401, "deleted")),
            "unknown issue deleted": send(self._issue(5, "deleted")),
        }

    async def over_the_limit(self) -> None:
        with hourly_limit(1):
            await self._process(self._issue(6))
            await self._process(self._issue(7))

    async def redelivery(self) -> None:
        """The forge sends a delivery again whose processing failed."""
        from specivo.models.repository import RepositoryIntegration
        from specivo.services.repository_delivery_intake import record_delivery

        async with self.sessions() as session:
            integration = await session.get_one(RepositoryIntegration, self.big.integration_id)
            await record_delivery(
                session, integration, delivery_id="log-101", event="issues", status="accepted", payload=self._issue(8)
            )

    async def make_backlog_due(self) -> None:
        """A backlog as the sweeper finds it, added when no load run left one."""
        async with self.engine.begin() as conn:
            waiting = await conn.scalar(text("SELECT count(*) FROM repository_deliveries WHERE status = 'accepted'"))
            if not waiting:
                await conn.execute(
                    typed(BACKLOG_ROWS),
                    {
                        "integration": self.big.integration_id,
                        "label": "plan-wait-",
                        "payload": json.dumps(self._issue(0)),
                        "first_id": self.base + 1_000,
                        "first_number": 40_000_000,
                        "rows": BACKLOG - 60,
                    },
                )
            await conn.execute(
                text(
                    "UPDATE repository_deliveries SET next_attempt_at = now() - interval '1 minute'"
                    " WHERE status = 'accepted'"
                )
            )
            await conn.exec_driver_sql("ANALYZE repository_deliveries")

    async def sweep(self) -> None:
        from specivo.services.repository_delivery_retry import claim_due

        async with self.sessions() as session:
            await claim_due(session)

    async def purge(self) -> None:
        from specivo.services.repository_hooks import purge_old_deliveries

        async with self.sessions() as session:
            await purge_old_deliveries(session)

    async def search(self) -> None:
        async def work(session: AsyncSession, admin: Any, _integration: Any) -> None:
            from specivo.services.search_service import SearchService

            await SearchService().search(session, "#400", admin)

        await self._with_admin(work)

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
            for repository in (self.big, self.other):
                one = await RepositoryIntegrationService().get(
                    session, repository.integration_id, repository.project_id
                )
                await RepositoryIntegrationService().list_deliveries(session, one, offset=0, limit=25)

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
            "delivery sent again": self.redelivery,
            "sweep": self.sweep,
            "retention": self.purge,
            "settings page and delivery log": self.settings_page,
            "search for a forge number": self.search,
            "try with an issue": self.try_rules,
            "issue page and list": self.issue_pages,
            "mirroring off, new address (small repository)": lambda: self.mirroring_off(self.other),
            "mirroring off, new address (large repository)": lambda: self.mirroring_off(self.big),
            "repository renamed": self.rename,
        }


def _is_batch(statement: Statement) -> bool:
    """A statement on the mirror's tables sent with many rows of parameters, which cannot be explained."""
    return statement.executemany and _NAMED.search(statement.sql) is not None


async def run(engine: AsyncEngine, repositories: list[Repository], number: int) -> dict[str, Any]:
    """Every step's statements on the mirror's tables, explained; how many queries each step took."""
    steps = Steps(engine, repositories, number)
    capture = StatementCapture(engine)
    seen: dict[tuple[str, str], tuple[str, Statement]] = {}
    queries: dict[str, int] = {}
    outcomes: dict[str, str] = {}
    problems: list[str] = []
    try:
        await steps.make_backlog_due()
        for name, step in steps.all().items():
            steps.outcome = ""
            capture.start()
            with hourly_limit(1_000_000):  # the backlog run has spent the hour's budget
                await step()
            statements = capture.stop()
            problems += [f"{name} runs one with many rows: {s.sql[:100]}" for s in statements if _is_batch(s)]
            found = [s for s in statements if s.is_query]
            queries[name] = len(found)
            outcomes[name] = steps.outcome
            expected = steps.EXPECTED.get(name, "processed")
            if steps.outcome and not steps.outcome.startswith(expected):
                problems.append(f"{name} was not {expected}: {steps.outcome}")
            for statement in found:
                # The same statement may have another plan for a repository of another size.
                key = (statement.sql, name if "repository)" in name else "")
                known = seen.get(key)
                if _NAMED.search(statement.sql) and (known is None or known[1].ms < statement.ms):
                    seen[key] = (name, statement)
        plans = [await explain(engine, name, statement) for name, statement in seen.values()]
    finally:
        capture.close()
    return {"queries": queries, "outcomes": outcomes, "problems": problems, "plans": [plan.as_dict() for plan in plans]}
