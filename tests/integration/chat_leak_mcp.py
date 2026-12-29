"""Every MCP tool that can tell of a restricted chat, as data, and why each other tool cannot.

Not a test module. ``test_mcp_conversation_leaks.py`` calls :data:`MCP_READS` as every reader of ``chat_leak_world``
that holds a key, and :data:`MCP_WRITES` as people outside. ``test_chat_leak_registry.py`` checks the names against
the tool registry of the server.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from tests.integration.leak_mcp import McpRead, McpWrite

#: Each is also compared with what the reader gets once the chats are gone.
_read = partial(McpRead, like_without=True)


def _requests(op: str, **more: Any) -> dict[str, Any]:
    return {"op": op, **more}


MCP_READS: tuple[McpRead, ...] = (
    _read(
        "list_conversations",
        "specivo_list_conversations",
        lambda cw: {"project_key": cw.key},
        ("title", "second", "client", "open"),
    ),
    _read(
        "read_conversation",
        "specivo_read_conversation",
        lambda cw: {"ref": cw.item_ref},
        ("message", "transcript", "filename", "participant"),
        echoes_ref=True,
    ),
    _read(
        "read_conversation.message",
        "specivo_read_conversation",
        lambda cw: {"ref": f"{cw.item_ref}#p1"},
        ("message",),
        echoes_ref=True,
    ),
    _read(
        "read_conversation.thread",
        "specivo_read_conversation",
        lambda cw: {"ref": cw.item_ref, "thread": cw.ids["topic"]},
        ("lit:Never mind.",),
        echoes_ref=True,
    ),
    _read(
        "conversation_people",
        "specivo_conversation_people",
        lambda cw: {"ref": cw.item_ref},
        ("speaker", "participant"),
        echoes_ref=True,
    ),
    _read(
        "requests.project",
        "specivo_conversation_requests",
        lambda cw: _requests("list", project_key=cw.key, status="open"),
        ("ref", "participant"),
    ),
    _read(
        "requests.dismissed",
        "specivo_conversation_requests",
        lambda cw: _requests("list", project_key=cw.key, status="dismissed"),
        ("reason",),
    ),
    _read("requests.mine", "specivo_conversation_requests", lambda _cw: _requests("list"), ("ref", "participant")),
    _read(
        "requests.of_chat",
        "specivo_conversation_requests",
        lambda cw: _requests("list", project_key=cw.key, ref=cw.item_ref),
        ("participant",),
        echoes_ref=True,
    ),
    _read(
        "requests.suggestions",
        "specivo_conversation_requests",
        lambda cw: _requests("suggestions", ref=cw.item_ref),
        ("lit:needs no reply",),
        echoes_ref=True,
    ),
    _read(
        "report.requests",
        "specivo_conversation_report",
        lambda cw: {"project_key": cw.key, "report": "requests"},
        ("lit:ACME Retail",),
    ),
    # A client all of whose chats are hidden is left out, on purpose, so the answer depends on the chats: see the
    # surface reports.client_activity.
    McpRead(
        "report.client_activity",
        "specivo_conversation_report",
        lambda cw: {"project_key": cw.key, "report": "client_activity"},
        ("lit:ACME Retail",),
    ),
    _read("show_issue", "specivo_show_issue", lambda cw: {"issue_ref": cw.ids["issue"]}, ("open", "title", "message")),
    _read(
        "read_wiki",
        "specivo_read_wiki",
        lambda cw: {"project_key": cw.key, "slug": cw.ids["wiki"]},
        ("open", "title", "message"),
    ),
    # One section of the page's own text, without what links to the page: nobody is shown a chat there.
    _read(
        "read_wiki_section",
        "specivo_read_wiki_section",
        lambda cw: {"project_key": cw.key, "slug": cw.ids["wiki"], "heading": "Overview"},
        ("open",),
    ),
    _read("context_pack", "specivo_context_pack", lambda cw: {"ref": cw.ids["issue"]}, ("message",)),
    _read("get_links.issue", "specivo_get_links", lambda cw: {"ref": cw.ids["issue"], "depth": 2}, ("title",)),
    _read("get_links.chat", "specivo_get_links", lambda cw: {"ref": cw.item_ref}, ("title",), echoes_ref=True),
    _read("get_links.client", "specivo_get_links", lambda _cw: {"ref": "client:acme-retail"}, ("title",)),
    _read(
        "get_links.path",
        "specivo_get_links",
        lambda cw: {"ref": cw.ids["issue"], "to": cw.item_ref},
        ("title",),
        echoes_ref=True,
    ),
    _read(
        "who_knows",
        "specivo_who_knows",
        lambda cw: {"project_key": cw.key, "ref": cw.ids["issue"], "include_assignee": False},
        ("ref",),
    ),
    _read(
        "resolve_refs",
        "specivo_resolve_refs",
        lambda cw: {"refs": [cw.item_ref, cw.ids["issue"]]},
        ("lit:/conversations/chat/1/",),
        echoes_ref=True,
    ),
    _read(
        "search",
        "specivo_search",
        lambda cw: {"query": "CHATMARK", "project_key": cw.key, "mode": "keyword"},
        ("title", "message"),
    ),
    _read(
        "search.chats",
        "specivo_search",
        lambda cw: {"query": "CHATMARK", "project_key": cw.key, "mode": "keyword", "scope": "chats"},
        ("title",),
    ),
    _read(
        "search.expand",
        "specivo_search",
        lambda cw: {"query": "OPENMARK-91c2", "project_key": cw.key, "mode": "keyword", "expand": 1},
        ("open", "title"),
    ),
    _read(
        "agenda",
        "specivo_agenda",
        lambda cw: {"since": cw.fields()["since"], "until": cw.fields()["until"], "kinds": ["request"]},
        ("ref",),
    ),
    _read("notifications", "specivo_notifications", lambda _cw: {"op": "list", "state": "all"}, ("title",)),
)

#: Ids are only valid in the project named with them: the refusal is the one for a request nobody has.
MCP_WRITES: tuple[McpWrite, ...] = (
    McpWrite(
        "people.map",
        "specivo_conversation_people",
        lambda cw: {"ref": cw.item_ref, "op": "map", "speaker_id": cw.ids["speaker"], "nobody": True},
    ),
    McpWrite("mark", "specivo_conversation_requests", lambda cw: _requests("mark", ref=cw.item_ref, number=4)),
    McpWrite(
        "assign",
        "specivo_conversation_requests",
        lambda cw: _requests("assign", project_key=cw.key, request_id=cw.ids["request"], assignee="me"),
    ),
    McpWrite(
        "dismiss",
        "specivo_conversation_requests",
        lambda cw: _requests("dismiss", project_key=cw.key, request_id=cw.ids["request"]),
    ),
    McpWrite(
        "reopen",
        "specivo_conversation_requests",
        lambda cw: _requests("reopen", project_key=cw.key, request_id=cw.ids["dismissed"]),
    ),
    McpWrite(
        "link",
        "specivo_conversation_requests",
        lambda cw: _requests("link", project_key=cw.key, request_id=cw.ids["request"], other_ref=cw.ids["issue"]),
    ),
    McpWrite(
        "create_issue",
        "specivo_conversation_requests",
        lambda cw: _requests(
            "create_issue",
            project_key=cw.key,
            request_id=cw.ids["request"],
            subject="Look at the export",
            tracker=str(cw.ids["tracker"]),
        ),
    ),
    McpWrite(
        "suggest",
        "specivo_conversation_requests",
        lambda cw: _requests(
            "suggest",
            ref=cw.item_ref,
            items=[{"kind": "no_reply_needed", "passage_numbers": [6], "quote": "Can you look at it"}],
        ),
    ),
    McpWrite(
        "accept_suggestion",
        "specivo_conversation_requests",
        lambda cw: _requests("accept_suggestion", ref=cw.item_ref, suggestion_id=cw.ids["suggestion"]),
    ),
    McpWrite(
        "reject_suggestion",
        "specivo_conversation_requests",
        lambda cw: _requests("reject_suggestion", ref=cw.item_ref, suggestion_id=cw.ids["suggestion"]),
    ),
)

_ISSUES = "issues, their fields and their comments: a chat adds a link to an issue, never a word"
_WIKI = "text of wiki pages: a chat adds a link to a page, never a word"
_GRAPH = "links between issues and pages; what it says of a chat's ref: test_conversation_leak_refs.py"
_SETUP = "names and settings of the project or the account"

MCP_EXEMPT: dict[str, str] = {
    "specivo_agent_session": "the trail of a write can name a chat: test_conversation_leak_agent_steps.py",
    "specivo_ingest_messages": "a bot's own source, found by its account (test_mcp_conversation_ingest.py)",
    **dict.fromkeys(
        (
            "specivo_add_comment", "specivo_create_issue", "specivo_edit_description", "specivo_issue_development",
            "specivo_list_comments", "specivo_list_issues", "specivo_move_issue", "specivo_reschedule",
            "specivo_update_issue", "specivo_metadata", "specivo_log_time", "specivo_timer", "specivo_tag",
            "specivo_list_relations",
        ),
        _ISSUES,
    ),
    **dict.fromkeys(
        (
            "specivo_append_wiki", "specivo_create_wiki", "specivo_delete_wiki", "specivo_edit_wiki",
            "specivo_list_wiki_pages", "specivo_replace_wiki_section", "specivo_restore_wiki",
            "specivo_update_wiki_metadata",
        ),
        _WIKI,
    ),
    **dict.fromkeys(
        ("specivo_add_relation", "specivo_remove_relation", "specivo_link", "specivo_link_suggestion"), _GRAPH
    ),
    **dict.fromkeys(
        (
            "specivo_list_lookups", "specivo_list_members", "specivo_list_metadata_schemas", "specivo_list_projects",
            "specivo_list_sprints", "specivo_list_tags", "specivo_list_versions", "specivo_setup_guide",
            "specivo_whoami",
        ),
        _SETUP,
    ),
    **dict.fromkeys(
        ("specivo_decisions", "specivo_glossary", "specivo_knowledge_report", "specivo_dismiss_finding"),
        "decisions, concepts and findings have sources in meetings, issues and pages, none in a chat",
    ),
}  # fmt: skip

#: Whole toolsets about other things, whose tools are swept elsewhere or hold no text of anybody's conversation.
EXEMPT_TOOLSETS: dict[str, str] = {
    "ai-spend": "money and tokens spent on AI",
    "admin": "tags and metadata schemas",
    "recurring": "recurring issues",
    "planning": "sprints and versions",
    "meetings": "take meeting refs only; swept in test_mcp_meetings_leak_sweep.py",
}
