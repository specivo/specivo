"""Transcript preview and import against the database, through the real parsers.

Covers what the REST tests cannot see well: the stored rows themselves.
Every fixture format is imported and read back in order with its text, times
and speaker labels; replace and append number and place passages as the
service docstring states (numbers never reused, positions restart on a
replace); the link hook refuses a replace unless forced; a failing insert
leaves nothing behind; 20,000 passages go in with a bounded number of
statements; warnings are stored as counts.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import KIND_MEETING
from specivo.conversations.models.passage import Passage, PassageRevision, Speaker
from specivo.conversations.policy import policy_for
from specivo.conversations.services import transcript_parsing, transcript_service
from specivo.conversations.services.transcript_service import PassageFilters, TranscriptService, TranscriptUpload
from specivo.conversations.transcripts import parse
from specivo.core.exceptions import AppError
from specivo.models.meeting import Meeting
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.services import acting_principal
from specivo.services.meeting_conversation import conversation_of
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"
_service = TranscriptService()

Row = tuple[str | None, int | None, int | None, str]


def canonical(rows: list[Row]) -> bytes:
    """A ``specivo_json`` transcript of *rows* (speaker, start_ms, end_ms, text)."""
    passages = [{"speaker": s, "start_ms": a, "end_ms": b, "text": t} for s, a, b, t in rows]
    return json.dumps({"format": "specivo_json", "version": 1, "passages": passages}).encode()


FIRST: list[Row] = [
    ("Alex Kim", 0, 4000, "We ship on Friday."),
    ("Priya Nair", 4500, 9000, "Agreed, the build is green."),
    ("Alex Kim", 9500, 12000, "Then the notes go to the wiki."),
]
SECOND: list[Row] = [
    ("Priya Nair", 0, 3000, "One more thing about the release."),
    ("Somchai Jaidee", 3500, 6000, "สวัสดีครับ ทุกคน"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> tuple[Project, User, Meeting]:
    project = ProjectFactory.build(key="TRX", identifier="trx")
    admin = AdminUserFactory.build(login="trx_admin", status="active")
    db_session.add_all([project, admin])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="meetings"))
    meeting = await add_meeting(db_session, project_id=project.id, number=1, author_id=admin.id, title="Release sync")
    await db_session.commit()
    return project, admin, meeting


async def _passages(
    db: AsyncSession, meeting: Meeting
) -> list[tuple[int, int, str | None, int | None, int | None, str]]:
    rows = await db.execute(
        select(Passage.number, Passage.position, Speaker.label, Passage.start_ms, Passage.end_ms, Passage.text)
        .outerjoin(Speaker, Speaker.id == Passage.speaker_id)
        .where(Passage.conversation_id == meeting.conversation_id)
        .order_by(Passage.position)
    )
    return [tuple(r) for r in rows.all()]  # type: ignore[misc]


async def _count(db: AsyncSession, model: Any, meeting: Meeting) -> int:
    return int(
        await db.scalar(select(func.count()).select_from(model).where(model.conversation_id == meeting.conversation_id))
        or 0
    )


async def _import(db: AsyncSession, meeting: Meeting, actor: User, content: bytes, **options: Any) -> Any:
    return await _service.import_(
        db, await conversation_of(db, meeting), actor, TranscriptUpload(content=content, **options)
    )


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


async def test_preview_reports_and_stores_nothing(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    before = (meeting.lock_version, meeting.updated_at, meeting.status, meeting.transcript_status)
    content = (FIXTURES / "teams.vtt").read_bytes()

    out = await _service.preview(db_session, TranscriptUpload(content=content, filename="teams.vtt"))

    assert out.format == "vtt" and out.passage_count == 3
    assert [(p.speaker, p.text) for p in out.passages] == [
        ("Alex Kim", "We ship on Friday."),
        ("Priya Nair", "Agreed, the build is green."),
        ("Somchai Jaidee", "สวัสดีครับ ทุกคน"),
    ]
    assert [(s.label, s.count) for s in out.speakers] == [("Alex Kim", 1), ("Priya Nair", 1), ("Somchai Jaidee", 1)]
    assert out.warning_counts == {"markup_stripped": 1}
    await db_session.commit()
    await db_session.refresh(meeting)
    assert (meeting.lock_version, meeting.updated_at, meeting.status, meeting.transcript_status) == before
    assert (
        await conversation_of(db_session, meeting)
    ).passage_sequence == 0 and meeting.transcript_warning_counts is None
    for model in (Passage, Speaker, PassageRevision):
        assert await _count(db_session, model, meeting) == 0, model.__name__


async def test_preview_returns_twenty_passages_of_a_longer_file(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    rows: list[Row] = [("Alex Kim", i * 1000, i * 1000 + 500, f"Line {i}.") for i in range(30)]
    out = await _service.preview(db_session, TranscriptUpload(content=canonical(rows)))
    assert out.passage_count == 30
    assert [p.text for p in out.passages] == [f"Line {i}." for i in range(20)]


# ---------------------------------------------------------------------------
# Import: formats, order, read back
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "teams.vtt",
        "zoom.vtt",
        "generic.vtt",
        "crlf_bom.srt",
        "whisperx.json",
        "whisper.json",
        "plain.txt",
        "meet.txt",
        "zoom_captions.txt",
        "canonical.json",
    ],
)
async def test_every_format_is_stored_in_order_and_reads_back(db_session: AsyncSession, world, name: str) -> None:
    _project, admin, meeting = world
    content = (FIXTURES / name).read_bytes()
    parsed = parse(content, name)
    assert parsed.ok

    out = await _import(db_session, meeting, admin, content, filename=name)

    expected = [
        (index + 1, index + 1, p.speaker, p.start_ms, p.end_ms, p.text) for index, p in enumerate(parsed.passages)
    ]
    assert await _passages(db_session, meeting) == expected
    assert (out.first_number, out.last_number, out.imported) == (1, len(expected), len(expected))
    assert [(s.label, s.count) for s in out.speakers] == [(s.label, s.count) for s in parsed.speakers]
    # The service's read path returns the same rows.
    listed, total = await _service.list_passages(
        db_session, await conversation_of(db_session, meeting), admin, PassageFilters(), 0, 200
    )
    assert total == len(expected)
    assert [(p.number, p.position, p.speaker, p.start_ms, p.end_ms, p.text) for p in listed] == expected


async def test_markup_like_text_is_stored_and_returned_as_written(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    text = "<script>alert(1)</script> & <b>bold</b>"
    await _import(db_session, meeting, admin, canonical([("Alex Kim", 0, 1000, text)]))
    listed, _total = await _service.list_passages(
        db_session, await conversation_of(db_session, meeting), admin, PassageFilters(), 0, 10
    )
    assert listed[0].text == text


async def test_import_holds_the_meeting_unverifies_and_records_a_revision(
    db_session: AsyncSession, world, realtime_recorder
) -> None:
    _project, admin, meeting = world
    meeting.transcript_status = "verified"
    meeting.verified_by_id = admin.id
    await db_session.commit()
    version = meeting.lock_version

    out = await _import(db_session, meeting, admin, canonical(FIRST))

    assert (meeting.status, meeting.transcript_status, meeting.verified_by_id) == ("held", "imported", None)
    assert out.meeting_lock_version == meeting.lock_version > version
    revision, unverify = (
        await db_session.execute(
            select(PassageRevision)
            .where(PassageRevision.conversation_id == meeting.conversation_id)
            .order_by(PassageRevision.seq)
        )
    ).scalars()
    assert revision.action == "import" and revision.passage_number is None
    # The verified mark goes with its own row, after the import's.
    assert unverify.action == "unverify" and unverify.details == {"reason": "edited", "after": "import"}
    assert revision.user_id == admin.id
    # A signed-in session: no key, nobody acted for, not autonomous.
    assert (revision.api_key_id, revision.on_behalf_of_id, revision.autonomous) == (None, None, False)
    assert revision.details is not None
    assert {k: revision.details[k] for k in ("mode", "imported", "replaced", "first_number", "last_number")} == {
        "mode": "replace",
        "imported": 3,
        "replaced": 0,
        "first_number": 1,
        "last_number": 3,
    }
    await db_session.commit()
    events = [e for e in realtime_recorder.flush() if e.type == MessageType.MEETING_UPDATED]
    assert events and events[-1].payload["changed"] == ["transcript"]
    # Ids only: no text or label travels with the event.
    assert "We ship" not in json.dumps(events[-1].payload) and "Alex" not in json.dumps(events[-1].payload)


# ---------------------------------------------------------------------------
# Speakers
# ---------------------------------------------------------------------------


async def test_one_speaker_row_per_label_as_written(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    rows: list[Row] = [
        ("Alex Kim", 0, 1000, "First."),
        ("alex  kim", 1000, 2000, "Second."),
        ("SPEAKER_00", 2000, 3000, "Third."),
        ("Alex Kim", 3000, 4000, "Fourth."),
        (None, 4000, 5000, "Fifth."),
    ]
    out = await _import(db_session, meeting, admin, canonical(rows))

    speakers = (
        await db_session.execute(
            select(Speaker.label, Speaker.label_normalized, Speaker.user_id, Speaker.mapped_by)
            .where(Speaker.conversation_id == meeting.conversation_id)
            .order_by(Speaker.id)
        )
    ).all()
    # The parser collapses whitespace; labels stay case-sensitive, the normalised form is for matching later.
    assert [tuple(s) for s in speakers] == [
        ("Alex Kim", "alex kim", None, None),
        ("alex kim", "alex kim", None, None),
        ("SPEAKER_00", "speaker_00", None, None),
    ]
    assert [(s.label, s.count) for s in out.speakers] == [("Alex Kim", 2), ("alex kim", 1), ("SPEAKER_00", 1)]
    listed, _ = await _service.list_passages(
        db_session, await conversation_of(db_session, meeting), admin, PassageFilters(speaker="Alex Kim"), 0, 10
    )
    assert [p.text for p in listed] == ["First.", "Fourth."]


async def test_replace_keeps_used_speaker_rows_and_drops_the_rest(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))
    kept = await db_session.scalar(
        select(Speaker.id).where(Speaker.conversation_id == meeting.conversation_id, Speaker.label == "Priya Nair")
    )

    await _import(db_session, meeting, admin, canonical(SECOND))

    rows = (
        await db_session.execute(
            select(Speaker.label, Speaker.id).where(Speaker.conversation_id == meeting.conversation_id)
        )
    ).all()
    assert {label: speaker_id for label, speaker_id in rows} == {
        "Priya Nair": kept,
        "Somchai Jaidee": next(i for label, i in rows if label == "Somchai Jaidee"),
    }


# ---------------------------------------------------------------------------
# Replace and append: numbers and positions
# ---------------------------------------------------------------------------


async def test_replace_never_reuses_numbers_and_restarts_positions(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))

    out = await _import(db_session, meeting, admin, canonical(SECOND), mode="replace")

    assert (out.replaced, out.first_number, out.last_number, out.passage_count) == (3, 4, 5, 2)
    assert await _passages(db_session, meeting) == [
        (4, 1, "Priya Nair", 0, 3000, "One more thing about the release."),
        (5, 2, "Somchai Jaidee", 3500, 6000, "สวัสดีครับ ทุกคน"),
    ]
    # An anchor to an old passage (#p1) now finds nothing rather than different words.
    with pytest.raises(AppError) as caught:
        await _service.list_passages(
            db_session, await conversation_of(db_session, meeting), admin, PassageFilters(from_number=1), 0, 10
        )
    assert caught.value.status_code == 422
    assert (await conversation_of(db_session, meeting)).passage_sequence == 5


async def test_append_continues_numbers_and_positions_and_shifts_times(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))

    out = await _import(db_session, meeting, admin, canonical(SECOND), mode="append", offset_ms=3_600_000)

    assert (out.replaced, out.first_number, out.last_number, out.passage_count) == (0, 4, 5, 5)
    stored = await _passages(db_session, meeting)
    assert stored[:3] == [(i + 1, i + 1, s, a, b, t) for i, (s, a, b, t) in enumerate(FIRST)]
    assert stored[3:] == [
        (4, 4, "Priya Nair", 3_600_000, 3_603_000, "One more thing about the release."),
        (5, 5, "Somchai Jaidee", 3_603_500, 3_606_000, "สวัสดีครับ ทุกคน"),
    ]
    assert [(s.label, s.count) for s in out.speakers] == [("Alex Kim", 2), ("Priya Nair", 2), ("Somchai Jaidee", 1)]


async def test_append_after_deletes_continues_numbering(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))
    # Passages 2 and 3 are deleted (as the review tools will): their numbers stay used.
    await db_session.execute(
        delete(Passage).where(Passage.conversation_id == meeting.conversation_id, Passage.number >= 2)
    )
    await db_session.commit()

    out = await _import(db_session, meeting, admin, canonical(SECOND), mode="append")

    assert (out.first_number, out.last_number) == (4, 5)
    assert [(n, p) for n, p, *_rest in await _passages(db_session, meeting)] == [(1, 1), (4, 2), (5, 3)]


async def test_an_offset_past_the_largest_time_is_refused(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    with pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(FIRST), mode="append", offset_ms=2_147_480_000)
    assert caught.value.status_code == 422 and caught.value.field == "offset_ms"
    assert await _count(db_session, Passage, meeting) == 0


# ---------------------------------------------------------------------------
# Replace while passages are linked
# ---------------------------------------------------------------------------


async def test_replace_is_refused_while_passages_are_linked_unless_forced(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))
    assert not await transcript_service.transcript_has_links(db_session, meeting.conversation_id)

    async def linked(_session: AsyncSession, meeting_id: int) -> bool:
        return meeting_id == meeting.conversation_id

    monkeypatch.setattr(transcript_service, "_link_checks", [])
    transcript_service.register_link_check(linked)

    with pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(SECOND))
    assert (caught.value.status_code, caught.value.code) == (409, "transcript_has_links")
    assert [n for n, *_rest in await _passages(db_session, meeting)] == [1, 2, 3]

    # Appending touches no linked passage.
    await _import(db_session, meeting, admin, canonical(SECOND), mode="append")

    out = await _import(db_session, meeting, admin, canonical(SECOND), force_links=True)
    assert (out.replaced, out.first_number) == (5, 6)
    await db_session.commit()
    audits = (
        await db_session.execute(
            select(SecurityAuditLog.details)
            .where(
                SecurityAuditLog.event_type == "meeting_transcript_imported",
                SecurityAuditLog.resource_id == meeting.id,
            )
            .order_by(SecurityAuditLog.id)
        )
    ).scalars()
    flags = [(d["mode"], d["force_links"], d["force_redactions"]) for d in audits]
    assert flags == [("replace", False, False), ("append", False, False), ("replace", True, False)]


@pytest.mark.parametrize(
    ("flags", "code", "needed"),
    [
        ({}, "transcript_needs_confirmation", ["force_redactions", "force_links"]),
        ({"force_links": True}, "transcript_has_redactions", ["force_redactions"]),
        ({"force_redactions": True}, "transcript_has_links", ["force_links"]),
        ({"force_links": True, "force_redactions": True}, None, []),
    ],
    ids=["neither", "links-only", "redactions-only", "both"],
)
async def test_each_consequence_needs_its_own_flag(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch, flags: dict, code: str | None, needed: list
) -> None:
    """A replace of a linked and redacted transcript: one flag never confirms the other consequence."""
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))

    async def linked(_session: AsyncSession, conversation_id: int) -> bool:
        return conversation_id == meeting.conversation_id

    async def redacted(_session: AsyncSession, conversation_id: int) -> bool:
        return conversation_id == meeting.conversation_id

    monkeypatch.setattr(transcript_service, "_link_checks", [linked])
    monkeypatch.setattr(transcript_service.transcript_redaction, "has_redactions", redacted)

    if code is None:
        # Going ahead over redactions takes an administrator in a browser (the undo right).
        with acting_principal.signed_in(admin.id):
            out = await _import(db_session, meeting, admin, canonical(SECOND), **flags)
        assert out.replaced == 3
        return
    with pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(SECOND), **flags)
    assert (caught.value.status_code, caught.value.code) == (409, code)
    assert caught.value.details == {
        "confirmations": [
            {
                "code": {"force_links": "transcript_has_links", "force_redactions": "transcript_has_redactions"}[f],
                "flag": f,
            }
            for f in needed
        ]
    }
    for flag in needed:
        assert f"{flag}=true" in caught.value.message
    assert [n for n, *_rest in await _passages(db_session, meeting)] == [1, 2, 3]


async def test_a_missing_redactions_flag_is_said_before_a_link_the_actor_may_not_remove(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 409 for a missing confirmation comes first; the forced-clear 403 only once all are confirmed."""
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))

    async def always(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    async def not_removable(_session: AsyncSession, _conversation_id: int, _actor: User) -> None:
        raise AppError(code="transcript_links_not_removable", message="Not yours", status_code=403)

    monkeypatch.setattr(transcript_service, "_link_checks", [always])
    monkeypatch.setattr(transcript_service, "_forced_clear_checks", [not_removable])
    monkeypatch.setattr(transcript_service.transcript_redaction, "has_redactions", always)

    with pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(SECOND), force_links=True)
    assert (caught.value.status_code, caught.value.code) == (409, "transcript_has_redactions")
    with acting_principal.signed_in(admin.id), pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(SECOND), force_links=True, force_redactions=True)
    assert (caught.value.status_code, caught.value.code) == (403, "transcript_links_not_removable")
    assert [n for n, *_rest in await _passages(db_session, meeting)] == [1, 2, 3]


