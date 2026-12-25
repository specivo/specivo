"""The refusal for a proposal decided already: one whole sentence per status, translated in every locale.

No database. The stored status (``accepted``, ``rejected``) used to be put into
"This proposal was already %(status)s", so a Thai reader saw an English word in
a Thai sentence. Each status now has its own msgid.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from specivo.core.exceptions import AppError
from specivo.core.i18n import activate, deactivate
from specivo.models.meeting_proposal import STATUS_ACCEPTED, STATUS_PROPOSED, STATUS_REJECTED
from specivo.services import meeting_proposal_accept

pytestmark = pytest.mark.unit

TRANSLATED = ("es", "fr", "ru", "th", "zh")
STATUS_WORDS = re.compile(r"accepted|rejected|decided|proposed", re.IGNORECASE)


@pytest.fixture
def lang() -> Iterator[None]:
    yield
    deactivate()


def _refusal(status: str) -> AppError:
    proposal = SimpleNamespace(status=status)
    with pytest.raises(AppError) as caught:
        meeting_proposal_accept._require_open(proposal)  # type: ignore[arg-type]
    return caught.value


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (STATUS_ACCEPTED, "This proposal was already accepted."),
        (STATUS_REJECTED, "This proposal was already rejected."),
        ("withdrawn", "This proposal was already decided."),
    ],
)
def test_english_refusal_is_one_sentence_per_status(lang: None, status: str, expected: str) -> None:
    activate("en")
    error = _refusal(status)
    assert error.code == "already_decided" and error.status_code == 409
    assert error.message == expected


def test_an_open_proposal_is_not_refused() -> None:
    meeting_proposal_accept._require_open(SimpleNamespace(status=STATUS_PROPOSED))  # type: ignore[arg-type]


@pytest.mark.parametrize("status", [STATUS_ACCEPTED, STATUS_REJECTED])
def test_thai_refusal_has_no_english_status_word(lang: None, status: str) -> None:
    activate("th")
    message = _refusal(status).message
    assert not STATUS_WORDS.search(message), message
    assert not re.search(r"[A-Za-z]", message), message
    assert "%(" not in message


@pytest.mark.parametrize("locale", TRANSLATED)
@pytest.mark.parametrize("status", [STATUS_ACCEPTED, STATUS_REJECTED, "withdrawn"])
def test_every_locale_translates_each_refusal(lang: None, locale: str, status: str) -> None:
    activate("en")
    english = _refusal(status).message
    activate(locale)
    translated = _refusal(status).message
    assert translated and translated != english
    assert not STATUS_WORDS.search(translated), translated


def test_the_statuses_say_different_things(lang: None) -> None:
    activate("th")
    assert _refusal(STATUS_ACCEPTED).message != _refusal(STATUS_REJECTED).message
