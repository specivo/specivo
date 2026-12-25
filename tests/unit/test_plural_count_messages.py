"""Counts in messages take the plural form of the active locale."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment

from specivo.core.i18n import activate, deactivate, gettext, ngettext
from specivo.services import external_images
from specivo.services.external_images import parse_sites
from specivo.services.inbound_mail import settings_admin

SOURCE_PAGE = Path(__file__).parents[2] / "specivo/templates/themes/default/pages/admin/inbound_mail_source.html"


@pytest.fixture
def russian():
    activate("ru")
    yield
    deactivate()


def _hidden_errors(hidden: int) -> str:
    bad = " ".join(f"bad{i}" for i in range(external_images.MAX_ERRORS_SHOWN + hidden))
    return parse_sites(bad).errors[-1]


@pytest.mark.parametrize(
    ("hidden", "message"), [(1, "1 more entry is not a site."), (5, "5 more entries are not sites.")]
)
def test_the_hidden_bad_entries_are_counted_in_english(hidden: int, message: str) -> None:
    assert _hidden_errors(hidden) == message


@pytest.mark.parametrize(
    ("hidden", "word"),
    [(1, "запись — не сайт"), (3, "записи — не сайты"), (5, "записей — не сайты"), (11, "записей — не сайты")],
)
@pytest.mark.usefixtures("russian")
def test_the_hidden_bad_entries_are_counted_in_russian(hidden: int, word: str) -> None:
    assert _hidden_errors(hidden) == f"Ещё {hidden} {word}."


@pytest.mark.parametrize(("retention", "word"), [(1, "день"), (21, "день"), (32, "дня"), (35, "дней")])
@pytest.mark.usefixtures("russian")
def test_the_lifetime_error_names_the_log_retention_in_days(
    monkeypatch: pytest.MonkeyPatch, retention: int, word: str
) -> None:
    monkeypatch.setattr(settings_admin, "get_settings", lambda: SimpleNamespace(mail_in_log_retention_days=retention))
    error = settings_admin._ttl_error(retention)
    assert error is not None
    assert f"MAIL_IN_LOG_RETENTION_DAYS, {retention} {word})" in error


@pytest.mark.parametrize(("days", "word"), [(1, "день."), (2, "дня."), (21, "день."), (30, "дней.")])
@pytest.mark.usefixtures("russian")
def test_the_source_page_says_the_raw_retention_in_days(days: int, word: str) -> None:
    source = SOURCE_PAGE.read_text(encoding="utf-8")
    block = re.search(r"\{% trans days=raw_retention_days %\}.*?\{% endtrans %\}", source, re.S)
    assert block is not None
    env = Environment(extensions=["jinja2.ext.i18n"], autoescape=True)
    env.install_gettext_callables(gettext, ngettext)  # type: ignore[attr-defined]
    text = env.from_string(block.group(0)).render(raw_retention_days=days)
    assert f"через {days} {word}" in text
