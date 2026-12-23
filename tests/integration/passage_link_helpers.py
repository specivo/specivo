"""Helpers of the passage link tests: transcripts, links, quotes and the issue-key rule run in-process.

The rule runs as a Celery task after the commit (``passage_link_hooks``);
:class:`RuleRuns` replaces the thread that queues it, records the meetings it
would have queued (with who made the change), and runs the rule for them on
the test's session, as the task does (under the meeting's lock, autonomously,
keys of other projects on the actor's rights).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.models.excerpt import ExcerptPart
from specivo.conversations.models.passage import Passage
from specivo.models.passage_link import LINK_DISCUSSED, PassageLink
from specivo.models.provenance import ORIGIN_RULE
from specivo.services import acting_principal, passage_link_hooks
from specivo.services.passage_link_actor import RuleActor
from specivo.services.passage_link_rules import link_conversation
from tests.integration.browser_session import browser_headers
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
    """A browser session of the person *who*: the session cookie and the CSRF header (redaction needs a browser)."""
    return await browser_headers(client, world.user(who).login)


def part(
    passage: int, end_number: int | None = None, span_start: int | None = None, span_end: int | None = None
) -> dict[str, int]:
    """One part of a selection, from the arguments a one-passage link took before excerpts."""
    out = {"from": passage, "to": end_number, "start_offset": span_start, "end_offset": span_end}
    return {key: value for key, value in out.items() if value is not None}


class FlatResponse:
    """A link's response with :func:`flat` applied to its body (one-part fields as a one-passage link had them)."""

    def __init__(self, resp: Response) -> None:
        self._resp = resp
        self.status_code = resp.status_code
        self.text = resp.text

    def json(self) -> Any:
        body = self._resp.json()
        return flat(body) if isinstance(body, dict) else body

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resp, name)


async def link(
    client: AsyncClient,
    world: World,
    who: str,
    number: int,
    passage: int | None,
    target: str,
    *,
    end_number: int | None = None,
    span_start: int | None = None,
    span_end: int | None = None,
    **body: Any,
) -> FlatResponse:
    """Link passage *passage* (a range to *end_number*, offsets as given) of meeting *number*; or ``parts=``."""
    if passage is not None and "parts" not in body and "excerpt_id" not in body:
        body["parts"] = [part(passage, end_number, span_start, span_end)]
    url = f"{world.base}{number}/passage-links/"
    return FlatResponse(await call(client, world, who, "POST", url, json={"target": target, **body}))


def flat(out: dict[str, Any]) -> dict[str, Any]:
    """A link (or quote) of a one-part excerpt with its part's fields as a one-passage link had them."""
    parts = out.get("parts") or []
    if len(parts) == 1:
        first = parts[0]
        if "passages" in first:  # a quote's part
            out = {**out, "end_number": first["to"]}
        else:
            out = {
                **out,
                "passage_number": first["from"],
                "end_number": first["to"],
                "span_start": first["start_offset"],
                "span_end": first["end_offset"],
                "span_dropped_at": first["span_dropped_at"],
            }
    return out


async def links(client: AsyncClient, world: World, who: str, number: int, **params: Any) -> list[dict]:
    """The meeting's links (one-part ones also with their part's fields flat, :func:`flat`)."""
    resp = await call(client, world, who, "GET", f"{world.base}{number}/passage-links/", params=params)
    assert resp.status_code == 200, resp.text
    return [flat(item) for item in resp.json()["items"]]


async def passages(client: AsyncClient, world: World, number: int) -> dict[int, dict]:
    resp = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert resp.status_code == 200, resp.text
    return {p["number"]: p for p in resp.json()["items"]}


async def rule_link_without_detail(db: AsyncSession, conversation_id: int, passage: int, issue_id: int) -> int:
    """A link of origin ``rule`` with no ``origin_detail``, unconfirmed, inserted directly.

    No code path writes one (the issue-key rule always names itself), but
    restored or hand-edited data, or a later rule, may hold such a row.
    """
    passage_id = await db.scalar(
        select(Passage.id).where(Passage.conversation_id == conversation_id, Passage.number == passage)
    )
    assert passage_id is not None
    [excerpt_id] = await conversations.create_passage_excerpts(
        db, conversation_id, [(passage_id, passage)], {"origin": ORIGIN_RULE}
    )
    row = PassageLink(
        conversation_id=conversation_id,
        excerpt_id=excerpt_id,
        link_type=LINK_DISCUSSED,
        target_issue_id=issue_id,
        origin=ORIGIN_RULE,
        origin_detail=None,
    )
    db.add(row)
    await db.commit()
    return row.id


async def stored_part(db: AsyncSession, link_id: int) -> ExcerptPart:
    """The one part of link *link_id*'s excerpt, as stored now (the link and its excerpt must still be there)."""
    excerpt_id = await db.scalar(
        select(PassageLink.excerpt_id).where(PassageLink.id == link_id).execution_options(populate_existing=True)
    )
    assert excerpt_id is not None, f"link {link_id} is gone"
    parts = list(
        await db.scalars(
            select(ExcerptPart)
            .where(ExcerptPart.excerpt_id == excerpt_id)
            .order_by(ExcerptPart.position)
            .execution_options(populate_existing=True)
        )
    )
    assert len(parts) == 1, parts
    return parts[0]


def issue_quotes_path(ref: str) -> str:
    return f"/api/v1/issues/{ref}/meeting-quotes/"


def code(resp: Response | FlatResponse) -> str:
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
        return [run.conversation_id for run in self.runs]

    def queue_all(self, meeting_id: int) -> None:
        """Queue a run over the whole meeting with no actor, as a system import or an older queued job."""
        self.runs.append(passage_link_hooks.RuleRun(meeting_id, None))

    async def run(self, db: AsyncSession) -> list[tuple[int, int] | None]:
        """Run the queued rule runs (one per meeting, merged as when queued); their ``(added, removed)``."""
        merged, self.runs = passage_link_hooks._merged(self.runs), []
        results = []
        with acting_principal.autonomous():
            for run in merged:
                # Through the task's JSON arguments, decoded as ``tasks.meetings.link_passages`` decodes them.
                args = json.loads(json.dumps(passage_link_hooks._task_args(run)))
                actor = RuleActor.from_json(args[2]) if len(args) > 2 else None
                grants = passage_link_hooks.grants_from_json(args[3]) if len(args) > 3 else ()
                passage_ids = [uuid.UUID(pid) for pid in args[1]] if len(args) > 1 and args[1] is not None else None
                results.append(await link_conversation(db, args[0], passage_ids, actor, grants))
        await db.commit()
        return results
