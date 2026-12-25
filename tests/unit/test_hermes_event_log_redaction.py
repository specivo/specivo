"""The application and nginx cut Hermes receiver tokens in logged URLs."""

import logging

import pytest

from specivo.core.logging import install_feed_token_redaction, redact_feed_tokens
from tests.unit.test_nginx_config import _directives, _location
from tests.unit.test_nginx_feed_log import TOKEN, _log_path

pytestmark = pytest.mark.unit

_PATH = "/api/v1/hermes/events/"
_PREFIX = TOKEN[:8]


@pytest.mark.parametrize("suffix", ["", "/"])
def test_app_redaction_cuts_the_token_and_is_idempotent(suffix: str) -> None:
    line = f"POST /hidden{_PATH}{TOKEN}{suffix} HTTP/1.1"
    expected = f"POST /hidden{_PATH}{_PREFIX}...{suffix} HTTP/1.1"
    assert redact_feed_tokens(line) == expected
    assert redact_feed_tokens(expected) == expected


def test_uvicorn_access_line_reaches_the_handlers_redacted(caplog: pytest.LogCaptureFixture) -> None:
    install_feed_token_redaction()
    access = logging.getLogger("uvicorn.access")
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        access.info('%s - "%s %s HTTP/%s" %d', "203.0.113.5:4242", "POST", f"{_PATH}{TOKEN}/", "1.1", 200)
    assert TOKEN not in caplog.text
    assert f'"POST {_PATH}{_PREFIX}.../ HTTP/1.1"' in caplog.text


@pytest.mark.parametrize("suffix", ["", "/"])
def test_nginx_logs_only_the_token_prefix(suffix: str) -> None:
    assert _log_path(f"/hidden{_PATH}{TOKEN}{suffix}?x=1") == f"/hidden{_PATH}{_PREFIX}..."


def test_nginx_hermes_location_proxies_and_logs_only_critical_errors() -> None:
    body = _location("^~ ${STEALTH_PREFIX}" + _PATH)
    assert {
        "error_log /var/log/nginx/error.log crit;",
        "proxy_pass $upstream;",
        "proxy_set_header Host $host;",
        "proxy_set_header X-Forwarded-For $specivo_forwarded_for;",
        "proxy_set_header X-Forwarded-Proto $forwarded_proto;",
    } <= _directives(body)
