"""Visibility sweep over every graph read: what a reader may not see appears in no response, no error, no count.

Two worlds (``graph_sweep_world``), no AI provider and no embedding model (the ``no_ai_instance`` fixture fails the
test if anything calls one):

- **A private issue and a hidden project.** ``manager`` may read a private issue of ``<P>`` and the project
  ``<P>H``; ``recorder`` may read neither. For ``recorder`` every read below must leave out the private
  strings (key, subject words, hidden page ref) from the whole response body. The positive control is the
  same read as ``manager``: it must show the strings, so a read that shows nothing to anyone cannot pass
  for the right reason.
- **A project with issue tracking switched off.** ``scoped`` reads ``<P>B``. With the module on the read
  shows the issue (the control); with it off the issue's key and subject words are in no response.

Covered reads (49), each a function of ``graph_sweep_reads``:

REST, the link graph: ``links_issue``, ``links_wiki_page``, ``links_any_node``, ``links_person_hub``,
``links_project``, ``links_since``, ``links_as_of``, ``links_project_window``.
REST, who knows, context pack: ``who_knows_ref``, ``who_knows_topic``, ``context_pack_issue``,
``context_pack_page``, ``context_pack_as_of``.
REST, glossary: ``glossary_list``, ``glossary_concept``, ``glossary_mentions``, ``glossary_match_count``.
REST, decisions and the knowledge report: ``decisions_list``, ``decisions_detail``, ``knowledge_report``.
Web pages: ``page_glossary_list``, ``page_glossary_concept``, ``page_glossary_mentions``,
``page_glossary_match_count``, ``page_decisions_list``, ``page_decision``.
Web partials: ``partial_issue_mentions``, ``partial_wiki_backlinks``, ``partial_issue_suggestions``,
``partial_wiki_suggestions``, ``partial_context_issue``, ``partial_context_page``, ``partial_link_targets``.
Graph content in other routes: ``search_expand`` (search with ``expand=1``), ``page_issue_decisions`` and
``page_wiki_decisions`` (the item page's "Decisions" block, with its row count), ``mcp_search_expand``.
MCP tools: ``mcp_get_links``, ``mcp_get_links_window``, ``mcp_get_links_as_of``, ``mcp_get_links_path``,
``mcp_context_pack``, ``mcp_who_knows``, ``mcp_who_knows_topic``, ``mcp_decisions_list``,
``mcp_decisions_get``, ``mcp_glossary_list``, ``mcp_glossary_get``, ``mcp_knowledge_report``.

``test_graph_sweep_registry`` compares this list with ``READS``, and ``READS`` with the routers and the MCP
tool registry, so a new graph read without an entry (or an explicit exemption with its reason) fails.
Meeting reads are the meetings leak suite's.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.graph_sweep_reads import COUNTS, MODULE_OFF_STATUS, NO_CONTROL, READS, Ctx
from tests.integration.graph_sweep_world import Sweep, build_sweep, concept_id, found, set_issue_tracking
from tests.integration.link_review_helpers import use_browser
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session", "no_ai_instance"),
]

PREFIX = "GSW"


@pytest.fixture
async def sweep(db_session: AsyncSession, client: AsyncClient) -> Sweep:
    return await build_sweep(db_session, client, PREFIX)


async def _ctx(client: AsyncClient, sweep: Sweep, who: str, *, module: bool = False) -> Ctx:
    world = sweep.world
    key = world.other.key if module else world.project.key
    await use_browser(client, world.user(who))
    return Ctx(
        client=client,
        sweep=sweep,
        who=who,
        key=key,
        issue=world.refs["other" if module else "open"],
        page=sweep.refs["opal" if module else "notes"],
        concept=await concept_id(client, sweep, who, key),
    )


def _clean(body: str, ctx: Ctx) -> str:
    """An error body without the echo of the reference the reader typed ("Issue 'X' not found", "X not found")."""
    if body.startswith(("404", "403", "422", "error:")):
        for ref, mark in ((ctx.issue, "<ref>"), (ctx.page, "<page>")):
            body = body.replace(f"'{ref}'", f"'{mark}'").replace(f"{ref} not found", f"{mark} not found")
    return body


#: Reads a plain member may be refused (the reason): none today, so a refusal is a failure, not a pass.
EXPECTED_REFUSAL: dict[str, str] = {}


def _check_control(name: str, first: str, second: str, kind: str, needles: list) -> None:
    """The positive control: the first reader's answer shows what the second reader's must not."""
    if name in COUNTS:
        wanted = getattr(COUNTS[name], kind)
        got = (COUNTS[name].of(first), COUNTS[name].of(second))
        assert got == wanted, f"{name}: counts {got}, expected {wanted}"
    elif name not in NO_CONTROL:
        assert found(first, needles), (
            f"{name}: the control read shows nothing the other reader must not see:\n{first[:1500]}"
        )


@pytest.mark.parametrize("name", sorted(READS))
async def test_the_second_member_sees_no_private_string(client, db_session, sweep, name):
    """``recorder`` gets no private key, subject word or hidden-project name, and the counts leave them out."""
    first = await READS[name](await _ctx(client, sweep, "manager"))
    ctx = await _ctx(client, sweep, "recorder")
    second = _clean(await READS[name](ctx), ctx)
    if name not in EXPECTED_REFUSAL:
        assert not second.startswith(("403", "404", "422", "error:")), (
            f"{name} refused the second member:\n{second[:500]}"
        )
    _check_control(name, first, second, "private", sweep.needles)
    assert found(second, sweep.needles) == [], f"{name} leaks to the second member:\n{second[:3000]}"


@pytest.mark.parametrize("name", sorted(READS))
async def test_issue_tracking_off_hides_the_issues_of_the_project(client, db_session, sweep, name):
    """With issue tracking off in ``<P>B``, its issue's key and subject words are in no read, its readers' included."""
    ctx = await _ctx(client, sweep, "scoped", module=True)
    on = await READS[name](ctx)
    await set_issue_tracking(db_session, sweep, False)
    off = _clean(await READS[name](ctx), ctx)
    if name in MODULE_OFF_STATUS:
        assert off.startswith(MODULE_OFF_STATUS[name] + " "), f"{name}: {off[:300]}"
    _check_control(name, on, off, "module", sweep.module_needles)
    assert found(off, sweep.module_needles) == [], (
        f"{name} shows an issue of a project with issue tracking off:\n{off[:3000]}"
    )


@pytest.mark.parametrize("name", sorted(READS))
async def test_issue_tracking_off_binds_an_administrator_too(client, db_session, sweep, name):
    """A global administrator, who may see every issue, still gets none of ``<P>B`` once issue tracking is off there."""
    await set_issue_tracking(db_session, sweep, False)
    ctx = await _ctx(client, sweep, "admin", module=True)
    off = _clean(await READS[name](ctx), ctx)
    assert found(off, sweep.module_needles) == [], (
        f"{name} shows an issue of a project with issue tracking off to an administrator:\n{off[:3000]}"
    )
