"""The conversations part of the agent setup guide (``specivo.mcp.docs``)."""

from __future__ import annotations

CONVERSATIONS_WORKFLOW = """### Conversations (toolset `conversations`)
Chats you may open.
1. `specivo_list_conversations(project_key)`, `specivo_read_conversation("chat:ACME/7")`.
2. Waiting for an answer: `specivo_conversation_requests(op="list", project_key)`; then `create_issue`,
   `link`, `assign` or `dismiss` with its `request_id`.
3. `specivo_conversation_report(project_key, report="client_activity")`: silent clients.
4. A bot stores messages with `specivo_ingest_messages`"""
