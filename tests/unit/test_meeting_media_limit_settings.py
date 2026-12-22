"""The meeting media bounds: instance settings (defaults, 0 as the lowest value) and the declared body size."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.core.config import Settings
from specivo.services.meeting_media_limits import declared_size

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "name",
    [
        "meeting_media_project_quota_gb",
        "meeting_media_max_concurrent_uploads",
        "meeting_media_max_concurrent_uploads_total",
        "meeting_media_min_free_gb",
    ],
)
def test_negative_settings_are_refused(name: str) -> None:
    field = Settings.model_fields[name]
    assert field.default >= 0
    with pytest.raises(ValueError, match=name):
        values: dict[str, Any] = {name: -1}
        Settings(**values)  # the rest from the test environment


def test_the_defaults() -> None:
    fields = Settings.model_fields
    assert fields["meeting_media_project_quota_gb"].default == 20
    assert fields["meeting_media_max_concurrent_uploads"].default == 2
    assert fields["meeting_media_max_concurrent_uploads_total"].default == 20
    assert fields["meeting_media_min_free_gb"].default == 2


class _Request:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"content-length": "abc"}, None),
        ({"content-length": "\u00b2"}, None),
        ({"content-length": "-5"}, None),
        ({"content-length": "1234"}, 1234),
    ],
)
def test_declared_size(headers: dict[str, str], expected: int | None) -> None:
    assert declared_size(_Request(headers)) == expected  # type: ignore[arg-type]
