"""Only the redaction module reads the hidden text of a transcript.

The text a redaction hides lives in ``passage_redactions`` and
``passage_revision_originals``; ``passages`` and ``passage_revisions`` hold
the placeholder (``specivo.conversations.services.transcript_redaction``). So the only
way to leak it is a new reader of those two tables. This test fails when any
module of the application, other than the models, the redaction service and
the migrations, names them: a new read path (passage search, quotes, MCP,
the context pack) must go through ``transcript_redaction`` and its
``can_see_redacted``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2] / "specivo"
_NAMES = re.compile(r"PassageRedaction\b|PassageRevisionOriginal\b|passage_redactions|passage_revision_originals")
_ALLOWED = {
    "conversations/models/__init__.py",
    "conversations/models/passage.py",
    "conversations/services/transcript_redaction.py",
    # Takes hidden words out for good; hands them to nobody but the erasure, which looks for copies of them.
    "conversations/services/purge.py",
    # Undoing a redaction gives the hidden text back to the rows and the passage it came from.
    "conversations/services/redaction_undo.py",
    # Names them to create, move and drop month partitions; moves whole rows in SQL, returns no text.
    "conversations/services/partitions.py",
    # The history page of a chat: hidden words for a reader ``can_see_redacted`` lets through, nothing for others.
    "conversations/services/chat_facts.py",
    # Count, plan and drop whole months, and delete rows with their messages; return no text.
    "conversations/services/retention.py",
    "conversations/services/retention_run.py",
    # Names PassageRedaction.purged_by_id only, to clear the id of a deleted user; reads no text.
    "conversations/services/soft_references.py",
}


def test_no_module_but_the_redaction_service_reads_the_hidden_text() -> None:
    offenders = sorted(
        str(path.relative_to(_ROOT))
        for path in _ROOT.rglob("*")
        if path.suffix in {".py", ".html", ".sql", ".j2"}
        and str(path.relative_to(_ROOT)) not in _ALLOWED
        and _NAMES.search(path.read_text(encoding="utf-8"))
    )
    assert offenders == []


def test_the_pattern_finds_the_allowed_readers() -> None:
    """Guards the test itself: the names it looks for are the ones the code uses."""
    for name in _ALLOWED:
        assert _NAMES.search((_ROOT / name).read_text(encoding="utf-8")), name
