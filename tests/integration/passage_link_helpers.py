"""Helpers of the passage link tests: transcripts, links, quotes and the issue-key rule run in-process.

The rule runs as a Celery task after the commit (``passage_link_hooks``);
:class:`RuleRuns` replaces the thread that queues it, records the meetings it
would have queued, and runs the rule for them on the test's session, as the
task does (under the meeting's lock, autonomously).
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.services import passage_link_hooks
from specivo.conversations.services.passage_link_rules import link_conversation
from specivo.services import acting_principal
from tests.factories.user import TEST_PASSWORD
from tests.integration.meeting_world import World, call


def vtt(*cues: tuple[str, str]) -> bytes:
    body = "WEBVTT\n\n" + "".join(
        f"00:00:{i * 4:02d}.000 --> 00:00:{i * 4 + 4:02d}.000\n<v {speaker}>{text}</v>\n\n"
        for i, (speaker, text) in enumerate(cues)
    )
    return body.encode()


async def import_transcript(
    client: AsyncClient, world: World, number: int, *cues: tuple[str, str], who: str = "author", **params: Any
) -> Response:
    files = {"file": ("call.vtt", vtt(*cues), "text/vtt")}
    return await call(client, world, who, "POST", f"{world.base}{number}/transcript/", files=files, data=params)


async def session_headers(client: AsyncClient, world: World, who: str) -> dict[str, str]:
    """A browser-style session (bearer access token) of the person *who*."""
    resp = await client.post("/api/v1/auth/login/", json={"login": world.user(who).login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def link(
    client: AsyncClient, world: World, who: str, number: int, passage: int, target: str, **body: Any
) -> Response:
    url = f"{world.base}{number}/passages/{passage}/links/"
    return await call(client, world, who, "POST", url, json={"target": target, **body})


async def links(client: AsyncClient, world: World, who: str, number: int, **params: Any) -> list[dict]:
    resp = await call(client, world, who, "GET", f"{world.base}{number}/passage-links/", params=params)
    assert resp.status_code == 200, resp.text
    return list(resp.json()["items"])


async def passages(client: AsyncClient, world: World, number: int) -> dict[int, dict]:
    resp = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert resp.status_code == 200, resp.text
    return {p["number"]: p for p in resp.json()["items"]}


def issue_quotes_path(ref: str) -> str:
    return f"/api/v1/issues/{ref}/meeting-quotes/"


def code(resp: Response) -> str:
    return str(resp.json()["errors"][0]["code"])


class _Recorder:
    def __init__(self, runs: RuleRuns) -> None:
        self._runs = runs

    def submit(self, _fn: object, runs: list[passage_link_hooks.RuleRun]) -> None:
        self._runs.runs.extend(runs)


class RuleRuns:
    """The rule runs queued after a commit, and a way to run them as the task does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.runs: list[passage_link_hooks.RuleRun] = []
        monkeypatch.setattr(passage_link_hooks, "_executor", _Recorder(self))

    @property
    def queued(self) -> list[int]:
        """The conversations queued so far, in order."""
        return [meeting_id for meeting_id, _ids in self.runs]

    def queue_all(self, meeting_id: int) -> None:
        """Queue a run over the whole meeting, as after an import."""
        self.runs.append((meeting_id, None))

    async def run(self, db: AsyncSession) -> list[tuple[int, int] | None]:
        """Run the queued rule runs (one per meeting, merged as when queued); their ``(added, removed)``."""
        merged, self.runs = passage_link_hooks._merged(self.runs), []
        results = []
        with acting_principal.autonomous():
            for meeting_id, passage_ids in sorted(merged.items()):
                results.append(await link_conversation(db, meeting_id, passage_ids))
        await db.commit()
        return results
