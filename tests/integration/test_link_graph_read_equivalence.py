"""The link graph reads give every reader exactly what they gave before the reads were batched.

``snapshots/link_graph_read_equivalence.json`` was recorded with the per-node neighbour reads, the
OR-across-joins path and suggestion queries and the instance-wide project seed ranking. The reads are
now batched over each frontier and run as index probes; this test replays the same reads on the same
world (``link_reads_world``) for every reader and compares: nodes, edges, their order, ``truncated``,
paths, ``reason``, ``explored``, suggestions and linked pairs.

Readers: an admin, a manager who is assigned the private issue, a member with default visibility, a member who
sees only their own issues, a non-member on the public project, and two project-limited API keys.
Each reads the roots it may see at depth 1 and 2, in every direction, with small limits that cap the
edge families, a time window, the suggestions, the project graphs and the paths between several pairs.

The snapshot keeps one SHA-256 digest per read (the answers themselves run to megabytes); a mismatch
names the reads that changed. To see what changed, write the full answers of the old and the new code
to two files and diff them::

    SPECIVO_LINK_EQUIVALENCE_DUMP=/tmp/answers.json \\
        uv run pytest -n 0 tests/integration/test_link_graph_read_equivalence.py

When a change of output is intended, regenerate the digests (and review the answers' diff first)::

    SPECIVO_UPDATE_LINK_SNAPSHOT=1 uv run pytest -n 0 tests/integration/test_link_graph_read_equivalence.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.models.concept import EntityConcept
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.api_key_scope import bound_scope
from specivo.services.entity_link_kinds import KIND_SIMILAR
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import AGENT_DEFAULT_KINDS, ALL_KINDS, ITEM_KINDS, STORED_LINK_KINDS
from specivo.services.link_suggestion_service import linked_pairs, pending_suggestions
from tests.integration.link_graph_helpers import links
from tests.integration.link_reads_world import ReadsWorld, build_reads_world, node_of, scoped

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SNAPSHOT = Path(__file__).parent / "snapshots" / "link_graph_read_equivalence.json"
_UPDATE = os.environ.get("SPECIVO_UPDATE_LINK_SNAPSHOT") == "1"
#: A file to write the full answers to (the snapshot keeps one digest per read), to diff two runs.
_DUMP = os.environ.get("SPECIVO_LINK_EQUIVALENCE_DUMP")

ROOTS = ("root", "hub", "notes", "m6", "p2", "c3")
PATHS = (
    ("root", "hub", None),
    ("m6", "root", None),
    ("p3", "hub", None),
    ("c3", "m4", None),
    ("sub", "m5", None),
    ("root", "notes", ["tagged"]),
    ("m1", "c1", None),
    ("p1", "p3", ["mention"]),
)


@pytest.fixture
async def rw(db_session: AsyncSession) -> ReadsWorld:
    return await build_reads_world(db_session, "LRE")


async def _hubs(db: AsyncSession, rw: ReadsWorld) -> dict[str, tuple[str, Any]]:
    home = rw.projects["home"].id
    tag = (await db.execute(select(Tag.id).where(Tag.project_id == home, Tag.name == "rollout"))).scalar_one()
    version = (await db.execute(select(Version.id).where(Version.project_id == home))).scalar_one()
    concept = (await db.execute(select(EntityConcept.id).where(EntityConcept.project_id == home))).scalar_one()
    return {
        "tag": ("tag", tag),
        "version": ("version", version),
        "concept": ("concept", concept),
        "person": ("user", rw.users["viewer"].id),
    }


async def _graph(db: AsyncSession, user: User, root: Any, **options: Any) -> Any:
    try:
        graph = await links.get_links(db, user, root, **options)
    except Exception as exc:  # the error is part of the recorded answer
        return {"error": type(exc).__name__}
    return {"graph": graph.as_dict()}


async def _neighbour_reads(db: AsyncSession, user: User, root: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    since = TimeWindow(since=now - timedelta(days=1))
    before = TimeWindow(until=now - timedelta(days=5))
    then = TimeWindow(as_of=now - timedelta(days=5))
    return {
        "both_1_all": await _graph(db, user, root, kinds=ALL_KINDS, limit=50, count_attachments=True),
        "both_2_items": await _graph(db, user, root, depth=2, default_kinds=ITEM_KINDS, limit=50),
        "both_2_agent": await _graph(db, user, root, depth=2, default_kinds=AGENT_DEFAULT_KINDS, limit=12),
        "in_1_capped": await _graph(db, user, root, direction="in", default_kinds=ITEM_KINDS, limit=3),
        "in_2": await _graph(db, user, root, direction="in", depth=2, default_kinds=ALL_KINDS, limit=40),
        "out_1_capped": await _graph(db, user, root, direction="out", default_kinds=ALL_KINDS, limit=4),
        "out_2_suggestions": await _graph(
            db, user, root, direction="out", depth=2, kinds=ALL_KINDS, suggestions=True, limit=50
        ),
        "both_1_window": await _graph(db, user, root, default_kinds=ALL_KINDS, window=since, limit=50),
        # The world's backdated history (``link_reads_world._backdate``) is what these keep.
        "both_1_until": await _graph(db, user, root, default_kinds=ALL_KINDS, window=before, limit=50),
        "both_2_as_of": await _graph(db, user, root, depth=2, default_kinds=ITEM_KINDS, window=then, limit=50),
        "text_only": await _graph(db, user, root, depth=2, kinds=STORED_LINK_KINDS, limit=2),
    }


async def _project_reads(db: AsyncSession, user: User, rw: ReadsWorld) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in ("home", "pub", "mod", "trk"):
        project_id = rw.projects[name].id
        for label, options in (
            ("default", {}),
            ("small", {"limit": 4}),
            ("text", {"kinds": STORED_LINK_KINDS | {"relation"}}),
            ("hubs", {"kinds": ["tagged", "targets_version", "mention"], "limit": 6}),
            ("similar", {"kinds": [KIND_SIMILAR, "wiki_link"]}),
            ("window", {"window": TimeWindow(since=datetime.now(UTC) - timedelta(days=1))}),
        ):
            graph = await links.get_project_graph(db, user, project_id, **options)
            out[f"{name}_{label}"] = graph.as_dict()
    return out


async def _path_reads(db: AsyncSession, user: User, rw: ReadsWorld) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for start, goal, types in PATHS:
        found = await find_path(db, user, node_of(rw, start), node_of(rw, goal), types=types)
        out[f"{start}-{goal}-{types}"] = found.as_dict()
    return out


async def _reads(db: AsyncSession, user: User, rw: ReadsWorld, hubs: dict[str, Any]) -> dict[str, Any]:
    roots = {name: node_of(rw, name) for name in ROOTS} | hubs
    return {
        "neighbours": {name: await _neighbour_reads(db, user, root) for name, root in roots.items()},
        "projects": await _project_reads(db, user, rw),
        "paths": await _path_reads(db, user, rw),
    }


async def _suggestion_reads(db: AsyncSession, rw: ReadsWorld) -> dict[str, Any]:
    from specivo.models.search import EmbeddingModel

    model_id = (await db.execute(select(EmbeddingModel.id).where(EmbeddingModel.is_default.is_(True)))).scalar_one()
    names = {node_of(rw, n): n for n in (*rw.issues, *rw.pages)}
    items = [node_of(rw, n) for n in ("root", "hub", "notes", "m5", "p2")]

    def pair(p: Any) -> list[str]:
        return sorted(names.get(tuple(end), str(end)) for end in p)

    return {
        "items": sorted(pair(p) for p in await linked_pairs(db, items=items, note_ok=None)),
        "project": sorted(pair(p) for p in await linked_pairs(db, project_id=rw.projects["home"].id, note_ok=None)),
        "pending": [
            [names.get(s.other, str(s.other)), round(s.score, 3)]
            for s in await pending_suggestions(db, node_of(rw, "root"), model_id)
        ],
    }


def _normalise(data: Any) -> Any:
    """Number the database ids that reach refs, URLs and edge ids, in the order they first appear in *data*.

    Each reader's answers are numbered on their own, so one reader's reads can be checked alone.
    """
    text = json.dumps(data, ensure_ascii=False)
    seen: dict[str, str] = {}

    def number(match: re.Match[str]) -> str:
        kind = match.group(1)
        return kind + seen.setdefault(match.group(0), f"<{len([k for k in seen if k.startswith(kind)]) + 1}>")

    text = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?", "<time>", text)
    text = re.sub(r"(\b[a-z_]+:|#journal-|/attachments/|/versions/)(\d+)(?![\d.])", number, text)
    return json.loads(text)


async def test_link_graph_reads_match_the_recorded_answers(db_session, rw):
    hubs = await _hubs(db_session, rw)
    current: dict[str, Any] = {}
    for name, user in rw.users.items():
        current[name] = _normalise(await _reads(db_session, user, rw, hubs))
    with bound_scope(scoped([rw.projects["home"].id])):
        current["admin_key_home"] = _normalise(await _reads(db_session, rw.users["admin"], rw, hubs))
    with bound_scope(scoped([rw.projects["pub"].id])):
        current["reader_key_pub"] = _normalise(await _reads(db_session, rw.users["reader"], rw, hubs))
    current["suggestions"] = await _suggestion_reads(db_session, rw)

    # The private issue never reaches the member with default visibility, nor the viewer.
    secret = re.compile(re.escape(rw.issues["secret"].display_key) + r"(?!\d)")
    for name in ("reader", "viewer", "outsider", "reader_key_pub"):
        assert not secret.search(json.dumps(current[name])), name
    assert secret.search(json.dumps(current["manager"]))
    # Capped reads were capped somewhere, or the snapshot proves nothing about the caps.
    assert current["admin"]["neighbours"]["hub"]["in_1_capped"]["graph"]["truncated"] is True

    digests = _digests(current)
    _write_files(current, digests)
    recorded = _recorded()
    changed = sorted(key for key in recorded.keys() | digests.keys() if recorded.get(key) != digests.get(key))
    assert not changed, f"{len(changed)} reads changed: {changed[:20]}"


def _write_files(answers: dict[str, Any], digests: dict[str, str]) -> None:
    if _DUMP:
        Path(_DUMP).write_text(json.dumps(answers, ensure_ascii=False, indent=1) + "\n")
    if _UPDATE:
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(digests, indent=1, sort_keys=True) + "\n")


def _recorded() -> dict[str, str]:
    recorded: dict[str, str] = json.loads(SNAPSHOT.read_text())
    return recorded


def _digests(answers: dict[str, Any]) -> dict[str, str]:
    """One digest per read: ``reader/neighbours/root/both_1_all``, ``reader/paths/...``, ``suggestions``."""
    out: dict[str, str] = {}

    def walk(prefix: str, value: Any, depth: int) -> None:
        if depth and isinstance(value, dict):
            for key, inner in value.items():
                walk(f"{prefix}/{key}" if prefix else key, inner, depth - 1)
            return
        text = json.dumps(value, ensure_ascii=False, sort_keys=False)
        out[prefix] = hashlib.sha256(text.encode()).hexdigest()

    for reader, reads in answers.items():
        if reader == "suggestions":
            walk(reader, reads, 1)
            continue
        walk(f"{reader}/neighbours", reads["neighbours"], 2)
        walk(f"{reader}/projects", reads["projects"], 1)
        walk(f"{reader}/paths", reads["paths"], 1)
    return out


#: Planner settings that change how PostgreSQL reads a table or joins two: the per-node reads order
#: their rows on unique keys, so the answers hold whichever plan it picks.
PLANNER_SETTINGS = ("enable_seqscan", "enable_indexscan", "enable_hashjoin", "enable_nestloop")


async def test_the_answers_do_not_depend_on_the_query_plan(db_session, rw):
    hubs = await _hubs(db_session, rw)
    recorded = _recorded()
    for setting in PLANNER_SETTINGS:
        await db_session.execute(text(f"SET LOCAL {setting} = off"))
        digests = _digests({"reader": _normalise(await _reads(db_session, rw.users["reader"], rw, hubs))})
        changed = sorted(key for key in digests if recorded.get(key) != digests[key])
        assert not changed, f"{setting} off: {changed[:10]}"
        await db_session.execute(text(f"SET LOCAL {setting} = DEFAULT"))
