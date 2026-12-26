"""An HTTP mail source URL carries its token in the path: logs keep only its first 8 characters.

The same redaction as a calendar feed URL, in the app's log filter and in
nginx (the access log map, and a location that writes only critical errors,
since an upstream error line holds the whole request line).
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from specivo.core.logging import install_feed_token_redaction, redact_feed_tokens
from tests.unit.test_nginx_feed_log import _log_path

pytestmark = pytest.mark.unit

_CONF = Path(__file__).resolve().parents[2] / "nginx" / "default.conf"
TOKEN = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcde"


def test_the_app_log_cuts_the_source_token() -> None:
    line = f'203.0.113.5 - "POST /hidden/api/v1/mail/inbound/{TOKEN}/ HTTP/1.1" 202'
    assert redact_feed_tokens(line) == '203.0.113.5 - "POST /hidden/api/v1/mail/inbound/AbCdEfGh.../ HTTP/1.1" 202'
    bare = f"POST /api/v1/mail/inbound/{TOKEN} 404"
    assert redact_feed_tokens(bare) == "POST /api/v1/mail/inbound/AbCdEfGh... 404"
    # Redacting twice (the filter sits on the logger and on its handlers) changes nothing more.
    assert redact_feed_tokens(redact_feed_tokens(line)) == redact_feed_tokens(line)
    feed = f"GET /calendar/feeds/{TOKEN}.ics"
    assert redact_feed_tokens(redact_feed_tokens(feed)) == "GET /calendar/feeds/AbCdEfGh....ics"


def test_a_uvicorn_access_line_reaches_the_handlers_redacted(caplog: pytest.LogCaptureFixture) -> None:
    install_feed_token_redaction()
    access = logging.getLogger("uvicorn.access")
    previous = access.level
    access.setLevel(logging.INFO)
    try:
        with caplog.at_level(logging.INFO, logger="uvicorn.access"):
            access.info(
                '%s - "%s %s HTTP/%s" %d', "203.0.113.5:4242", "POST", f"/api/v1/mail/inbound/{TOKEN}/", "1.1", 202
            )
    finally:
        access.setLevel(previous)
    assert caplog.records, "the access line was logged"
    assert TOKEN not in caplog.text
    assert '"POST /api/v1/mail/inbound/AbCdEfGh.../ HTTP/1.1"' in caplog.text


def test_nginx_logs_the_source_token_cut_to_its_prefix() -> None:
    logged = _log_path(f"/hidden/api/v1/mail/inbound/{TOKEN}/?x=1")
    assert logged == "/hidden/api/v1/mail/inbound/AbCdEfGh..."
    assert TOKEN not in logged


def test_the_nginx_mail_source_location_writes_only_critical_errors() -> None:
    match = re.search(r"location \$\{STEALTH_PREFIX\}/api/v1/mail/inbound/ \{(?P<body>[^}]*)\}", _CONF.read_text())
    assert match, "no location for the mail source path"
    body = match.group("body")
    assert re.search(r"^\s*error_log\s+\S+\s+crit;", body, re.M)
    assert "proxy_pass $upstream;" in body
    assert "X-Forwarded-For" in body
    # The largest message allowed (MAIL_IN_MAX_MESSAGE_MB is at most 100) gets through to the app's own check.
    assert re.search(r"^\s*client_max_body_size\s+101m;", body, re.M)
    # nginx buffers the body before the app sees it: open posts per address are bounded, and nginx waits
    # long enough for a store that waits on the quota lock.
    assert re.search(r"^\s*limit_conn\s+specivo_mail_in\s+\d+;", body, re.M)
    assert re.search(r"^\s*limit_conn_status\s+429;", body, re.M)
    assert re.search(r"^\s*proxy_read_timeout\s+180s;", body, re.M)
    assert re.search(r"^limit_conn_zone \$specivo_client_key zone=specivo_mail_in:", _CONF.read_text(), re.M)
