"""MCP tools that can use the standby and the operations eligible to read."""

# The empty selector means the tool has one operation, which is a read.
# Search switches sessions for its read stage only.
READ_REPLICA_TOOLS: dict[str, tuple[str, frozenset[str]]] = {
    "specivo_ai_usage_report": ("", frozenset()),
    "specivo_context_pack": ("", frozenset()),
    "specivo_conversation_people": ("op", frozenset({"list"})),
    "specivo_conversation_report": ("report", frozenset({"requests", "client_activity"})),
    "specivo_get_links": ("", frozenset()),
    "specivo_list_conversations": ("", frozenset()),
    "specivo_list_issues": ("", frozenset()),
    "specivo_list_meetings": ("", frozenset()),
    "specivo_list_wiki_pages": ("", frozenset()),
    "specivo_meeting_speakers": ("op", frozenset({"list"})),
    "specivo_read_conversation": ("", frozenset()),
    "specivo_read_transcript": ("", frozenset()),
    "specivo_resolve_refs": ("", frozenset()),
    "specivo_search": ("mode", frozenset({"hybrid", "keyword", "semantic"})),
    "specivo_series_speakers": ("op", frozenset({"list"})),
}
