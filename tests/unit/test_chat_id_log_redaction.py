"""The application and nginx leave the id of a chat out of logged URLs: it can be a phone number."""

import pytest

from specivo.core.logging import redact_feed_tokens
from tests.unit.test_nginx_config import _directives, _location
from tests.unit.test_nginx_feed_log import _log_path

pytestmark = pytest.mark.unit

_BASE = "/hidden/api/v1/conversation-sources/7/chats/"


@pytest.mark.parametrize("tail", ["/", "/events/", "/cursor/", ""])
def test_a_chat_id_is_not_logged(tail: str) -> None:
    line = f'"PUT {_BASE}66800000000%40c.us{tail} HTTP/1.1"'
    expected = f'"PUT {_BASE}...{tail} HTTP/1.1"'
    assert redact_feed_tokens(line) == expected
    assert redact_feed_tokens(expected) == expected
    assert _log_path(f"{_BASE}66800000000%40c.us{tail}?x=1") == f"{_BASE}...{tail}"


def test_the_list_of_chats_is_logged_as_it_is() -> None:
    assert redact_feed_tokens(f"GET {_BASE} HTTP/1.1") == f"GET {_BASE} HTTP/1.1"
    assert _log_path(_BASE) == _BASE


def test_an_upstream_error_does_not_log_the_path() -> None:
    body = _location("^~ ${STEALTH_PREFIX}/api/v1/conversation-sources/")
    assert {"error_log /var/log/nginx/error.log crit;", "proxy_pass $upstream;"} <= _directives(body)
