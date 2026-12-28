"""Finding an erased person's words in texts others wrote, and the key that stands for their account."""

from __future__ import annotations

import time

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
        (f"  {SAID.upper()} \n", "  [erased] \n"),
        (_quoted(SAID), "> [erased]"),
        (f"Intro\n\n{_quoted(SAID)}\n\nBye", "Intro\n\n> [erased]\n\nBye"),
        (f"They said: {SAID} and left.", "They said: [erased] and left."),
        ("Yes. We do it on Monday.", "Yes. We do it on Monday."),
        # Short words are anybody's: a comment that says just the same stays, so does somebody else's quote.
        (SHORT, SHORT),
        (_quoted(SHORT), _quoted(SHORT)),
        ("> Ask @sam", "> Ask @sam"),
        ("Nothing of theirs is here.", "Nothing of theirs is here."),
        ("", ""),
        (None, None),
    ],
)
def test_copies_go_and_the_rest_stays(text: str | None, left: str | None) -> None:
    assert ErasedWords([SAID, SHORT]).clean(text) == left


@pytest.mark.parametrize(
    ("text", "left"),
    [
        (_quoted(SHORT, "No, never at all."), "> [erased]\n>\n> No, never at all."),
        ("> The \\*gate\\* code is…", "> [erased]"),
        ("> code is 7731, ask", "> [erased]"),
        # The excerpt starts inside one passage, goes on with somebody else's and is cut inside the next.
        ("> (harbour office) Fine with me. The \\*gate\\* co…", "> [erased] Fine with me. [erased]…"),
        ("> We start at noon. Yes. Fine.", "> We start at noon. Yes. Fine."),
    ],
)
def test_a_quote_known_to_be_of_these_words(text: str, left: str) -> None:
    assert ErasedWords([SAID, SHORT]).clean(text, quoted=True) == left


def test_a_message_of_several_lines_is_found_quoted_and_not() -> None:
    said = "First we open the gate\nok\nthen we call the harbour"
    words = ErasedWords([said])
    assert words.clean(f"a\n{said}\nb") == "a\n[erased]\nb"
    quoted = "\n".join(f"> {line}" for line in said.splitlines())
    assert words.clean(f"a\n{quoted}\nb") == "a\n> [erased]\nb"


def test_a_message_that_quotes_is_found() -> None:
    said = "> Is the gate shut?\nIt is shut since Monday"
    copy = "\n".join(f"> {escape_markdown(line)}" for line in said.splitlines())
    assert ErasedWords([said]).clean(copy) == "> \\> [erased]"


def test_letters_that_fold_into_two() -> None:
    assert ErasedWords(["Die Straße am Hafen ist gesperrt"]).clean("x DIE STRASSE AM HAFEN IST GESPERRT y") == (
        "x [erased] y"
    )


def test_a_title_made_of_the_beginning() -> None:
    words = ErasedWords([SAID])
    assert words.clean_title("The *gate* code is 7731…") == "[erased]"
    assert words.clean_title("The") == "The"
    assert words.clean_title("Open the gate") == "Open the gate"


def test_no_words_change_nothing() -> None:
    assert ErasedWords([" ", ""]).clean("  text ") == "  text "


def test_a_message_cannot_make_the_search_run_long() -> None:
    """The person chose the words: nothing they write may take more than time in proportion to it."""
    hostile = [f"{'> ' * 3000}end", "a" * 4000 + "b", ("ab" * 2000) + "c", "\\>" * 2000]
    text = "\n".join(f"> {'> ' * 3000}{'a' * 4000} {'ab' * 2000}" for _line in range(3))
    started = time.process_time()
    words = ErasedWords(hostile)
    words.clean(text, quoted=True)
    words.clean_title(text[:255])
    assert time.process_time() - started < 5


def test_the_account_key_needs_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    key = account_key(1, "501")
    assert len(key) == 64 and key == account_key(1, "501") and "501" != key
    assert len({key, account_key(2, "501"), account_key(1, "502"), account_key(15, "01")}) == 4
    monkeypatch.setattr(get_settings(), "secret_key", "another-secret-key-of-more-than-32-bytes")
    assert account_key(1, "501") != key
