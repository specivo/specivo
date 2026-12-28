"""Simulated users over HTTP against the real application, started with uvicorn on the bench database.

The app runs as its own process (``uvicorn specivo.main:app``, ``BENCH_APP_WORKERS``
workers, the image's ``--http`` protocol, the application's own pool and statement timeouts), with the rate limits
off: the run measures the database, not the limiter. Each simulated user signs in
with a password (an administrator, or a Developer or Manager of the largest
project), then loops: pick a request from the mix, send it, think 0.5-2 s. The
mix reads lists, search, issues, links, wiki pages and reports, and writes
comments and subtasks (about 15% of the requests).

Reported per endpoint and overall: requests, p50/p95/p99, errors by kind, and
the ``statement_timeout`` 503s (``code == "statement_timeout"``) separately.
The writes stay in the database: generate again for a clean dataset.
"""

from __future__ import annotations

import asyncio
import os
import random
import socket
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from bench import env
from bench.fixtures import SMALL_PROJECT_SQL, main_project
from bench.generate import BENCH_PASSWORD
from bench.stats import percentile, write_result
from bench.vocabulary import COMMON
from specivo.core.http_protocol import HTTP_PROTOCOL

_WORKERS = int(os.environ.get("BENCH_APP_WORKERS", "2"))
_TIMEOUT = httpx.Timeout(180.0)
#: The app's own output (its logs), kept out of the report.
_APP_LOG = Path(__file__).resolve().parent / "results" / "app.log"
#: Who signs in: the administrators first (only they read the audit log), then Developers and Managers of the
#: largest project.
_ADMINS_SQL = "SELECT login FROM users WHERE is_admin AND NOT is_service_account AND login LIKE 'user%' ORDER BY id"
_MEMBERS_SQL = """
    SELECT u.login FROM users u JOIN members m ON m.user_id = u.id
    JOIN member_roles mr ON mr.member_id = m.id JOIN roles r ON r.id = mr.role_id
    WHERE m.project_id = :project AND r.name IN ('Developer', 'Manager') AND u.login LIKE 'user%' AND NOT u.is_admin
    ORDER BY u.id LIMIT 200"""


@dataclass(slots=True)
class Targets:
    """What the requests point at, looked up once."""

    project: str
    small_project: str
    issue_refs: list[str]
    hub_ref: str
    wiki_slug: str
    anchor: str
    logins: list[str]
    parent_id: int
    admins: int = 0


@dataclass(slots=True)
class Stats:
    samples: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    errors: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))

    def add(self, name: str, ms: float, failure: str | None) -> None:
        self.samples[name].append(ms)
        if failure:
            self.errors[name][failure] += 1


async def _targets() -> Targets:
    from bench.generate import read_meta

    engine = create_async_engine(env.DATABASE_URL, pool_size=1)
    try:
        meta = await read_meta(engine)
        p = {"project": main_project(meta)["id"]}
        async with engine.connect() as conn:
            project = await conn.scalar(text("SELECT key FROM projects WHERE id = :project"), p)
            small = await conn.scalar(text(SMALL_PROJECT_SQL))
            parent = await conn.scalar(
                text("SELECT id FROM issues WHERE project_id = :project AND sequence_number = 1"), p
            )
            refs = list(
                await conn.scalars(
                    text(
                        "SELECT project_key || '-' || sequence_number FROM issues WHERE project_id = :project"
                        " AND NOT is_private ORDER BY id LIMIT 500"
                    ),
                    p,
                )
            )
            hub = await conn.scalar(
                text(
                    "SELECT l.target_ref FROM entity_links l JOIN issues i ON i.id = l.target_issue_id"
                    " WHERE i.project_id = :project AND NOT i.is_private GROUP BY 1 ORDER BY count(*) DESC LIMIT 1"
                ),
                p,
            )
            slug = await conn.scalar(
                text(
                    "SELECT p.slug FROM wiki_pages p JOIN wikis w ON w.id = p.wiki_id"
                    " WHERE w.project_id = :project ORDER BY p.id LIMIT 1"
                ),
                p,
            )
            admins = list(await conn.scalars(text(_ADMINS_SQL)))
            members = list(await conn.scalars(text(_MEMBERS_SQL), p))
    finally:
        await engine.dispose()
    logins = [str(login) for login in admins + members]
    anchor = str(meta["anchor"])
    return Targets(str(project), str(small), refs, str(hub), str(slug), anchor, logins, int(parent), len(admins))


