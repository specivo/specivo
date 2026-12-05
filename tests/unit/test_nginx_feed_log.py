"""nginx logs a calendar feed URL with the token cut to its first 8 characters.

The map in ``nginx/default.conf`` is PCRE; Python's ``re`` reads the same
pattern once the named group is spelled ``(?P<...>)``. The first matching
entry wins, as in nginx.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_CONF = Path(__file__).resolve().parents[2] / "nginx" / "default.conf"
TOKEN = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcde"


def _log_path(uri: str) -> str:
    block = re.search(r"map \$request_uri \$specivo_log_path \{(?P<body>.*?)\n\}", _CONF.read_text(), re.S)
    assert block
    for pattern, value in re.findall(r'"~(.+?)"\s+("?[^;]+?"?);', block.group("body")):
        match = re.match(pattern.replace("(?<", "(?P<"), uri)
        if match:
            out = value.strip('"')
            for name, captured in match.groupdict().items():
                out = out.replace("${" + name + "}", captured).replace("$" + name, captured)
            return out
    raise AssertionError(f"no map entry matched {uri!r}")


def test_the_feed_token_is_cut_to_its_prefix() -> None:
    logged = _log_path(f"/hidden/calendar/feeds/{TOKEN}.ics?x=1")
    assert logged == "/hidden/calendar/feeds/AbCdEfGh..."
    assert TOKEN not in logged


def test_other_paths_lose_only_their_query() -> None:
    assert _log_path("/projects/ACME/issues/?q=secret") == "/projects/ACME/issues/"
