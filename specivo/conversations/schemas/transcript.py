"""Request and response schemas of transcript preview, import and the passage list of a meeting.

Passage text and speaker labels are plain text, returned exactly as stored:
a ``<script>`` in a transcript comes back as those characters, and every
renderer escapes it. Parser codes (``bad_timestamp``, ``too_large``...) are
returned unchanged; the UI and MCP map them to messages.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from specivo.core.constants import TRANSCRIPT_INFO_CODES, TRANSCRIPT_MAX_TIME_MS

TranscriptFormat = Literal["vtt", "srt", "whisperx_json", "plain", "specivo_json", "speech-transcript"]
ImportMode = Literal["replace", "append"]

FILENAME_MAX = 255


class TranscriptOptions(BaseModel):
    """The import options; sent as JSON fields or as multipart form fields next to ``file``."""

    model_config = ConfigDict(extra="forbid")

    format: TranscriptFormat | None = Field(default=None, description="Overrides detection from the content")
    mode: ImportMode = Field(default="replace", description="replace the transcript, or append to it")
    offset_ms: int = Field(
        default=0, ge=0, le=TRANSCRIPT_MAX_TIME_MS, description="Added to every passage time (append a second file)"
    )
    force_links: bool = Field(
        default=False,
        description=(
            "Confirms that a replace removes the links, decisions and action items on the current passages "
            "(else 409 transcript_has_links; audited)"
        ),
    )
    force_redactions: bool = Field(
        default=False,
        description=(
            "Confirms that importing into a transcript with redactions brings the file's text back, "
            "hidden words too (else 409 transcript_has_redactions; audited). Only an instance administrator "
            "in a browser may import over redactions: anyone else gets 403 transcript_redactions_forbidden. "
            "After a purge of a redaction nobody may import (403 transcript_purged_redactions)"
        ),
    )


class TranscriptContentIn(TranscriptOptions):
    """A transcript sent as JSON text instead of a file."""

    content: str = Field(description="The file's text; at most MEETING_TRANSCRIPT_MAX_SIZE_MB as UTF-8 (413)")
    filename: str | None = Field(default=None, max_length=FILENAME_MAX, description="Helps detect the format")


class ParseIssueOut(BaseModel):
    """One problem the parser reported: ``line`` (1-based) or, inside JSON, ``path``."""

    line: int | None
    code: str
    message: str
    path: str | None = None


class SpeakerCountOut(BaseModel):
    """A speaker label as written in the transcript and how many passages carry it."""

    label: str
    count: int


class ParsedPassageOut(BaseModel):
    """A passage of a preview: its order in the file and the input line it starts on."""

    position: int
    speaker: str | None
    start_ms: int | None
    end_ms: int | None
    text: str
    line: int | None


class TranscriptPreviewOut(BaseModel):
    """What an import would store; nothing is stored by a preview."""

    format: str | None
    passage_count: int
    speakers: list[SpeakerCountOut]
    passages: list[ParsedPassageOut] = Field(description="The first 20 passages")
    warnings: list[ParseIssueOut]
    warning_counts: dict[str, int]
    deletes_history_on_replace: bool = Field(
        default=False, description="Replacing the transcript permanently deletes its previous edit history"
    )

    @property
    def warning_total(self) -> int:
        """The warnings by count, without the entries that only inform (the models a speech service ran)."""
        return sum(count for code, count in self.warning_counts.items() if code not in TRANSCRIPT_INFO_CODES)


class TranscriptImportOut(BaseModel):
    """The result of an import: the new passages' number range and the meeting's transcript after it."""

    mode: ImportMode
    format: str | None
    imported: int
    replaced: int = Field(description="Passages a replace removed")
    first_number: int
    last_number: int
    passage_count: int = Field(description="Passages of the meeting after the import")
    speakers: list[SpeakerCountOut] = Field(description="The meeting's speaker labels with their passage counts")
    warnings: list[ParseIssueOut]
    warning_counts: dict[str, int] = Field(description="This import's warnings by code")
    transcript_status: Literal["none", "imported", "verified"]
    meeting_lock_version: int


class PassageOut(BaseModel):
    """One passage of a meeting, in reading order."""

    number: int
    position: int
    speaker: str | None = Field(description="The speaker label as written in the transcript")
    speaker_name: str | None = Field(
        default=None,
        description="Who the label is, as the reader may see it: the mapped user's display name, "
        "the external participant's name, else the label",
    )
    speaker_id: int | None
    start_ms: int | None
    end_ms: int | None
    text: str
    lock_version: int
    created_at: datetime
    updated_at: datetime