def _mix(t: Targets) -> list[tuple[str, float, Callable[[random.Random, dict[str, Any]], tuple[str, str, Any]]]]:
    """``(name, weight, build)``: *build* returns ``(method, path, json body or None)``."""
    q = "+".join(COMMON)
    start = (_day(t.anchor) - timedelta(days=30)).isoformat()

    def issue(rng: random.Random) -> str:
        return rng.choice(t.issue_refs)

    def cursor_page(_rng: random.Random, state: dict[str, Any]) -> tuple[str, str, Any]:
        cursor = state.get("cursor")
        suffix = f"&cursor={cursor}" if cursor else ""
        return "GET", f"/api/v1/projects/{t.project}/issues/?sort=updated_at:desc&status=all&limit=25{suffix}", None

    return [
        ("issue_list", 25, lambda _r, _s: ("GET", f"/api/v1/projects/{t.project}/issues/?sort=updated_at:desc", None)),
        ("issue_list_cursor", 10, cursor_page),
        ("autocomplete", 10, lambda _r, _s: ("GET", f"/api/v1/issues/autocomplete/?q={COMMON[0]}", None)),
        ("issue_detail", 10, lambda r, _s: ("GET", f"/api/v1/issues/{issue(r)}/", None)),
        ("search_keyword", 8, lambda _r, _s: ("GET", f"/api/v1/search/?q={q}&mode=keyword", None)),
        (
            "search_hybrid_project",
            5,
            lambda _r, _s: ("GET", f"/api/v1/search/?q={q}&mode=hybrid&project_key={t.small_project}", None),
        ),
        ("hub_links", 5, lambda _r, _s: ("GET", f"/api/v1/issues/{t.hub_ref}/links/", None)),
        ("wiki_page", 5, lambda _r, _s: ("GET", f"/api/v1/projects/{t.project}/wiki/{t.wiki_slug}/", None)),
        ("audit_log", 3, lambda _r, _s: ("GET", "/api/v1/admin/audit-logs/", None)),
        (
            "ai_report",
            4,
            lambda _r, _s: (
                "GET",
                f"/api/v1/projects/{t.project}/ai-usage/report/?from_date={start}&to_date={t.anchor}&group_by=user",
                None,
            ),
        ),
        ("add_comment", 10, lambda r, _s: ("POST", f"/api/v1/issues/{issue(r)}/journals/", {"notes": "A bench note"})),
        (
            "create_subtask",
            5,
            lambda _r, _s: (
                "POST",
                f"/api/v1/projects/{t.project}/issues/",
                {"project_key": t.project, "tracker_id": 1, "subject": "Bench subtask", "parent_id": t.parent_id},
            ),
        ),
    ]


def _day(value: str) -> Any:
    from datetime import date

    return date.fromisoformat(value)


def _failure(response: httpx.Response) -> str | None:
    if response.status_code < 400:
        return None
    if response.status_code == 503:
        try:
            codes = [e.get("code") for e in response.json().get("errors", [])]
        except ValueError:
            codes = []
        if "statement_timeout" in codes:
            return "503 statement_timeout"
    return str(response.status_code)


async def _login(client: httpx.AsyncClient, login: str) -> str:
    for _ in range(5):
        response = await client.post("/api/v1/auth/login/", json={"login": login, "password": BENCH_PASSWORD})
        if response.status_code == 200:
            return str(response.json()["access_token"])
        await asyncio.sleep(1)
    raise SystemExit(f"cannot sign in as {login}: {response.status_code} {response.text[:200]}")


def _user_mix(t: Targets, index: int) -> list[tuple[str, float, Any]]:
    """The mix of simulated user *index*: the audit log only for administrators."""
    admin = index % len(t.logins) < t.admins
    return [m for m in _mix(t) if admin or m[0] != "audit_log"]


async def _send(
    client: httpx.AsyncClient, name: str, request: tuple[str, str, Any], headers: dict[str, str], state: dict[str, Any]
) -> str | None:
    """Send one request; the failure kind, or None. Keeps the next cursor of the cursor walk in *state*."""
    method, path, body = request
    try:
        response = await client.request(method, path, json=body, headers=headers)
    except httpx.HTTPError as exc:
        return type(exc).__name__
    if name == "issue_list_cursor" and response.status_code == 200:
        state["cursor"] = response.json().get("next_cursor")
    return _failure(response)


