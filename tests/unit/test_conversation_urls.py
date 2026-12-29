"""The addresses of chats: one place writes them, for pages, notifications, search, the graph and the calendar."""

from __future__ import annotations

import pytest

from specivo.services.conversation_urls import chat_url, chat_url_of_ref

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("url", "wanted"),
    [
        (chat_url("ACME", 7), "/projects/ACME/conversations/chat/7/"),
        (chat_url("ACME", 7, 34), "/projects/ACME/conversations/chat/7/?at=34#p34"),
        (chat_url("ACME", 7, thread=2), "/projects/ACME/conversations/chat/7/?thread=2"),
        (chat_url_of_ref("chat:ACME/7"), "/projects/ACME/conversations/chat/7/"),
        (chat_url_of_ref("chat:ACME/7#p34"), "/projects/ACME/conversations/chat/7/?at=34#p34"),
        (chat_url_of_ref("meeting:ACME/7#p34"), ""),
        (chat_url_of_ref("chat:ACME"), ""),
        (chat_url_of_ref(""), ""),
    ],
)
def test_the_address_of_a_chat(url: str, wanted: str) -> None:
    assert url == wanted
