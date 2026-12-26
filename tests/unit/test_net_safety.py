"""Public address checks shared by outbound connections."""

import ipaddress

import pytest

from specivo.core.net_safety import is_public_address

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("prefix", ["::", "::ffff:", "64:ff9b::"])
@pytest.mark.parametrize(
    ("inner", "public"),
    [
        (ipaddress.IPv4Address((127 << 24) | 1), False),
        (ipaddress.IPv4Address((10 << 24) | 1), False),
        (ipaddress.IPv4Address((169 << 24) | (254 << 16) | 1), False),
        (ipaddress.IPv4Address("93.184.216.34"), True),
    ],
    ids=["loopback", "private", "link-local", "public"],
)
def test_embedded_ipv4_uses_ipv4_rules(prefix: str, inner: ipaddress.IPv4Address, public: bool) -> None:
    assert is_public_address(ipaddress.IPv6Address(f"{prefix}{inner}")) is public


@pytest.mark.parametrize("address", ["fec0::1", "feff:ffff::1", "64:ff9b:1::", "64:ff9b:1::93.184.216.34"])
def test_local_use_ipv6_is_blocked(address: str) -> None:
    assert not is_public_address(ipaddress.IPv6Address(address))
