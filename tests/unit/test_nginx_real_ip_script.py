"""The nginx entrypoint script that writes the real-client include (``nginx/15-specivo-real-ip.sh``).

It runs with ``sh`` (the nginx image has no bash), with the values the compose file passes in,
and writes to a file in a temporary directory.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_SCRIPT = Path(__file__).resolve().parents[2] / "nginx" / "15-specivo-real-ip.sh"


def _run(tmp_path: Path, proxies: str | None, hops: str | None = None) -> tuple[subprocess.CompletedProcess, Path]:
    out = tmp_path / "specivo-real-ip.inc"
    env = {"PATH": os.environ.get("PATH", ""), "SPECIVO_REAL_IP_FILE": str(out)}
    if proxies is not None:
        env["TRUSTED_PROXIES"] = proxies
    if hops is not None:
        env["TRUSTED_PROXY_HOPS"] = hops
    result = subprocess.run(["sh", str(_SCRIPT)], env=env, capture_output=True, text=True, check=False, cwd=tmp_path)
    return result, out


def test_the_script_is_posix_sh_and_executable():
    assert os.access(_SCRIPT, os.X_OK), "the official image runs only executable scripts"
    shebang = _SCRIPT.read_text().splitlines()[0]
    assert shebang == "#!/bin/sh"


def test_empty_trusted_proxies_writes_an_include_without_real_ip_directives(tmp_path):
    result, out = _run(tmp_path, "[]")
    assert result.returncode == 0, result.stderr
    text = out.read_text()
    assert "set_real_ip_from" not in text
    assert "real_ip_header" not in text


def test_unset_trusted_proxies_is_the_same_as_empty(tmp_path):
    result, out = _run(tmp_path, None)
    assert result.returncode == 0, result.stderr
    assert "set_real_ip_from" not in out.read_text()


def test_one_cidr_with_one_hop_turns_recursion_off(tmp_path):
    result, out = _run(tmp_path, '["10.213.47.2/32"]', "1")
    assert result.returncode == 0, result.stderr
    lines = out.read_text().splitlines()
    assert "set_real_ip_from 10.213.47.2/32;" in lines
    assert "real_ip_header X-Forwarded-For;" in lines
    assert "real_ip_recursive off;" in lines


def test_two_cidrs_and_two_hops_turn_recursion_on(tmp_path):
    result, out = _run(tmp_path, '["10.213.47.2/32", "2001:db8:1::/48"]', "2")
    assert result.returncode == 0, result.stderr
    lines = out.read_text().splitlines()
    assert "set_real_ip_from 10.213.47.2/32;" in lines
    assert "set_real_ip_from 2001:db8:1::/48;" in lines
    assert "real_ip_recursive on;" in lines


def test_a_bare_address_without_prefix_is_accepted(tmp_path):
    result, out = _run(tmp_path, '["192.0.2.10"]')
    assert result.returncode == 0, result.stderr
    assert "set_real_ip_from 192.0.2.10;" in out.read_text().splitlines()


@pytest.mark.parametrize(
    "value",
    [
        '["10.0.0.1/33"]',
        '["not-an-ip"]',
        '["10.0.0.1/"]',
        '["2001:db8::1::2"]',
        '["1.2.3.256"]',
        '["10.0.0.1; deny all"]',
        '["1:2:3"]',
        '["1:2:3:4:5:6:7:8:9"]',
        '["1:2:3:4:5:6:7:8::"]',
        '["10.0.0.1/0000"]',
        "notalist",
    ],
)
def test_an_invalid_entry_stops_the_script_and_writes_nothing(tmp_path, value):
    result, out = _run(tmp_path, value)
    assert result.returncode != 0
    assert "specivo-real-ip:" in result.stderr
    assert not out.exists()


@pytest.mark.parametrize("hops", ["0", "11", "x", "-1"])
def test_hops_outside_one_to_ten_are_refused(tmp_path, hops):
    result, out = _run(tmp_path, '["10.0.0.1/32"]', hops)
    assert result.returncode != 0
    assert "TRUSTED_PROXY_HOPS" in result.stderr
    assert not out.exists()


def test_an_empty_hops_value_is_the_default_of_one(tmp_path):
    """Compose interpolates ``${TRUSTED_PROXY_HOPS:-1}``, so an empty value means one hop."""
    result, out = _run(tmp_path, '["10.0.0.1/32"]', "")
    assert result.returncode == 0, result.stderr
    assert "real_ip_recursive off;" in out.read_text().splitlines()


def test_an_ipv6_address_with_a_double_colon_may_have_seven_groups(tmp_path):
    result, out = _run(tmp_path, '["::1:2:3:4:5:6:7"]', "1")
    assert result.returncode == 0, result.stderr
    assert "set_real_ip_from ::1:2:3:4:5:6:7;" in out.read_text().splitlines()
