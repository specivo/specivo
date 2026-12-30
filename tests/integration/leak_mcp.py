"""Every MCP tool that reads meeting content, and every one that writes in the meetings area, as data.

Not a test module. ``test_mcp_meetings_leak_sweep.py`` calls each :data:`MCP_READS` entry as every reader of the
canary world that holds an API key and each :data:`MCP_WRITES` entry as the two service accounts of the
on-behalf-of sweep. ``test_leak_registry.py`` checks the tool names here against the tool registry of the server:
a tool of the meetings or knowledge toolsets, or one whose module handles meetings, that is neither here nor in
:data:`MCP_EXEMPT` (with a reason) fails the build.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from tests.integration.leak_world import CanaryWorld

#: The arguments, from the world the suite built (the canary world, or the chats of ``chat_leak_world``).
Args = Callable[[Any], dict[str, Any]]


@dataclass(frozen=True)
class McpRead:
    """One call of a tool: its arguments and what a reader who may open the meeting must see in the answer."""

    id: str
    tool: str
    args: Args
    shows: tuple[str, ...] = ()
    absent_for_all: bool = False
    #: Tokens like :data:`leak_harness.Surface.shows`; ``lit:`` for a literal.
    skip_readers: tuple[str, ...] = ()
    #: The call names the meeting's ref itself: its refusal may echo it, and must equal a missing meeting's.
    echoes_ref: bool = False
    #: The answer to somebody outside is the one they get once the restricted items are gone.
    like_without: bool = False


@dataclass(frozen=True)
class McpWrite:
    """One write call; the hidden agent is refused, the allowed one writes."""

    id: str
    tool: str
    args: Args
    ok_marker: str = ""
    #: What the refused call says; ``None``: any error that carries no canary.
    refusal: str | None = None
    #: The tool is refused for the allowed agent too (a person's act).
    allowed_refused: bool = False


def _ref(cw: CanaryWorld) -> str:
    return cw.meeting_ref


MCP_READS: tuple[McpRead, ...] = (
    McpRead("list_meetings", "specivo_list_meetings", lambda cw: {"project_key": cw.key}, ("title",)),
    McpRead(
        "show_meeting",
        "specivo_show_meeting",
        lambda cw: {"ref": _ref(cw), "include": ["participants", "speakers", "links", "agenda"]},
        ("title", "agenda", "guest"),
        echoes_ref=True,
    ),
    McpRead(
        "read_transcript",
        "specivo_read_transcript",
        lambda cw: {"ref": _ref(cw)},
        ("passage", "decision"),
        echoes_ref=True,
    ),
    McpRead(
        "read_transcript.passage",
        "specivo_read_transcript",
        lambda cw: {"ref": f"{_ref(cw)}#p1"},
        ("passage",),
        echoes_ref=True,
    ),
    McpRead(
        "meeting_proposals.list",
        "specivo_meeting_proposals",
        lambda cw: {"ref": _ref(cw), "op": "list"},
        ("proposal",),
        echoes_ref=True,
    ),
    McpRead(
        "show_meeting.proposals",
        "specivo_show_meeting",
        lambda cw: {"ref": _ref(cw), "include": ["proposals"]},
        ("proposal",),
        echoes_ref=True,
    ),
    McpRead(
        "meeting_speakers.list", "specivo_meeting_speakers", lambda cw: {"ref": _ref(cw)}, ("speaker",), echoes_ref=True
    ),
    McpRead(
        "read_conversation",
        "specivo_read_conversation",
        lambda cw: {"ref": _ref(cw)},
        ("passage", "decision"),
        echoes_ref=True,
    ),
    McpRead(
        "meeting_speech.status",
        "specivo_meeting_speech",
        lambda cw: {"ref": _ref(cw), "op": "status"},
        ("lit:Can start",),
        echoes_ref=True,
    ),
    # op='forget' writes only on the project-visible series (its REST twin is exempt in leak_writes).
    McpRead(
        "series_speakers.list",
        "specivo_series_speakers",
        lambda cw: {"project_key": cw.key, "series_id": cw.series_id},
        ("lit:Remembered speakers of series",),
    ),
    McpRead("decisions.list", "specivo_decisions", lambda cw: {"project_key": cw.key, "op": "list"}, ("open",)),
    McpRead(
        "decisions.get",
        "specivo_decisions",
        lambda cw: {"project_key": cw.key, "op": "get", "number": cw.decision_number},
        ("open", "title"),
    ),
    McpRead(
        "glossary.get",
        "specivo_glossary",
        lambda cw: {"project_key": cw.key, "op": "get", "concept": str(cw.concept_id)},
        ("lit:Single sign-on",),
    ),
    McpRead(
        "knowledge_report",
        "specivo_knowledge_report",
        lambda cw: {"project_key": cw.key, "rules": ["action_item_without_issue"]},
        ("action",),
    ),
    McpRead(
        "who_knows",
        "specivo_who_knows",
        lambda cw: {"project_key": cw.key, "ref": cw.issue_ref, "include_assignee": False},
        ("ref",),
    ),
    McpRead("get_links.issue", "specivo_get_links", lambda cw: {"ref": cw.issue_ref, "depth": 2}, ("title",)),
    McpRead("get_links.meeting", "specivo_get_links", lambda cw: {"ref": _ref(cw)}, ("title",), echoes_ref=True),
    McpRead("context_pack", "specivo_context_pack", lambda cw: {"ref": cw.issue_ref}, ("passage",)),
    McpRead(
        "resolve_refs",
        "specivo_resolve_refs",
        lambda cw: {"refs": [_ref(cw), cw.issue_ref]},
        ("lit:" + "meeting:",),
        echoes_ref=True,
    ),
    McpRead(
        "search.canary",
        "specivo_search",
        lambda cw: {"query": "CANARY", "project_key": cw.key, "mode": "keyword"},
        ("title",),
    ),
    McpRead(
        "search.semantic",
        "specivo_search",
        lambda cw: {"query": "CANARY", "project_key": cw.key, "mode": "semantic"},
        absent_for_all=True,
    ),
    McpRead(
        "search.control",
        "specivo_search",
        lambda cw: {"query": "OPENMARK-91c2", "project_key": cw.key, "mode": "keyword"},
        ("open",),
    ),
    McpRead(
        "search.expand",
        "specivo_search",
        lambda cw: {"query": "OPENMARK-91c2", "project_key": cw.key, "mode": "keyword", "expand": 1},
        ("open", "title"),
    ),
    McpRead(
        "agenda",
        "specivo_agenda",
        lambda cw: {"since": "2026-11-29", "until": "2026-12-02", "kinds": ["meeting", "request"]},
        ("title",),
    ),
    McpRead(
        "notifications",
        "specivo_notifications",
        lambda cw: {"op": "list", "state": "all"},
        ("title",),
        skip_readers=("author",),
    ),
    McpRead("show_issue", "specivo_show_issue", lambda cw: {"issue_ref": cw.issue_ref}, ("open",)),
    McpRead("read_wiki", "specivo_read_wiki", lambda cw: {"project_key": cw.key, "slug": cw.wiki_slug}, ("open",)),
    McpRead(
        "read_wiki_section",
        "specivo_read_wiki_section",
        lambda cw: {"project_key": cw.key, "slug": cw.wiki_slug, "heading": "Overview"},
        ("open",),
    ),
)

MCP_WRITES: tuple[McpWrite, ...] = (
    McpWrite(
        "meeting_proposals.propose",
        "specivo_meeting_proposals",
        lambda cw: {
            "ref": _ref(cw),
            "op": "propose",
            "items": [{"kind": "action_item", "payload": {"text": "Agent proposal"}, "passage_numbers": [3]}],
        },
    ),
    McpWrite(
        "meeting_proposals.accept",
        "specivo_meeting_proposals",
        lambda cw: {"ref": _ref(cw), "op": "accept", "proposal_id": cw.proposal_id},
        allowed_refused=True,
    ),
    McpWrite(
        "meeting_proposals.reject",
        "specivo_meeting_proposals",
        lambda cw: {"ref": _ref(cw), "op": "reject", "proposal_id": cw.proposal_id},
        allowed_refused=True,
    ),
    # No speech connection in the canary world: the allowed agent passes every access check, then the switch refuses.
    McpWrite(
        "meeting_speech.transcribe",
        "specivo_meeting_speech",
        lambda cw: {"ref": _ref(cw), "op": "transcribe"},
        allowed_refused=True,
    ),
    McpWrite("update_meeting", "specivo_update_meeting", lambda cw: {"ref": _ref(cw), "notes": "Changed by an agent"}),
    McpWrite(
        "import_transcript",
        "specivo_import_transcript",
        lambda cw: {
            "ref": _ref(cw),
            "content": "Alex Kim: Agent line.\n",
            "dry_run": False,
            "mode": "append",
            "force_redactions": True,
        },
        # The canary transcript has redactions: only an instance administrator in a browser imports over them.
        allowed_refused=True,
    ),
    McpWrite(
        "meeting_speakers.map",
        "specivo_meeting_speakers",
        lambda cw: {"ref": _ref(cw), "op": "map", "label": "Alex Kim", "nobody": True},
    ),
    McpWrite(
        "edit_passage",
        "specivo_edit_passage",
        lambda cw: {"ref": _ref(cw), "number": 2, "op": "edit", "text": "Edited by an agent."},
    ),
    McpWrite(
        "link_passage.link",
        "specivo_link_passage",
        lambda cw: {"ref": _ref(cw), "op": "link", "number": 3, "other_ref": cw.issue2_ref, "link_type": "action_for"},
    ),
    McpWrite(
        "link_passage.decision",
        "specivo_link_passage",
        lambda cw: {
            "ref": _ref(cw),
            "op": "decision",
            "number": 4,
            "title": "Agent decision",
            "statement": "Decided by an agent.",
        },
    ),
    McpWrite(
        "decisions.create_from_meeting",
        "specivo_decisions",
        lambda cw: {
            "project_key": cw.key,
            "op": "create",
            "title": "Agent decision by ref",
            "statement": "Decided.",
            "source": f"{_ref(cw)}#p3",
        },
    ),
    McpWrite(
        "dismiss_finding",
        "specivo_dismiss_finding",
        lambda cw: {
            "project_key": cw.key,
            "rule": "action_item_without_issue",
            "ref": f"action_item:{cw.key}/{cw.action_item_id}",
        },
    ),
    McpWrite(
        "create_meeting.outside",
        "specivo_create_meeting",
        lambda cw: {
            "project_key": cw.key,
            "title": "Agent restricted meeting",
            "starts_at": "2026-12-04T10:00",
            "timezone": "Asia/Bangkok",
            "visibility": "participants",
            "participants": [cw.world.user("participant").login],
        },
        refusal="may not make this change",
        allowed_refused=True,
    ),
)


@dataclass(frozen=True)
class McpResource:
    """An MCP resource, resource template or prompt; the sweep reads it as every reader with a key.

    ``id`` is what the server lists (a resource's URI, a template's URI template, a prompt's name); ``uri`` the
    resource read (a template filled in), ``arguments`` a prompt's.
    """

    id: str
    kind: Literal["resource", "template", "prompt"]
    uri: str = ""
    arguments: dict[str, str] | None = None
    #: A text every reader gets: the positive control.
    shows: str = ""
    note: str = ""


MCP_RESOURCES: tuple[McpResource, ...] = (
    McpResource(
        "specivo://docs/agent-setup",
        "resource",
        "specivo://docs/agent-setup",
        shows="specivo_list_meetings",
        note="the setup guide, built from the tool registry and the docs modules: no project data",
    ),
    McpResource(
        "specivo://docs/tools/{name}",
        "template",
        "specivo://docs/tools/specivo_show_meeting",
        shows="specivo_show_meeting",
        note="one tool's help: no project data",
    ),
)

#: Tools near the area that serve no meeting content or write nothing in it, with the reason.
_CHATS = "chats, not meetings: swept with members and outsiders in "
MCP_EXEMPT: dict[str, str] = {
    "specivo_list_conversations": f"{_CHATS}test_mcp_conversations.py",
    "specivo_conversation_people": f"{_CHATS}test_mcp_conversations.py",
    "specivo_conversation_requests": f"{_CHATS}test_mcp_conversation_requests.py",
    "specivo_conversation_report": f"{_CHATS}test_mcp_conversation_requests.py",
    "specivo_ingest_messages": f"{_CHATS}test_mcp_conversation_ingest.py",
    "specivo_link": "writes graph edges between issues and pages; a meeting is not a target (refused as not found, see MCP_WRITES link_passage)",  # noqa: E501
    "specivo_link_suggestion": "needs an embedding model; no meeting feature uses one in 0.18",
}
