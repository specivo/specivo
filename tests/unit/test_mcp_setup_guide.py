"""The agent setup guide: short, names only tools that exist, teaches the standard workflows.

Per-tool detail lives in each tool's full help, so the guide stays under
``GUIDE_BUDGET`` characters in every format.
"""

from __future__ import annotations

import re

import pytest

from specivo.mcp.docs import generate_setup_guide
from specivo.mcp.server import mcp

#: Characters of the guide at most, in any format (it was 57 KB before per-tool detail moved to the tool help).
GUIDE_BUDGET = 15_000


def _registered_tools() -> set[str]:
    return {tool.name for tool in mcp._tool_manager.list_tools()}


@pytest.mark.parametrize("fmt", ["claude", "cursor", "generic"])
def test_the_guide_stays_short(fmt: str) -> None:
    guide = generate_setup_guide(fmt=fmt)
    assert len(guide) <= GUIDE_BUDGET, len(guide)


def test_the_guide_names_only_tools_that_exist() -> None:
    named = set(re.findall(r"specivo_[a-z_]+[a-z]", generate_setup_guide(fmt="claude")))
    assert sorted(named - _registered_tools()) == []


@pytest.mark.parametrize("fmt", ["claude", "cursor", "generic"])
def test_the_guide_is_read_once_not_pasted(fmt: str) -> None:
    guide = generate_setup_guide(fmt=fmt)
    assert "Add to your" not in guide
    assert "do not paste it into always-on instructions" in guide
    assert 'specivo_setup_guide(tool="<name>")' in guide


def test_the_guide_has_no_tool_table_hints_or_audit_event_names() -> None:
    guide = generate_setup_guide(fmt="generic")
    assert "| `specivo_" not in guide
    assert "## Tool hints" not in guide
    assert "_changed`" not in guide and "METADATA_SCHEMA" not in guide


def test_the_guide_uses_the_ref_naming_scheme() -> None:
    guide = generate_setup_guide(fmt="generic")
    concepts = guide.split("## Key concepts", 1)[1].split("\n## ", 1)[0]
    for name in ("`ref`", "`issue_ref`", "`other_ref`", "`parent_ref`"):
        assert name in concepts
    workflows = guide.split("## Standard workflows", 1)[1].split("## Changed in 0.20.0", 1)[0]
    for old in ("issue_to_key", "target_ref", "subject_ref", "item_ref"):
        assert old not in workflows


@pytest.mark.parametrize("fmt", ["claude", "cursor", "generic"])
def test_the_guide_teaches_tags(fmt: str) -> None:
    guide = generate_setup_guide(fmt=fmt)
    assert "### Tags" in guide
    # Reuse the vocabulary: add creates missing names, so typos become new tags.
    assert "specivo_list_tags(project_key)" in guide
    assert 'specivo_tag("ACME-12", op="add"' in guide
    assert "wiki:ACME/<slug>" in guide
    assert "tags=[" in guide


def test_the_guide_forbids_tags_in_the_body() -> None:
    guide = generate_setup_guide(fmt="generic")
    anti_patterns = guide.split("## Anti-patterns", 1)[1]
    assert "**Tags**:" in anti_patterns
    assert "frontmatter" in anti_patterns


def test_the_guide_teaches_the_timer() -> None:
    guide = generate_setup_guide(fmt="generic")
    assert "### Time work with the timer" in guide
    for op in ("start", "get", "stop", "discard"):
        assert f'op="{op}"' in guide


def test_the_guide_says_when_not_to_log_time() -> None:
    guide = generate_setup_guide(fmt="generic")
    section = " ".join(guide.split("### Time work with the timer", 1)[1].split("\n### ", 1)[0].split())
    assert "**measured agent time**" in section
    assert "do not log or time your own work" in section
    assert "has no reporter" in section
    anti_patterns = " ".join(guide.split("## Anti-patterns", 1)[1].split())
    assert "Do NOT log or time your own working time" in anti_patterns


def test_the_guide_teaches_what_needs_my_attention() -> None:
    guide = generate_setup_guide(fmt="generic")
    workflow = guide.split("### What needs my attention", 1)[1].split("\n### ", 1)[0]
    assert "`specivo_notifications()`" in workflow
    assert 'specivo_notifications(op="read", issue_ref="ACME-12")' in workflow


@pytest.mark.parametrize("fmt", ["claude", "cursor", "generic"])
def test_the_guide_teaches_mermaid_diagrams(fmt: str) -> None:
    guide = generate_setup_guide(fmt=fmt)
    assert "### Diagrams (Mermaid)" in guide
    assert "```mermaid" in guide


def test_the_connect_instructions_mention_mermaid() -> None:
    """Clients show the server instructions before any tool call, so diagrams are known up front."""
    assert "```mermaid" in (mcp.instructions or "")


def test_the_guide_teaches_ai_usage() -> None:
    guide = generate_setup_guide(fmt="generic")
    for name in ("specivo_log_ai_usage", "specivo_ai_usage"):
        assert f"`{name}(" in guide
    assert "### Log AI usage" in guide
    assert "You cannot see your own token counters" in guide
    assert "/cost" in guide
    for op in ("list", "update", "exclude"):
        assert f'op="{op}"' in guide
    assert "token counts" in guide.split("## Anti-patterns", 1)[1]


def _section(guide: str, heading: str) -> str:
    return " ".join(guide.split(heading, 1)[1].split("\n### ", 1)[0].split("\n## ", 1)[0].split())


def test_the_guide_teaches_the_start_of_work_mark() -> None:
    section = _section(generate_setup_guide(fmt="generic"), "### Start work on an issue")
    assert "specivo_context_pack(ref)" in section
    assert "status_id=<In Progress>, assigned_to_id=<you>" in section
    assert "marks the issue your agent session works on" in section
    assert "Do not start `specivo_timer` just to mark" in section


def test_the_guide_teaches_plans_as_relations() -> None:
    section = _section(generate_setup_guide(fmt="generic"), "### Record a plan")
    assert 'relation_type="precedes"' in section
    assert 'specivo_link(op="add", ref="wiki:ACME/<slug>"' in section
    assert "not the record" in section


def test_the_guide_teaches_commits_in_metadata() -> None:
    section = _section(generate_setup_guide(fmt="generic"), "### After committing")
    assert 'specivo_metadata(ref="ACME-12", key="commits", op="append"' in section
    assert "never into the description" in section


def test_the_anti_patterns_cover_the_rules_agents_get_wrong() -> None:
    anti_patterns = " ".join(generate_setup_guide(fmt="generic").split("## Anti-patterns", 1)[1].split())
    for rule in ("starting `specivo_timer`", "commit hashes", "issue keys into text", "planned order only on a page"):
        assert rule in anti_patterns, rule


def test_the_server_instructions_carry_the_short_version() -> None:
    instructions = mcp.instructions or ""
    assert "In Progress and assign yourself" in instructions
    assert "precedes relations" in instructions and "commits metadata" in instructions
