"""Refs of conversations: ``chat:ACME/7`` and ``mail:ACME/3``, parsed and written."""

import pytest

from specivo.conversations.access import ConversationKey, format_ref, parse_ref

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("chat:ACME/7", ConversationKey("chat", "ACME", 7)),
        ("mail:ACME/3", ConversationKey("email", "ACME", 3)),
        (" Chat:acme_2/12 ", ConversationKey("chat", "ACME_2", 12)),
    ],
)
def test_a_ref_names_a_kind_a_project_and_a_number(text: str, key: ConversationKey) -> None:
    assert parse_ref(text) == key
    assert parse_ref(format_ref(*key)) == key


@pytest.mark.parametrize(
    "text",
    [
        "",
        "chat:",
        "chat:ACME",
        "chat:ACME/",
        "chat:ACME/0",
        "chat:ACME/-1",
        "chat:ACME/07",
        "chat:ACME/7/8",
        "chat:ACME/7#p3",
        "chat:7/7",
        "chat:ACME/99999999999",
        "email:ACME/3",
        "meeting:ACME/7",
        "ACME/7",
        "chat:ACME/7\nchat:ACME/8",
    ],
)
def test_anything_else_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="chat:KEY"):
        parse_ref(text)


def test_a_meetings_conversation_has_no_ref() -> None:
    with pytest.raises(KeyError):
        format_ref("meeting", "ACME", 7)
