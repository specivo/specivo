"""The ``ingest`` command's ``--trust-auth-results`` flag: off unless asked, never with a source."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from specivo.cli import inbound_mail as cli


def test_trusting_authentication_results_is_off_unless_asked_and_never_with_a_source() -> None:
    assert cli.build_parser().parse_args(["ingest", "message.eml"]).trust_auth_results is False
    assert cli.build_parser().parse_args(["ingest", "message.eml", "--trust-auth-results"]).trust_auth_results is True
    with pytest.raises(SystemExit) as refused:
        cli.main(["ingest", "message.eml", "--trust-auth-results", "--source", "Edge MTA"])
    assert refused.value.code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("trust", [False, True])
async def test_ingest_hands_the_choice_to_deliver(trust: bool) -> None:
    accepted = MagicMock(duplicate=False, too_large=False, message_id=7)
    deliver = AsyncMock(return_value=accepted)
    with patch("specivo.services.inbound_mail.sources.delivery.deliver", deliver):
        status = await cli.ingest(
            AsyncMock(), b"raw", source_ref=None, wait=False, wait_seconds=1, trust_auth_results=trust
        )

    assert status == cli.EXIT_OK
    assert deliver.await_args.kwargs == {"source_id": None, "trust_auth_results": trust}
