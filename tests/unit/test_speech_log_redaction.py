"""Speech service keys and webhook secrets never reach a log line, also when glued to other text."""

from __future__ import annotations

import pytest

from specivo.core.logging import _sanitize


@pytest.mark.parametrize(
    "line",
    [
        "key ssk_testkey0-0000000000000000000000 refused",
        "header=Bearer_ssk_testkey0-0000000000000000000000",
        "secret whsec_c3BlZWNoLXdlYmhvb2stdGVzdC1zZWNyZXQ= stored",
        "x:whsec_c3BlZWNoLXdlYmhvb2stdGVzdC1zZWNyZXQ=",
    ],
)
def test_keys_and_secrets_are_masked(line: str) -> None:
    masked = _sanitize(line)
    assert "testkey0-0000" not in masked
    assert "c3BlZWNoLXdlYmhvb2st" not in masked
