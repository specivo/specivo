"""Ratchet: every broad-except suppression says why it is there.

A ``# noqa: BLE001`` (blind ``except Exception``) or ``# noqa: S110``
(``except: pass``) silences the linter for a handler that can swallow any
error. Each one must give its reason right after the codes, in one fixed
form that ruff still reads as a suppression::

    except Exception as exc:  # noqa: BLE001 - the audit trail must never break the action it records

A suppression without a reason fails this test, and so does a file-level
ruff suppression that would hide these codes (a blanket ``# noqa`` without
codes is refused by ruff itself, ``PGH004``). Files not yet audited are
listed in ``PENDING`` with the number of bare suppressions they still hold:
the count may only go down, and a file leaves the list once it reaches zero.
"""

from __future__ import annotations

import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
WATCHED = frozenset({"BLE001", "S110"})
NOQA = re.compile(r"#\s*noqa:\s*(?P<codes>[A-Z]+[0-9]+(?:[\s,]+[A-Z]+[0-9]+)*)(?P<rest>.*)$")
#: A file-level suppression, ruff's or flake8's, of every code or of the codes it lists.
FILE_NOQA = re.compile(
    r"#\s*(?:ruff|flake8)\s*:\s*noqa(?:\s*:\s*(?P<codes>[A-Z]+[0-9]+(?:[\s,]+[A-Z]+[0-9]+)*))?", re.I
)
#: `` - `` and a reason of at least a few words' length.
REASON = re.compile(r"^\s+-\s+\S.{4,}")

#: Bare suppressions left in files not yet audited. Only ever lower a number.
PENDING: dict[str, int] = {
    "specivo/api/v1/admin/metadata_schemas.py": 3,
    "specivo/api/v1/admin/projects.py": 1,
    "specivo/api/v1/projects.py": 3,
    "specivo/api/v1/tags.py": 1,
    "specivo/cli/eval_suggestions.py": 1,
    "specivo/cli/extract_concepts.py": 1,
    "specivo/cli/import_data.py": 2,
    "specivo/cli/similar_links.py": 2,
    "specivo/core/exceptions.py": 1,
    "specivo/core/i18n.py": 5,
    "specivo/core/logging.py": 1,
    "specivo/core/money.py": 3,
    "specivo/core/partitioning.py": 3,
    "specivo/main.py": 3,
    "specivo/mcp/client_context.py": 1,
    "specivo/mcp/docs.py": 1,
    "specivo/mcp/persistent_session_manager.py": 1,
    "specivo/mcp/session_store.py": 1,
    "specivo/mcp/tools/recurring.py": 1,
    "specivo/realtime/broker.py": 1,
    "specivo/realtime/publisher.py": 1,
    "specivo/services/attachment_service.py": 3,
    "specivo/services/bulk_service.py": 3,
    "specivo/services/calendar_feed_delivery.py": 3,
    "specivo/services/concept_extraction.py": 1,
    "specivo/services/conversation_partitions.py": 2,
    "specivo/services/entity_link_digest.py": 1,
    "specivo/services/entity_link_index.py": 1,
    "specivo/services/glossary_rematch.py": 1,
    "specivo/services/link_suggestion_service.py": 1,
    "specivo/services/notification_email.py": 1,
    "specivo/services/notification_render.py": 1,
    "specivo/services/profile_service.py": 1,
    "specivo/services/query_embedding_cache.py": 2,
    "specivo/services/recurrence/macros.py": 1,
    "specivo/services/recurring_generation.py": 1,
    "specivo/services/repository_hooks.py": 1,
    "specivo/services/search_service.py": 1,
    "specivo/services/webhook_events.py": 1,
    "specivo/services/wiki_service.py": 2,
    "specivo/services/workflow_service.py": 3,
    "specivo/tasks/__init__.py": 1,
    "specivo/tasks/ai_model_prices.py": 1,
    "specivo/tasks/ai_usage.py": 3,
    "specivo/tasks/cleanup.py": 9,
    "specivo/tasks/conversations.py": 3,
    "specivo/tasks/entity_links.py": 1,
    "specivo/tasks/glossary.py": 1,
    "specivo/tasks/media.py": 4,
    "specivo/tasks/meetings.py": 1,
    "specivo/tasks/recurring.py": 1,
    "specivo/tasks/vector_storage.py": 1,
    "specivo/tasks/webhooks.py": 1,
    "specivo/web/meeting_series_view.py": 1,
    "specivo/web/pages/ai_usage/charts.py": 2,
    "specivo/web/pages/search.py": 1,
}