async def _user(
    index: int,
    client: httpx.AsyncClient,
    token: str,
    t: Targets,
    stats: Stats,
    until: float,
    think: tuple[float, float],
) -> None:
    rng = random.Random(1000 + index)  # noqa: S311 - a repeatable request mix, not a secret
    mix = _user_mix(t, index)
    names, weights = [m[0] for m in mix], [m[1] for m in mix]
    builders = {m[0]: m[2] for m in mix}
    headers = {"Authorization": f"Bearer {token}"}
    state: dict[str, Any] = {}
    await asyncio.sleep(rng.uniform(0, think[1]))
    while time.monotonic() < until:
        name = rng.choices(names, weights)[0]
        started = time.perf_counter()
        failure = await _send(client, name, builders[name](rng, state), headers, state)
        stats.add(name, (time.perf_counter() - started) * 1000, failure)
        await asyncio.sleep(rng.uniform(*think))


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _start_app(**settings: str) -> subprocess.Popen[bytes]:
    """``bench.app:app`` (the app with the fixed query vector) under uvicorn, in the scratch directory.

    The rate limits are off unless *settings* (environment variables of the app) say otherwise.
    """
    if not _port_free(env.APP_PORT):
        raise SystemExit(f"port {env.APP_PORT} is taken: stop what listens there or set BENCH_APP_PORT")
    app_env = env.child_environment(**{"RATE_LIMIT_ENABLED": "false", **settings})
    command = [
        sys.executable, "-m", "uvicorn", "bench.app:app", "--host", "127.0.0.1", "--port", str(env.APP_PORT),
        "--workers", str(_WORKERS), "--log-level", "warning", "--no-access-log",
        "--http", HTTP_PROTOCOL,  # as the image runs it
    ]  # fmt: skip
    _APP_LOG.parent.mkdir(parents=True, exist_ok=True)
    with _APP_LOG.open("wb") as log:
        return subprocess.Popen(command, env=app_env, cwd=env.work_dir(), stdout=log, stderr=subprocess.STDOUT)  # noqa: S603


async def _wait_ready(client: httpx.AsyncClient, process: subprocess.Popen[bytes]) -> None:
    for _ in range(240):
        if process.poll() is not None:
            raise SystemExit(f"the app exited with status {process.returncode} (see {_APP_LOG})")
        try:
            if (await client.get("/health/")).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.5)
    else:
        raise SystemExit("the app did not answer /health/ within two minutes")
    # Something else answering on the port would pass the health check: our process must still be the one running.
    await asyncio.sleep(1)
    if process.poll() is not None:
        raise SystemExit(f"the app exited with status {process.returncode} after it answered (see {_APP_LOG})")


def _report(stats: Stats, seconds: float, users: int) -> dict[str, Any]:
    endpoints: dict[str, Any] = {}
    every: list[float] = []
    totals: Counter[str] = Counter()
    for name, samples in sorted(stats.samples.items()):
        every += samples
        totals.update(stats.errors[name])
        endpoints[name] = {
            "requests": len(samples),
            "p50_ms": round(percentile(samples, 50), 1),
            "p95_ms": round(percentile(samples, 95), 1),
            "p99_ms": round(percentile(samples, 99), 1),
            "errors": sum(stats.errors[name].values()),
            "error_kinds": dict(stats.errors[name]),
        }
    return {
        "users": users,
        "seconds": round(seconds, 1),
        "app_workers": _WORKERS,
        "requests": len(every),
        "throughput_rps": round(len(every) / seconds, 2) if seconds else 0,
        "p50_ms": round(percentile(every, 50), 1) if every else None,
        "p95_ms": round(percentile(every, 95), 1) if every else None,
        "p99_ms": round(percentile(every, 99), 1) if every else None,
        "errors": sum(totals.values()),
        "statement_timeouts": totals.get("503 statement_timeout", 0),
        "error_kinds": dict(totals),
        "endpoints": endpoints,
    }


async def _run(users: int, duration: float, think: tuple[float, float]) -> dict[str, Any]:
    t = await _targets()
    process = _start_app()
    limits = httpx.Limits(max_connections=users + 5)
    base = f"http://127.0.0.1:{env.APP_PORT}"
    try:
        async with httpx.AsyncClient(base_url=base, timeout=_TIMEOUT, limits=limits) as client:
            await _wait_ready(client, process)
            tokens = [await _login(client, t.logins[i % len(t.logins)]) for i in range(users)]
            stats = Stats()
            started = time.monotonic()
            until = started + duration
            await asyncio.gather(*(_user(i, client, tokens[i], t, stats, until, think) for i in range(users)))
            return _report(stats, time.monotonic() - started, users)
    finally:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()


def run(*, users: int, duration: float, think: tuple[float, float]) -> dict[str, Any]:
    env.apply()
    return asyncio.run(_run(users, duration, think))


def write(result: dict[str, Any], path: Path) -> None:
    """Add the run under ``concurrency`` to the result file at *path* (created when missing)."""
    write_result(path, result, under="concurrency")


def summary(result: dict[str, Any]) -> str:
    lines = [
        f"{result['users']} users, {result['seconds']} s, {result['requests']} requests"
        f" ({result['throughput_rps']}/s): p50 {result['p50_ms']} / p95 {result['p95_ms']} / p99 {result['p99_ms']} ms,"
        f" {result['errors']} errors ({result['statement_timeouts']} statement timeouts)"
    ]
    for name, e in result["endpoints"].items():
        kinds = f" {e['error_kinds']}" if e["error_kinds"] else ""
        lines.append(
            f"  {name:<22} n={e['requests']:<5} p50 {e['p50_ms']:>8} p95 {e['p95_ms']:>8} p99 {e['p99_ms']:>8} ms"
            f"  errors {e['errors']}{kinds}"
        )
    return "\n".join(lines)
