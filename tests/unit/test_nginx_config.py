"""The bundled nginx template (``nginx/default.conf``): the WebSocket location.

The full proxy path (nginx in front of uvicorn, a browser holding the socket)
is checked by hand at release time; these checks keep the template from losing
what that path needs.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_CONF = Path(__file__).resolve().parents[2] / "nginx" / "default.conf"


def _location(prefix: str) -> str:
    text = _CONF.read_text()
    match = re.search(r"location " + re.escape(prefix) + r" \{(?P<body>[^}]*)\}", text)
    assert match, f"no location {prefix}"
    return match.group("body")


def test_the_websocket_path_has_its_own_location_under_the_prefix():
    body = _location("${STEALTH_PREFIX}/ws/")
    directives = {" ".join(line.split()) for line in body.splitlines() if line.strip().endswith(";")}
    assert {
        "proxy_pass $upstream;",
        "proxy_http_version 1.1;",
        "proxy_set_header Upgrade $http_upgrade;",
        'proxy_set_header Connection "upgrade";',
        "proxy_set_header X-Real-IP $remote_addr;",
        "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "proxy_set_header X-Forwarded-Proto $forwarded_proto;",
        "proxy_buffering off;",
    } <= directives
    # The origin check compares Origin with Host: keep the port the browser used.
    assert "proxy_set_header Host $http_host;" in directives


def test_the_websocket_read_timeout_is_well_above_the_heartbeat():
    from specivo.core.config import Settings

    body = _location("${STEALTH_PREFIX}/ws/")
    match = re.search(r"proxy_read_timeout (\d+)s;", body)
    assert match
    heartbeat = Settings.model_fields["realtime_heartbeat_seconds"].default
    assert int(match.group(1)) >= 4 * heartbeat


def test_the_template_substitutes_only_the_prefix():
    """The nginx image fills in only variables set in its environment, so nginx's own $variables stay."""
    import yaml

    compose = yaml.safe_load((_CONF.parent.parent / "docker-compose.yml").read_text())
    assert list(compose["services"]["nginx"]["environment"]) == ["STEALTH_PREFIX"]


def _regex_location(pattern: str) -> str:
    text = _CONF.read_text()
    match = re.search(r"location ~ " + re.escape(pattern) + r" \{(?P<body>[^}]*)\}", text)
    assert match, f"no location ~ {pattern}"
    return match.group("body")


def test_only_the_meeting_media_route_lifts_the_body_limit():
    """The app enforces MEETING_MEDIA_MAX_SIZE_MB on this route; nginx streams the body to it under a fixed ceiling."""
    body = _regex_location("^${STEALTH_PREFIX}/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/?$")
    directives = {" ".join(line.split()) for line in body.splitlines() if line.strip().endswith(";")}
    assert {"client_max_body_size 2g;", "proxy_request_buffering off;", "proxy_pass $upstream;"} <= directives
    # The ceiling covers the largest limit the app accepts.
    from specivo.core.config import Settings

    ceiling_mb = 2 * 1024
    assert Settings.model_fields["meeting_media_max_size_mb"].metadata[-1].le < ceiling_mb
    # Everything else keeps the server-wide limit, but MCP, which lowers it (below).
    text = _CONF.read_text()
    assert text.count("client_max_body_size") == 3
    assert re.search(r"server \{[^{]*client_max_body_size 50M;", text)
    route = re.compile(r"^/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/?$")
    assert route.match("/api/v1/projects/ACME/meetings/12/media/")
    assert not route.match("/api/v1/projects/ACME/meetings/12/transcript/")
    assert not route.match("/api/v1/attachments/")


def test_recordings_are_served_through_an_unbuffered_location_that_passes_range():
    """``.../media/stream/`` and ``.../media/download/``: Range reaches the app, nothing is buffered or cached."""
    body = _regex_location("^${STEALTH_PREFIX}/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/(stream|download)/$")
    directives = {" ".join(line.split()) for line in body.splitlines() if line.strip().endswith(";")}
    assert {
        "proxy_pass $upstream;",
        "proxy_set_header Range $http_range;",
        "proxy_set_header If-Range $http_if_range;",
        "proxy_buffering off;",
        "proxy_cache off;",
        "proxy_max_temp_file_size 0;",
        "proxy_http_version 1.1;",
        "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "limit_conn specivo_media 20;",
        "limit_conn_status 429;",
    } <= directives
    # The app's own Cache-Control (private, no-store) is the only one: no second header from nginx.
    assert not any(d.startswith(("add_header", "expires")) for d in directives)
    assert "limit_conn_zone $binary_remote_addr zone=specivo_media:10m;" in _CONF.read_text()
    route = re.compile(r"^/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/(stream|download)/$")
    assert route.match("/api/v1/projects/ACME/meetings/12/media/stream/")
    assert route.match("/api/v1/projects/ACME/meetings/12/media/download/")
    assert not route.match("/api/v1/projects/ACME/meetings/12/media/")
    assert not route.match("/api/v1/projects/ACME/meetings/12/media/original/")


def test_the_mcp_location_has_the_apps_body_limit():
    """nginx refuses an MCP body over the limit the app enforces (``specivo.mcp.body_limit``), not a larger one."""
    from specivo.mcp.body_limit import MCP_MAX_BODY_BYTES

    body = _location("${STEALTH_PREFIX}/mcp/")
    match = re.search(r"client_max_body_size (\d+)m;", body)
    assert match, "no client_max_body_size on /mcp/"
    assert int(match.group(1)) * 1024 * 1024 == MCP_MAX_BODY_BYTES
    assert "proxy_buffering off;" in body


def test_the_mcp_location_caps_open_connections_per_address():
    """Defence in depth for the body nginx takes in before the app checks the key: 64 connections per address."""
    from specivo.mcp.call_admission import MAX_CALLS

    body = _location("${STEALTH_PREFIX}/mcp/")
    directives = {" ".join(line.split()) for line in body.splitlines() if line.strip().endswith(";")}
    assert {f"limit_conn specivo_mcp {MAX_CALLS};", "limit_conn_status 429;"} <= directives
    assert "limit_conn_zone $binary_remote_addr zone=specivo_mcp:10m;" in _CONF.read_text()
