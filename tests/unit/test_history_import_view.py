"""Every code with which the import of a chat's older history can end has a sentence of its own."""

from __future__ import annotations

import inspect
import re

import pytest

from specivo.conversations import access
from specivo.conversations.services import erasure, history_import, ingest_access, transcript_parsing
from specivo.core import account_status
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.services import acting_principal, api_key_service, chat_history_import
from specivo.web.history_import_view import _account_reasons, _chat_reasons, _job_reasons, import_problem, import_reason

#: What the job runs that refuses with a code written in it: a new code there needs a sentence.
_REFUSING = (
    chat_history_import,
    history_import._refuse_unready,
    erasure.refuse_while_running,
    api_key_service.check_key_usable,
    api_key_service.sso_api_keys_refused_error,
    account_status.require_api_key_account,
)
#: The import's row is gone with it, so nothing can store this one.
_NOT_STORED = {"import_missing"}


def _stored() -> set[str]:
    written = {code for part in _REFUSING for code in re.findall(r'code="(\w+)"', inspect.getsource(part))}
    paused = re.findall(r"\bCODE_\w+", inspect.getsource(ingest_access.pause_error))
    return {
        *(written - _NOT_STORED),
        *(getattr(ingest_access, name) for name in paused),
        ingest_access.CODE_NOTICE_REQUIRED,
        transcript_parsing.CODE_BUSY,
        acting_principal.CODE_INACTIVE,
        acting_principal.CODE_NOT_PERMITTED,
        access.conversation_not_found().code,
        NotFoundError().code,
        PermissionDeniedError().code,
    }


def test_every_code_the_job_can_store_has_a_sentence():
    known = {*_account_reasons(), *_chat_reasons(), *_job_reasons()}
    assert _stored() == known, "a code without a sentence, or a sentence for a code nobody stores"
    assert all(import_reason(code) for code in known)


@pytest.mark.parametrize("code", ["RuntimeError", "something_new"])
def test_an_unknown_code_says_what_to_do_and_not_the_code(code):
    said = import_problem("failed", code)
    assert "Import the file again" in said and "administrator" in said and code not in said


def test_an_import_that_goes_on_asks_for_nothing():
    assert "by itself" in import_problem("running", "RuntimeError")
    assert import_problem("running", None) == ""