def bare_suppressions(source: str) -> list[int]:
    """Line numbers of BLE001/S110 suppressions in *source* that give no reason."""
    lines = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        match = NOQA.search(token.string)
        if match is None:
            continue
        codes = set(re.split(r"[\s,]+", match["codes"].strip()))
        if codes & WATCHED and not REASON.match(match["rest"]):
            lines.append(token.start[0])
    return lines


def file_level_suppressions(source: str) -> list[int]:
    """Line numbers of ``# ruff: noqa`` comments in *source* that cover BLE001 or S110."""
    lines = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        match = FILE_NOQA.search(token.string)
        if match is None:
            continue
        codes = set(re.split(r"[\s,]+", (match["codes"] or "").strip())) - {""}
        if not codes or codes & WATCHED:
            lines.append(token.start[0])
    return lines


def _sources() -> list[tuple[str, str]]:
    sources = []
    for path in sorted((ROOT / "specivo").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if not rel.startswith("specivo/testing/"):
            sources.append((rel, path.read_text(encoding="utf-8")))
    return sources


def _scan() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for rel, source in _sources():
        bare = bare_suppressions(source)
        if bare:
            found[rel] = bare
    return found


@pytest.mark.parametrize(
    ("comment", "bare"),
    [
        ("# noqa: BLE001", True),
        ("# noqa: BLE001, S110", True),
        ("# noqa: S110", True),
        ("# the key expires on its own  # noqa: BLE001", True),
        ("# noqa: BLE001 -", True),
        ("# noqa: BLE001 - ok", True),
        ("# noqa: BLE001 - the key expires on its own", False),
        ("# noqa: BLE001, S110 - error path, must not mask the original error", False),
        ("# noqa: SIM105", False),
        ("# noqa: E501", False),
    ],
)
def test_the_check_reads_the_suppression_form(comment, bare):
    source = f"try:\n    pass\nexcept Exception:  {comment}\n    pass\n"
    assert bool(bare_suppressions(source)) is bare


@pytest.mark.parametrize(
    ("comment", "hides"),
    [
        ("# ruff: noqa", True),
        ("# ruff: noqa: BLE001", True),
        ("# ruff: noqa: E501, S110", True),
        ("# flake8: noqa", True),
        ("# ruff: noqa: E501", False),
        ("# noqa: BLE001 - a reason", False),
    ],
)
def test_the_check_reads_file_level_suppressions(comment, hides):
    assert bool(file_level_suppressions(f"{comment}\nx = 1\n")) is hides


def test_no_file_level_broad_except_suppressions():
    found = {rel: lines for rel, source in _sources() if (lines := file_level_suppressions(source))}
    assert not found, f"A file-level `# ruff: noqa` must not hide BLE001/S110 (file: lines): {found}"


def test_no_bare_broad_except_suppressions():
    new = {path: lines for path, lines in _scan().items() if len(lines) > PENDING.get(path, 0)}
    assert not new, (
        "A `# noqa: BLE001` / `# noqa: S110` needs its reason after the codes, "
        f"as `# noqa: BLE001 - <why>`. Bare ones (file: lines): {new}"
    )


def test_pending_counts_only_go_down():
    found = {path: len(lines) for path, lines in _scan().items()}
    stale = {path: (count, found.get(path, 0)) for path, count in PENDING.items() if found.get(path, 0) < count}
    assert not stale, f"Lower these PENDING entries (listed, found) or remove the ones at zero: {stale}"


def test_ruff_reads_the_codes_before_the_reason(tmp_path):
    """The reason form still suppresses: ruff reports nothing, an unused noqa (RUF100) included."""
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def f():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:  # noqa: BLE001, S110 - a reason after the codes\n"
        "        pass\n"
        "\n\n"
        "def g():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        return 2\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--isolated",
            "--select",
            "BLE001,S110,RUF100",
            "--output-format",
            "concise",
            str(sample),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if "No module named ruff" in result.stderr:
        pytest.skip("ruff is not installed in this environment")
    findings = [line for line in result.stdout.splitlines() if "sample.py:" in line]
    # Only g's unsuppressed handler is reported.
    assert len(findings) == 1, result.stdout
    assert ":11:" in findings[0] and "BLE001" in findings[0]