async def test_the_flags_change_nothing_for_a_meeting_without_a_transcript(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    out = await _import(db_session, meeting, admin, canonical(FIRST), force_links=True, force_redactions=True)
    assert (out.replaced, out.imported, out.first_number) == (0, 3, 1)


async def test_an_append_needs_no_links_flag_but_still_the_redactions_one(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))

    async def always(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    monkeypatch.setattr(transcript_service, "_link_checks", [always])
    monkeypatch.setattr(transcript_service.transcript_redaction, "has_redactions", always)

    with pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(SECOND), mode="append", force_links=True)
    assert caught.value.code == "transcript_has_redactions"
    with acting_principal.signed_in(admin.id):
        out = await _import(db_session, meeting, admin, canonical(SECOND), mode="append", force_redactions=True)
    assert out.replaced == 0 and out.passage_count == 5


@pytest.mark.parametrize("mode", ["replace", "append"])
@pytest.mark.parametrize("session", ["none", "login-token"])
async def test_an_import_over_redactions_needs_the_undo_right(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch, mode: str, session: str
) -> None:
    """Confirmed or not, an administrator outside a browser session may not import over redactions."""
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))

    async def always(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    refusals: list[tuple[str, dict[str, Any]]] = []

    async def audit_refusal(_self: Any, _session: AsyncSession, _owner: Any, _actor: User, event: str, details: dict):
        refusals.append((event, details))

    monkeypatch.setattr(transcript_service.transcript_redaction, "has_redactions", always)
    monkeypatch.setattr(type(policy_for(KIND_MEETING)), "audit_refusal", audit_refusal)
    flags = {"mode": mode, "force_links": True, "force_redactions": True}

    with pytest.raises(AppError) as unconfirmed:
        await _import(db_session, meeting, admin, canonical(SECOND), mode=mode)
    assert unconfirmed.value.status_code == 409 and refusals == []
    with contextlib.ExitStack() as stack:
        if session == "login-token":
            stack.enter_context(acting_principal.signed_in(admin.id, by_token=True))
        with pytest.raises(AppError) as caught:
            await _import(db_session, meeting, admin, canonical(SECOND), **flags)

    assert (caught.value.status_code, caught.value.code) == (403, "transcript_redactions_forbidden")
    assert refusals == [
        (
            "transcript_import_refused",
            {"code": "transcript_redactions_forbidden", **flags},
        )
    ]
    assert [n for n, *_rest in await _passages(db_session, meeting)] == [1, 2, 3]


@pytest.mark.parametrize("mode", ["replace", "append"])
@pytest.mark.parametrize("flags", [{}, {"force_links": True, "force_redactions": True}], ids=["none", "both"])
async def test_a_purged_redaction_refuses_every_import_before_the_confirmations(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch, mode: str, flags: dict[str, bool]
) -> None:
    """The administrator in a browser, who may undo redactions, is refused too: no flag brings purged words back."""
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))

    async def always(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    refusals: list[tuple[str, dict[str, Any]]] = []

    async def audit_refusal(_self: Any, _session: AsyncSession, _owner: Any, _actor: User, event: str, details: dict):
        refusals.append((event, details))

    monkeypatch.setattr(transcript_service, "_link_checks", [always])
    monkeypatch.setattr(transcript_service.transcript_redaction, "has_redactions", always)
    monkeypatch.setattr(transcript_service.transcript_redaction, "has_purged_redactions", always)
    monkeypatch.setattr(type(policy_for(KIND_MEETING)), "audit_refusal", audit_refusal)

    with acting_principal.signed_in(admin.id), pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(SECOND), mode=mode, **flags)

    assert (caught.value.status_code, caught.value.code) == (403, "transcript_purged_redactions")
    assert refusals == [
        (
            "transcript_import_refused",
            {
                "code": "transcript_purged_redactions",
                "mode": mode,
                "force_links": bool(flags),
                "force_redactions": bool(flags),
            },
        )
    ]
    assert [n for n, *_rest in await _passages(db_session, meeting)] == [1, 2, 3]


