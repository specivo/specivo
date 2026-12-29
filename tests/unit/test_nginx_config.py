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
        "proxy_set_header X-Real-IP $realip_remote_addr;",
        "proxy_set_header X-Forwarded-For $specivo_forwarded_for;",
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
    assert set(compose["services"]["nginx"]["environment"]) == {
        "STEALTH_PREFIX",
        "TRUSTED_PROXIES",
        "TRUSTED_PROXY_HOPS",
    }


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
    # Everything else keeps the server-wide limit, but MCP, which lowers it (below), and the
    # inbound mail route, which takes a whole message up to its own ceiling.
    text = _CONF.read_text()
    assert text.count("client_max_body_size") == 4
    assert re.search(r"location \$\{STEALTH_PREFIX\}/api/v1/mail/inbound/ \{[^}]*client_max_body_size 101m;", text)
    assert re.search(r"server \{[^{]*client_max_body_size 50M;", text)
    route = re.compile(r"^/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/?$")
    assert route.match("/api/v1/projects/ACME/meetings/12/media/")
    assert not route.match("/api/v1/projects/ACME/meetings/12/transcript/")
    assert not route.match("/api/v1/attachments/")


def test_an_export_file_of_a_chat_is_never_written_to_disk_by_nginx():
    pattern = "^${STEALTH_PREFIX}/api/v[0-9]+/projects/[^/]+/conversations/chat/[0-9]+/history/(preview/)?$"
    directives = {" ".join(line.split()) for line in _regex_location(pattern).splitlines()}
    assert {"proxy_request_buffering off;", "proxy_pass $upstream;", "proxy_http_version 1.1;"} <= directives
    assert "proxy_set_header X-Forwarded-For $specivo_forwarded_for;" in directives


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
        "proxy_set_header X-Forwarded-For $specivo_forwarded_for;",
        "limit_conn specivo_media 20;",
        "limit_conn specivo_media_all 200;",
        "limit_conn_status 429;",
        "send_timeout 60s;",
    } <= directives
    # The app's own Cache-Control (private, no-store) is the only one: no second header from nginx.
    assert not any(d.startswith(("add_header", "expires")) for d in directives)
    assert "limit_conn_zone $specivo_client_key zone=specivo_media:10m;" in _CONF.read_text()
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
    assert "limit_conn_zone $specivo_client_key zone=specivo_mcp:10m;" in _CONF.read_text()


def _directives(body: str) -> set[str]:
    return {" ".join(line.split()) for line in body.splitlines() if line.strip().endswith(";")}


def test_the_real_client_include_is_read_in_the_http_context_before_anything_else():
    """nginx reads the client's address from X-Forwarded-For through the file the entrypoint writes."""
    text = _CONF.read_text()
    assert text.index("include /etc/nginx/specivo-real-ip.inc;") < text.index("server {")
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" not in text, (
        "nginx would append the client, not the connection's address"
    )


def test_forwarded_for_appends_the_connection_address_not_the_realip_client():
    text = _CONF.read_text()
    assert 'default "$http_x_forwarded_for, $realip_remote_addr";' in text
    assert "proxy_set_header X-Real-IP $remote_addr;" not in text
    for match in re.finditer(r"proxy_set_header X-Forwarded-For (\S+);", text):
        assert match.group(1) == "$specivo_forwarded_for"


def test_the_connection_limits_count_the_client_grouped_by_ipv6_slash_64():
    text = _CONF.read_text()
    assert "map $remote_addr $specivo_client_key {" in text
    assert "limit_conn_zone $binary_remote_addr" not in text


def test_recording_connections_have_an_instance_wide_cap_as_well():
    text = _CONF.read_text()
    assert "limit_conn_zone $server_name zone=specivo_media_all:1m;" in text
    body = _regex_location("^${STEALTH_PREFIX}/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/(stream|download)/$")
    assert "limit_conn specivo_media_all 200;" in _directives(body)


def test_media_locations_pin_send_timeout_to_sixty_seconds():
    """60s is nginx's default; it is set explicitly so that a future change cannot raise it on media routes."""
    upload = _regex_location("^${STEALTH_PREFIX}/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/?$")
    playback = _regex_location(
        "^${STEALTH_PREFIX}/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/(stream|download)/$"
    )
    assert "send_timeout 60s;" in _directives(upload)
    assert "send_timeout 60s;" in _directives(playback)


def _map_rules() -> list[tuple[str, str]]:
    """The rules of ``map $remote_addr $specivo_client_key`` as (python regex, result template)."""
    text = _CONF.read_text()
    block = re.search(r"map \$remote_addr \$specivo_client_key \{\n(?P<body>.*?)\n\}", text, re.S)
    assert block, "no client key map"
    rules = []
    for line in block.group("body").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("default"):
            continue
        match = re.match(r'"~(?P<pattern>[^"]+)"\s+(?P<result>.+);$', line)
        assert match, line
        rules.append((match.group("pattern").replace("(?<", "(?P<"), match.group("result").strip()))
    return rules


