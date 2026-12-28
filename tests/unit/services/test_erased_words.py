"""Finding an erased person's words in texts others wrote, and the key that stands for their account."""

from __future__ import annotations

import pytest

from specivo.conversations.services.erasure_blocks import account_key
from specivo.core.config import get_settings
from specivo.services.erased_words import ErasedWords
from specivo.services.passage_link_service import escape_markdown

pytestmark = pytest.mark.unit

SAID = "The *gate* code is 7731, ask @sam (harbour office)"
SHORT = "Yes."


def _quoted(*lines: str) -> str:
    return "\n>\n".join(f"> {escape_markdown(line)}" for line in lines)


@pytest.mark.parametrize(
    ("text", "left"),
    [
        (SAID, "[erased]"),
        (f"  {SAID.upper()} \n", "[erased]"),
        (_quoted(SAID), "[erased]"),
        (f"Intro\n\n{_quoted(SAID)}\n\nBye", "Intro\n\n> [erased]\n\nBye"),
        (f"They said: {SAID} and left.", "They said: [erased] and left."),
        (_quoted(SHORT, "No, never at all."), "> [erased]\n>\n> No, never at all."),
        ("> The \\*gate\\* code is…", "> [erased]"),
        ("Yes. We do it on Monday.", "Yes. We do it on Monday."),
        ("Nothing of theirs is here.", "Nothing of theirs is here."),
        ("", ""),
        (None, None),
    ],
)
def test_copies_go_and_the_rest_stays(text: str | None, left: str | None) -> None:
    assert ErasedWords([SAID, SHORT]).clean(text) == left


def test_a_message_of_several_lines_is_found_quoted_and_not() -> None:
    said = "First we open the gate\nok\nthen we call the harbour"
    words = ErasedWords([said])
    assert words.clean(f"a\n{said}\nb") == "a\n[erased]\nb"
    quoted = "\n".join(f"> {line}" for line in said.splitlines())
    assert words.clean(f"a\n{quoted}\nb") == "a\n> [erased]\nb"


def test_a_quote_line_that_joins_two_people_loses_only_the_person() -> None:
    text = "> We start at noon today. The gate is shut again. Fine with me then."
    assert ErasedWords(["The gate is shut again."]).clean(text) == (
        "> We start at noon today. [erased] Fine with me then."
    )


def test_a_title_made_of_the_beginning() -> None:
    words = ErasedWords([SAID])
    assert words.clean_title("The *gate* code is 7731…") == "[erased]"
    assert words.clean_title("The") == "The"
    assert words.clean_title("Open the gate") == "Open the gate"


def test_every_string_of_a_json_value() -> None:
    payload = {"issue": {"id": 7, "description": f"> {SAID}", "tags": [SAID, None, True]}}
    assert ErasedWords([SAID]).clean_json(payload) == {
        "issue": {"id": 7, "description": "[erased]", "tags": ["[erased]", None, True]}
    }


def test_no_words_change_nothing() -> None:
    assert ErasedWords([" ", ""]).clean("  text ") == "  text "


def test_the_account_key_needs_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    key = account_key(1, "501")
    assert len(key) == 64 and key == account_key(1, "501") and "501" != key
    assert len({key, account_key(2, "501"), account_key(1, "502"), account_key(15, "01")}) == 4
    monkeypatch.setattr(get_settings(), "secret_key", "another-secret-key-of-more-than-32-bytes")
    assert account_key(1, "501") != key