# ---------------------------------------------------------------------------
# Warnings and fatal errors
# ---------------------------------------------------------------------------


async def test_a_fatal_error_stores_nothing_and_keeps_the_parser_codes(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    broken = b'{"segments": [{"start": "1.5", "end": 2, "text": "Hi"}, {"start": 3, "end": 4}]}'
    expected = parse(broken, "call.json")
    assert not expected.ok

    with pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, broken, filename="call.json")

    error = caught.value
    assert (error.status_code, error.code) == (422, "transcript_invalid")
    assert error.details is not None
    assert error.details["errors"] == [e.to_dict() for e in expected.errors]
    assert {e["code"] for e in error.details["errors"]} == {"invalid_structure"}
    for model in (Passage, Speaker, PassageRevision):
        assert await _count(db_session, model, meeting) == 0
    await db_session.refresh(meeting)
    assert meeting.transcript_status == "none"


async def test_warnings_are_stored_as_counts_replace_resets_append_adds(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    vtt = (
        b"WEBVTT\n\n00:00:05.000 --> 00:00:04.000\nAlex Kim: Too early.\n\n"
        b"00:00:06.000 --> 00:00:07.000\nAlex Kim: <i>Fine</i>.\n\n"
        b"00:00:02.000 --> 00:00:03.000\nPriya Nair: Out of order.\n"
    )
    parsed = parse(vtt, "call.vtt")
    assert parsed.ok and parsed.warning_counts

    out = await _import(db_session, meeting, admin, vtt, filename="call.vtt")
    assert out.warning_counts == parsed.warning_counts
    assert [(w.line, w.code) for w in out.warnings] == [(w.line, w.code) for w in parsed.warnings]
    assert meeting.transcript_warning_counts == parsed.warning_counts

    await _import(db_session, meeting, admin, vtt, filename="call.vtt", mode="append")
    assert meeting.transcript_warning_counts == {k: 2 * v for k, v in parsed.warning_counts.items()}

    await _import(db_session, meeting, admin, canonical(FIRST))
    assert meeting.transcript_warning_counts == {}


# ---------------------------------------------------------------------------
# Atomicity and bulk
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("broken", [150, 1150], ids=["first-batch", "second-batch"])
async def test_a_failing_insert_leaves_nothing_behind(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch, broken: int
) -> None:
    """The broken passage fails the CHECK ``end_ms >= start_ms``; earlier batches are rolled back too."""
    _project, admin, meeting = world
    rows: list[Row] = [
        ("Alex Kim" if i % 2 else "Priya Nair", i * 1000, i * 1000 + 900, f"Line {i}.") for i in range(1500)
    ]
    real = transcript_parsing.parse

    async def broken_150th(content: bytes, filename: str | None, fmt: str | None):
        result = await real(content, filename, fmt)
        passages = list(result.passages)
        passages[broken - 1] = dataclasses.replace(passages[broken - 1], start_ms=9000, end_ms=1000)
        return dataclasses.replace(result, passages=tuple(passages))

    monkeypatch.setattr(transcript_parsing, "parse", broken_150th)
    with pytest.raises(IntegrityError):
        await _import(db_session, meeting, admin, canonical(rows))

    for model in (Passage, Speaker, PassageRevision):
        assert await _count(db_session, model, meeting) == 0, model.__name__
    await db_session.refresh(meeting)
    conversation = await conversation_of(db_session, meeting)
    await db_session.refresh(conversation)
    assert (
        conversation.passage_sequence,
        meeting.transcript_status,
        meeting.status,
    ) == (0, "none", "scheduled")


async def test_twenty_thousand_passages_go_in_with_bounded_statements(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    rows: list[Row] = [(f"SPEAKER_{i % 7:02d}", i * 500, i * 500 + 400, f"Line {i}.") for i in range(20_000)]
    content = canonical(rows)
    started = time.monotonic()
    with recorded_statements(db_session) as statements:
        out = await _import(db_session, meeting, admin, content)
    elapsed = time.monotonic() - started

    assert out.imported == 20_000 and out.last_number == 20_000
    inserts = [s for s in statements if s.lstrip().upper().startswith("INSERT INTO CONV.PASSAGES")]
    assert len(inserts) == 20
    assert len(statements) < 60, len(statements)
    assert elapsed < 60
    last = await db_session.execute(
        select(Passage.number, Passage.position, Passage.text).where(
            Passage.conversation_id == meeting.conversation_id, Passage.number == 20_000
        )
    )
    assert tuple(last.one()) == (20_000, 20_000, "Line 19999.")


# ---------------------------------------------------------------------------
# Review fixes: long folded labels, many speakers, unused speakers, the meeting cap
# ---------------------------------------------------------------------------


async def test_a_label_that_folds_longer_still_fits(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    label = "ß" * 200  # folds to 400 characters
    await _import(db_session, meeting, admin, canonical([(label, 0, 1000, "Guten Tag.")]))
    stored = (
        await db_session.execute(
            select(Speaker.label, Speaker.label_normalized).where(Speaker.conversation_id == meeting.conversation_id)
        )
    ).one()
    assert tuple(stored) == (label, "s" * 200)


async def test_many_distinct_speakers_are_inserted_in_batches(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    rows: list[Row] = [(f"Person {i}", i * 10, i * 10 + 5, "Yes.") for i in range(12_000)]
    out = await _import(db_session, meeting, admin, canonical(rows))
    assert out.imported == 12_000 and len(out.speakers) == 12_000
    assert await _count(db_session, Speaker, meeting) == 12_000


async def test_a_replace_drops_speakers_left_without_passages(db_session: AsyncSession, world) -> None:
    _project, admin, meeting = world
    await _import(db_session, meeting, admin, canonical(FIRST))
    await db_session.execute(delete(Passage).where(Passage.conversation_id == meeting.conversation_id))
    await db_session.commit()

    out = await _import(db_session, meeting, admin, canonical(SECOND))

    assert out.replaced == 0
    labels = (
        await db_session.execute(select(Speaker.label).where(Speaker.conversation_id == meeting.conversation_id))
    ).scalars()
    assert sorted(labels) == ["Priya Nair", "Somchai Jaidee"]


async def test_appends_stop_at_the_meeting_cap(
    db_session: AsyncSession, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, admin, meeting = world
    monkeypatch.setattr(policy_for("meeting"), "passage_cap", 4)
    await _import(db_session, meeting, admin, canonical(FIRST))
    with pytest.raises(AppError) as caught:
        await _import(db_session, meeting, admin, canonical(SECOND), mode="append")
    assert (caught.value.status_code, caught.value.code) == (422, "transcript_too_long")
    assert await _count(db_session, Passage, meeting) == 3
    # A replace starts over, so it is never refused by the cap of what it replaces.
    out = await _import(db_session, meeting, admin, canonical(SECOND))
    assert out.passage_count == 2
