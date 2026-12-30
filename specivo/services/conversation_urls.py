"""Where the pages of chats are: the one place that writes their addresses.

Every address is without the instance's path prefix, as ``entity_link_types.meeting_url``
gives it: whoever prints one adds the prefix (``| prefixed`` in a template,
``core.app_url`` elsewhere).

A message is named twice: ``?at=34`` makes the server show the messages around
number 34, also without JavaScript, and ``#p34`` is its anchor in that page.
"""

from __future__ import annotations

from urllib.parse import urlencode


def list_url(project_key: str) -> str:
    """The project's chats."""
    return f"/projects/{project_key}/conversations/"


def chat_url(project_key: str, number: int, message: int | None = None, *, thread: int | None = None) -> str:
    """Chat *number* of the project, at *message*; with *thread*, only the messages of that thread."""
    base = f"{list_url(project_key)}chat/{number}/"
    query = {name: value for name, value in (("thread", thread), ("at", message)) if value is not None}
    anchor = f"#p{message}" if message is not None else ""
    return base + (f"?{urlencode(query)}" if query else "") + anchor


def requests_url(project_key: str | None = None) -> str:
    """The inbox of the project's client requests; without a project, of those assigned to the reader everywhere."""
    return f"/projects/{project_key}/conversation-requests/" if project_key else "/my/conversation-requests/"


def request_report_url(project_key: str) -> str:
    return f"/projects/{project_key}/reports/conversation-requests/"


def client_activity_url(project_key: str) -> str:
    return f"/projects/{project_key}/reports/client-activity/"


def chat_url_of_ref(ref: str) -> str:
    """The page of ``chat:ACME/7`` or, at message 34, of ``chat:ACME/7#p34``; "" for anything else."""
    name, _hash, anchor = ref.partition("#")
    kind, _colon, place = name.partition(":")
    key, _slash, number = place.rpartition("/")
    if kind != "chat" or not key or not number.isdigit():
        return ""
    message = int(anchor[1:]) if anchor.startswith("p") and anchor[1:].isdigit() else None
    return chat_url(key, int(number), message)
