"""The meeting media bounds are instance settings: defaults, and 0 (off) as the lowest value."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.core.config import Settings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "name", ["meeting_media_project_quota_gb", "meeting_media_max_concurrent_uploads", "meeting_media_min_free_gb"]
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
    assert fields["meeting_media_min_free_gb"].default == 2