def _client_key(address: str) -> str:
    import re as _re

    for pattern, result in _map_rules():
        found = _re.search(pattern, address)
        if found:
            out = result
            for name, value in found.groupdict().items():
                out = out.replace("$" + name, value or "")
            return out
    return address


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2"),
        ("2001:db8:1:2::1", "2001:db8:1:2"),
        ("2001:db8::1", "2001:db8:0:0"),
        ("2001:db8::1:0:0:5", "2001:db8:0:0"),
        ("2001:db8:0:1::5", "2001:db8:0:1"),
        ("1:2:3::4", "1:2:3:0"),
        ("1::2", "1:0:0:0"),
        ("::1", "0:0:0:0"),
        ("::ffff:192.0.2.1", "192.0.2.1"),
        ("fe80::1", "fe80:0:0:0"),
        ("2a01::1234:5:6:7:8", "2a01:0:0:1234"),
        ("2a01:0:0:1234::1", "2a01:0:0:1234"),
    ],
)
def test_the_client_key_is_the_address_or_the_ipv6_slash_64(address, key):
    assert _client_key(address) == key


def test_the_key_map_agrees_with_the_ipv6_slash_64_for_random_addresses():
    """An independent oracle (ipaddress) over many addresses; the real nginx was checked on 11 forms in its image."""
    import ipaddress
    import random

    rng = random.Random(787)
    for _ in range(2000):
        groups = [rng.choice([0, 0, 0, rng.randrange(1, 0x10000)]) for _ in range(8)]
        addr = ipaddress.IPv6Address(":".join(f"{g:x}" for g in groups))
        want = ":".join(f"{int(g, 16):x}" for g in addr.exploded.split(":")[:4])
        assert _client_key(str(addr)) == want, str(addr)


_UPLOAD = "^${STEALTH_PREFIX}/api/v[0-9]+/projects/[^/]+/meetings/[0-9]+/media/?$"


def test_recording_uploads_have_their_own_connection_zones():
    """Per client (IPv6 by /64) and instance-wide, apart from the playback zones so neither starves the other."""
    text = _CONF.read_text()
    assert "limit_conn_zone $specivo_upload_key zone=specivo_media_upload:10m;" in text
    assert "limit_conn_zone $specivo_upload_instance zone=specivo_media_upload_all:1m;" in text


def test_only_uploads_count_against_the_upload_zones():
    """The keys are empty for every method but POST, and nginx does not count an empty key."""
    text = _CONF.read_text()
    keys = (("$specivo_upload_key", "$specivo_client_key"), ("$specivo_upload_instance", "$server_name"))
    for variable, value in keys:
        block = re.search(r"map \$request_method " + re.escape(variable) + r" \{(?P<body>[^}]*)\}", text)
        assert block, variable
        rules = {" ".join(line.split()) for line in block.group("body").splitlines() if line.strip()}
        assert rules == {f"POST {value};", 'default "";'}


def test_the_upload_location_caps_open_connections_per_client_and_instance():
    """4 per client key (the app allows two per person; a few people may share one NAT address), 200 in all.

    200 is a backstop above the app's instance-wide cap, which counts only authenticated uploads.
    """
    from specivo.core.config import Settings

    directives = _directives(_regex_location(_UPLOAD))
    assert {
        "limit_conn specivo_media_upload 4;",
        "limit_conn specivo_media_upload_all 200;",
        "limit_conn_status 429;",
    } <= directives
    per_person = Settings.model_fields["meeting_media_max_concurrent_uploads"].default
    assert per_person < 4
    instance = Settings.model_fields["meeting_media_max_concurrent_uploads_total"].default
    assert 0 < instance < 200
    # The playback zones stay on the playback location only.
    assert not any(d.startswith(("limit_conn specivo_media ", "limit_conn specivo_media_all ")) for d in directives)


def test_the_upload_location_streams_the_body_and_lets_nginx_ask_the_app_to_close():
    """Unbuffered, so a refusal stops the body at nginx; no Connection header is set, so nginx sends ``close``."""
    directives = _directives(_regex_location(_UPLOAD))
    assert "proxy_request_buffering off;" in directives
    assert not any(d.startswith("proxy_set_header Connection") for d in directives)
    # A refused upload keeps its slot while nginx drops the rest of its body: at most 10 s.
    assert "lingering_time 10s;" in directives
    assert not any(d.startswith("lingering_close") for d in directives)
