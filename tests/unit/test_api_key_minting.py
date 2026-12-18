"""The bounds a key puts on the keys it mints (``specivo.services.api_key_minting``)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from specivo.core.exceptions import ValidationError
from specivo.services.api_key_minting import bounded_allowlist, bounded_expiry

pytestmark = pytest.mark.unit

LIMIT = datetime(2027, 1, 10, tzinfo=UTC)


def test_expiry_is_inherited_capped_or_free() -> None:
    assert bounded_expiry(None, None) is None
    assert bounded_expiry(None, LIMIT) == LIMIT
    assert bounded_expiry(LIMIT, None) == LIMIT
    sooner = datetime(2027, 1, 5, tzinfo=UTC)
    assert bounded_expiry(LIMIT, sooner) == sooner
    # A timestamp without an offset is read as UTC.
    assert bounded_expiry(LIMIT, datetime(2027, 1, 10)) == datetime(2027, 1, 10)
    with pytest.raises(ValidationError) as exc:
        bounded_expiry(LIMIT, datetime(2027, 1, 10, 0, 1))
    assert exc.value.field == "expires_at"


def test_allowlist_is_inherited_or_must_fit_inside() -> None:
    assert bounded_allowlist(None, None) is None
    assert bounded_allowlist([], ["10.0.0.0/8"]) == ["10.0.0.0/8"]
    assert bounded_allowlist(["10.0.0.0/8"], None) == ["10.0.0.0/8"]
    assert bounded_allowlist(["10.0.0.0/8"], []) == ["10.0.0.0/8"]
    assert bounded_allowlist(["10.0.0.0/8", "2001:db8::/32"], ["10.1.2.3", "2001:db8:1::/48"]) == [
        "10.1.2.3",
        "2001:db8:1::/48",
    ]
    for wider in (["0.0.0.0/0"], ["10.0.0.0/7"], ["192.0.2.1"], ["::/0"], ["garbage"]):
        with pytest.raises(ValidationError) as exc:
            bounded_allowlist(["10.0.0.0/8"], wider)
        assert exc.value.field == "ip_allowlist"
