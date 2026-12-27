"""Webhook bursts and a full backlog, over HTTP against the real app with a real Celery worker.

The app runs under uvicorn as in the concurrency run, the worker as ``celery
worker`` with ``BENCH_CELERY_WORKERS`` processes (2, a small server). There is
no beat: this module plays the sweeper itself, so a minute between two sweeps
need not pass.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import redis.asyncio as redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from bench import env
from bench.concurrency import _login, _start_app, _wait_ready
from bench.mirror import forge
from bench.mirror.data import ADMIN_LOGIN, BACKLOG, BACKLOG_ROWS, NEW_IDS, Repository, typed
from bench.stats import percentile

WORKERS = int(os.environ.get("BENCH_CELERY_WORKERS", "2"))
_WORKER_LOG = Path(__file__).resolve().parent.parent / "results" / "mirror-worker.log"
BURST = 100
#: How many deliveries the forge has under way at once.
_SENDERS = 20
_NO_LIMIT = "1000000"
#: Longer than any wait of a run, shorter than the wait of a delivery over the hourly limit.
_STILL_CLAIMED = "10 minutes"
_WAIT_SECONDS = 300.0
PER_HOUR = 60
_BATCHES = BACKLOG // 200


@dataclass(slots=True)
class Sent:
    """One delivery sent: when, how long the answer took, and its status code."""

    delivery: str
    at: datetime
    answer_ms: float
    status: int


def _spread(samples: list[float]) -> dict[str, float]:
    return {
        "p50": round(percentile(samples, 50), 1),
        "p95": round(percentile(samples, 95), 1),
        "max": round(max(samples), 1),
    }


@contextmanager
def _worker(issues_per_hour: str) -> Iterator[None]:
    """A Celery worker of the default queue with the hourly limit of *issues_per_hour* mirrored issues."""
    command = [
        sys.executable, "-m", "celery", "-A", "specivo.tasks", "worker", "-Q", "celery", "-c", str(WORKERS),
        "--loglevel=warning", "-n", "bench-mirror@%h",
    ]  # fmt: skip
    child = env.child_environment(ISSUE_MIRROR_ISSUES_PER_HOUR=issues_per_hour)
    _WORKER_LOG.parent.mkdir(parents=True, exist_ok=True)
    with _WORKER_LOG.open("ab") as log:
        process = subprocess.Popen(  # noqa: S603
            command, env=child, cwd=env.work_dir(), stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )
    try:
        yield
    finally:
        _stop(process)
        # The pool's processes too, when the worker did not end in time.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@asynccontextmanager
async def _app() -> AsyncIterator[httpx.AsyncClient]:
    """The app, its limits on (the hourly budget needs them), except the one on deliveries a minute."""
    process = _start_app(RATE_LIMIT_ENABLED="true", GIT_HOOK_RATE_LIMIT_PER_MINUTE=_NO_LIMIT)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{env.APP_PORT}", timeout=60.0) as client:
            await _wait_ready(client, process)
            yield client
    finally:
        _stop(process)


class Load:
    """The runs, one after the other, on the repositories of the data; the first one has half of everything."""

    def __init__(self, engine: AsyncEngine, client: httpx.AsyncClient, repositories: list[Repository]) -> None:
        self.engine = engine
        self.client = client
        self.repositories = repositories
        self.big, self.other = repositories[0], repositories[1]
        self.run = datetime.now(UTC).strftime("%H%M%S")
        self.count = 0
        self.valkey = redis.from_url(env.REDIS_URL)
        #: What makes the numbers wrong: the run did not do what it measures.
        self.problems: list[str] = []

    # -- sending ------------------------------------------------------------

    async def _send(self, repository: Repository) -> Sent:
        self.count += 1
        number = 10_000_000 + int(self.run) + self.count
        payload = forge.issue_payload(repository, NEW_IDS + int(self.run) * 10_000 + self.count, number)
        delivery = f"load-{self.run}-{self.count}"
        body, headers = forge.signed(repository, payload, delivery)
        at, started = datetime.now(UTC), time.perf_counter()
        response = await self.client.post(f"/hooks/github/{repository.public_id}/", content=body, headers=headers)
        return Sent(delivery, at, (time.perf_counter() - started) * 1000, response.status_code)

    async def _burst(self, targets: list[Repository]) -> dict[str, Any]:
        """One delivery to each of *targets*; the times to the answer and to the issue."""
        gate = asyncio.Semaphore(_SENDERS)

        async def one(repository: Repository) -> Sent:
            async with gate:
                return await self._send(repository)

        sent = await asyncio.gather(*(one(repository) for repository in targets))
        refused = [s.status for s in sent if s.status != 202]
        if refused:
            raise SystemExit(f"{len(refused)} deliveries were not accepted: {sorted(set(refused))}")
        done = await self._outcomes(sent)
        to_issue = [(done[s.delivery] - s.at).total_seconds() for s in sent]
        total = (max(done.values()) - min(s.at for s in sent)).total_seconds()
        return {
            "deliveries": len(sent),
            "answer_ms": _spread([s.answer_ms for s in sent]),
            "to_issue_s": _spread(to_issue),
            "issues_per_s": round(len(sent) / total, 1),
        }

    async def _outcomes(self, sent: list[Sent]) -> dict[str, datetime]:
        """When each delivery of *sent* was done; every one must have made its issue."""
        names = [s.delivery for s in sent]
        rows: dict[str, Any] = {}

        async def all_done() -> bool:
            async with self.engine.connect() as conn:
                found = await conn.execute(
                    text(
                        "SELECT delivery_id, processed_at, status, detail FROM repository_deliveries"
                        " WHERE delivery_id = ANY(:names) AND status <> 'accepted'"
                    ),
                    {"names": names},
                )
            rows.update({row.delivery_id: row for row in found})
            return len(rows) == len(names)

        await self._until(all_done, "the deliveries to be processed")
        failed = [row.detail for row in rows.values() if row.status != "processed"]
        if failed:
            raise SystemExit(f"{len(failed)} deliveries made no issue, the first: {failed[0]}")
        return {name: row.processed_at for name, row in rows.items()}

    async def _until(self, ready: Callable[[], Awaitable[bool]], what: str) -> None:
        until = time.monotonic() + _WAIT_SECONDS
        while not await ready():
            if time.monotonic() > until:
                raise SystemExit(f"gave up waiting for {what} (see {_WORKER_LOG})")
            await asyncio.sleep(0.05)

    async def idle(self) -> None:
        """Wait until the worker's queue is empty (the tasks a new issue queues run in it too)."""

        async def empty() -> bool:
            return not await self.valkey.llen("celery")

        await self._until(empty, "the queue to run empty")
        await asyncio.sleep(1)

    async def _warm_up(self) -> None:
        """The first tasks of a worker process import the application."""
        await self._burst([self.other] * 4)
        await self.idle()

    # -- the bursts ---------------------------------------------------------

    async def bursts(self) -> dict[str, Any]:
        await self._warm_up()
        one = await self._burst([self.big] * BURST)
        await self.idle()
        many = self.repositories[1:]
        spread = await self._burst([many[n % len(many)] for n in range(BURST)])
        await self.idle()
        return {"one_project": one, "twenty_projects": spread}

    # -- the backlog --------------------------------------------------------

    async def backlog(self) -> dict[str, Any]:
        """A thousand new issues of the big repository due at once, with 60 an hour allowed."""
        await self._warm_up()
        page_before = await self._page()
        alone = [(await self._burst([self.other]))["to_issue_s"]["max"] for _ in range(5)]
        await self._add_backlog()
        sweeps, delays, drains = [], [], []
        for _ in range(_BATCHES):
            started = time.monotonic()
            ms, claimed = await self._sweep()
            self._expect("deliveries claimed by a sweep", claimed, 200)
            delays.append((await self._burst([self.other]))["to_issue_s"]["max"])
            await self._drained()
            drains.append(round(time.monotonic() - started, 1))
            sweeps.append(round(ms, 1))
        waiting = await self._count("status = 'accepted'")
        self._expect("deliveries left waiting", waiting, BACKLOG - PER_HOUR)
        nothing_due = [round((await self._sweep())[0], 1) for _ in range(5)]
        page = await self._page()
        # Worse than the sweeper can do: the whole backlog queued in one go.
        await self._make_due()
        started = time.monotonic()
        queued = sum([(await self._sweep())[1] for _ in range(_BATCHES)])
        self._expect("deliveries queued in one go", queued, waiting)
        behind_all = (await self._burst([self.other]))["to_issue_s"]["max"]
        await self._drained()
        self._expect(
            "deliveries that failed", await self._count("status = 'failed' AND delivery_id NOT LIKE 'log-%'"), 0
        )
        return {
            "waiting": waiting,
            "claim_of_200_ms": sweeps,
            "claim_with_nothing_due_ms": nothing_due,
            "batch_of_200_done_s": drains,
            "other_repository_to_issue_s": {"without_backlog": alone, "behind_each_sweep": delays},
            "whole_backlog_queued": {
                "other_repository_to_issue_s": behind_all,
                "done_s": round(time.monotonic() - started, 1),
            },
            "repositories_page_ms": {"without_backlog": page_before, "with_backlog": page},
        }

    def _expect(self, what: str, found: int, expected: int) -> None:
        if found != expected:
            self.problems.append(f"{what}: {found}, not {expected}")

    async def _add_backlog(self) -> None:
        payload = forge.issue_payload(self.big, 0, 0)
        async with self.engine.begin() as conn:
            await conn.execute(
                typed(BACKLOG_ROWS),
                {
                    "integration": self.big.integration_id, "label": f"wait-{self.run}-",
                    "payload": json.dumps(payload),
                    "first_id": NEW_IDS * 2 + int(self.run) * 10_000, "first_number": 20_000_000 + int(self.run),
                    "rows": BACKLOG,
                },
            )  # fmt: skip

    async def _make_due(self) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE repository_deliveries SET next_attempt_at = now() - interval '1 minute'"
                    " WHERE status = 'accepted'"
                )
            )

    async def _sweep(self) -> tuple[float, int]:
        """One run of the sweeper: the time of its claim, and how many rows it queued."""
        from specivo.services.repository_delivery_retry import claim_due
        from specivo.services.repository_hooks import queue_processing

        async with async_sessionmaker(self.engine)() as session:
            started = time.perf_counter()
            due = await claim_due(session)
            await session.commit()
            ms = (time.perf_counter() - started) * 1000
        return ms, queue_processing(due)

    async def _drained(self) -> None:
        """Wait until no delivery is claimed or tried any more: each is done, or waits for the hourly window.

        A delivery that failed for now keeps its count of tries, so it is not taken for a waiting one.
        """

        async def none_claimed() -> bool:
            return not await self._count(
                f"status = 'accepted' AND (attempts > 0"
                f" OR next_attempt_at BETWEEN now() AND now() + interval '{_STILL_CLAIMED}')"
            )

        await self._until(none_claimed, "the claimed deliveries to be done")
        await self.idle()

    async def _count(self, where: str) -> int:
        """Rows of the delivery log; *where* is one of this module's own conditions."""
        async with self.engine.connect() as conn:
            found = await conn.scalar(text(f"SELECT count(*) FROM repository_deliveries WHERE {where}"))  # noqa: S608
        return int(found or 0)

    async def _page(self) -> dict[str, float]:
        """The list of a project's repositories with their mirror status, as the settings page reads it."""
        token = await _login(self.client, ADMIN_LOGIN)
        samples = []
        for _ in range(20):
            started = time.perf_counter()
            response = await self.client.get(
                f"/api/v1/projects/{self.big.project_key}/repositories/", headers={"Authorization": f"Bearer {token}"}
            )
            response.raise_for_status()
            samples.append((time.perf_counter() - started) * 1000)
        return _spread(samples)


async def run(engine: AsyncEngine, repositories: list[Repository]) -> dict[str, Any]:
    async with _app() as client:
        load = Load(engine, client, repositories)
        # The backlog first: the bursts spend the hourly budget it is about.
        with _worker(str(PER_HOUR)):
            backlog = await load.backlog()
        with _worker(_NO_LIMIT):
            result = {**await load.bursts(), "backlog": backlog}
        await load.valkey.aclose()
    return {"celery_workers": WORKERS, "problems": load.problems, **result}


async def check_idle() -> None:
    """Refuse to start next to another worker, on a queue with tasks, or with a spent hourly budget."""
    from specivo.tasks import celery_app

    valkey = redis.from_url(env.REDIS_URL)
    try:
        if await valkey.llen("celery"):
            raise SystemExit("the task queue of the bench's Valkey is not empty: run `make bench-down` first")
        async for _key in valkey.scan_iter("rl:issue_mirror*"):
            raise SystemExit("an earlier run has spent the hourly budgets: run `make bench-down` first")
    finally:
        await valkey.aclose()
    if await asyncio.to_thread(celery_app.control.ping, timeout=1.0):
        raise SystemExit("another Celery worker listens on the bench's Valkey: stop it first")
