"""The transcript format of Specivo Speech, ``speech-transcript`` version 1.

``{"format": "speech-transcript", "version": 1, "speakers": [{"id": "S1",
"label": "Speaker 1"}], "segments": [{"start_ms": 15200, "end_ms": 19840,
"speaker": "S1", "text": "..."}], "stages": [...], "warnings": [...]}``
(JSON Schema ``schemas/speech-transcript-1.json`` of Specivo Speech).

* Each segment becomes a passage: ``speaker`` (an id of ``speakers``, or null)
  is shown as that speaker's ``label``; ``start_ms``, ``end_ms`` and ``text``
  are taken as they are. A blank label falls back to the id; a label two
  speakers share becomes ``Speaker 1 (S2)`` for the second (``speech_warning``),
  so their passages never merge. A segment whose ``speaker`` is not an id of
  ``speakers`` is imported as ``Speaker <id>``, a label left for the person to
  map, with one ``unlisted_speaker`` warning per id and its segment count.
  Every other field (words, confidence, language) is
  ignored, as are fields this parser does not know.
* The transcript's ``warnings`` become ``speech_warning`` entries of the report
  (``word_timings_unavailable: No alignment model ...``), and a partial
  transcript (``"complete": false``) one more. Each stage that names a model
  becomes a ``speech_model`` entry (``recognition: th whisper-th-large-v3, en
  whisper-large-v3 (local, cuda)``), which informs and is not counted as a
  warning. Malformed or unknown entries there are skipped: they never stop an
  import.
* A ``version`` other than 1 is ``unsupported_version``; nothing else of the
  document is read. Structure problems of ``speakers`` and ``segments`` are
  ``invalid_structure`` with the JSON path (``$.segments[3].start_ms``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from specivo.conversations.transcripts.jsonfields import list_field, optional_ms, optional_text, required_text
from specivo.conversations.transcripts.result import IssueCode, RawCue, Report, ensure_room, fatal
from specivo.conversations.transcripts.text import normalize

FORMAT_NAME = "speech-transcript"
VERSION = 1

# Entries taken from each of the service's ``warnings`` and ``stages``: with the
# partial-transcript warning at most 41 of the report's listed issues, so a
# hostile file cannot crowd the parser's own warnings out.
_MAX_SERVICE_ENTRIES = 20
# Longest service message, warning code and model id kept, in characters.
_MAX_MESSAGE_CHARS = 300
_MAX_NAME_CHARS = 80
# Per-language models listed for one stage.
_MAX_STAGE_MODELS = 10
# Distinct speaker ids segments may use without ``speakers`` listing them; more is a broken file.
MAX_UNLISTED_SPEAKERS = 500


def is_speech_transcript(data: Any) -> bool:
    """True when loaded JSON says it is a Specivo Speech transcript (any version)."""
    return isinstance(data, dict) and data.get("format") == FORMAT_NAME


def _check_header(data: dict[str, Any], report: Report) -> None:
    if data.get("format") != FORMAT_NAME:
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"format" must be "{FORMAT_NAME}".', "$.format")
    version = data.get("version")
    if type(version) is not int:
        report.error(IssueCode.INVALID_STRUCTURE, None, '"version" must be an integer.', "$.version")
    elif version != VERSION:
        named = f"version {version}" if 0 <= version <= 10**6 else "an unknown version"
        report.error(
            IssueCode.UNSUPPORTED_VERSION,
            None,
            f"This is {named} of the Specivo Speech transcript format; "
            f"Specivo reads version {VERSION}. Export the transcript as version {VERSION}, or as WebVTT.",
            "$.version",
        )
    report.raise_errors()


def _clip(value: Any, limit: int) -> str:
    """A string field of the service, cleaned up and cut; '' for anything else."""
    if not isinstance(value, str):
        return ""
    # Cut before the clean-up: a huge string costs no more than a short one.
    text = normalize(value[: limit * 4])
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _unique_label(label: str, speaker_id: str, taken: set[str], path: str, report: Report) -> str:
    """*label*, or ``label (id)`` when another speaker has it already, so two voices never merge."""
    if label not in taken:
        return label
    unique = f"{label} ({speaker_id[:40]})"
    report.warn(
        IssueCode.SPEECH_WARNING, None, f'Two speakers are labelled "{label[:80]}"; this one is "{unique}".', path
    )
    return unique


def _speaker_labels(data: dict[str, Any], report: Report) -> dict[str, str]:
    """Speaker id to label. A missing or null ``speakers`` is none (a transcript without diarization)."""
    if data.get("speakers") is None:
        return {}
    labels: dict[str, str] = {}
    taken: set[str] = set()
    for index, speaker in enumerate(list_field(data, "speakers", report)):
        path = f"$.speakers[{index}]"
        if not isinstance(speaker, dict):
            report.error(IssueCode.INVALID_STRUCTURE, None, "A speaker must be an object.", path)
            continue
        speaker_id = required_text(speaker, "id", path, report)
        label = normalize(required_text(speaker, "label", path, report)) or normalize(speaker_id)
        if speaker_id in labels:
            report.error(IssueCode.INVALID_STRUCTURE, None, f'The speaker id "{speaker_id[:40]}" repeats.', path)
        labels[speaker_id] = _unique_label(label, speaker_id, taken, path, report)
        taken.add(labels[speaker_id])
    return labels


@dataclass(slots=True)
class _Unlisted:
    """A speaker id segments use but ``speakers`` does not list: its stand-in label and its segments."""

    label: str
    path: str
    segments: int = 0


@dataclass(slots=True)
class _SpeakerMap:
    """Speaker ids to labels; an unlisted id gets ``Speaker <id>``, left for the person to map."""

    labels: dict[str, str]
    taken: set[str] = field(init=False)
    unlisted: dict[str, _Unlisted] = field(default_factory=dict)
    # Per stand-in base, the next number to try, so collisions cost linear work in total.
    next_number: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.taken = set(self.labels.values())

    def label(self, speaker_id: str, path: str) -> str | None:
        label = self.labels.get(speaker_id)
        if label is not None:
            return label
        entry = self.unlisted.get(speaker_id)
        if entry is None:
            if len(self.unlisted) >= MAX_UNLISTED_SPEAKERS:
                raise fatal(
                    IssueCode.INVALID_STRUCTURE,
                    f'More than {MAX_UNLISTED_SPEAKERS} speaker ids of the segments are not in "speakers".',
                    path=f"{path}.speaker",
                )
            entry = _Unlisted(self._stand_in(speaker_id), path)
            self.unlisted[speaker_id] = entry
        entry.segments += 1
        return entry.label or None

    def _stand_in(self, speaker_id: str) -> str:
        clean = normalize(speaker_id[: _MAX_NAME_CHARS * 4])[:_MAX_NAME_CHARS].rstrip()
        if not clean:
            return ""
        # Never the label of a listed speaker (or of another stand-in): two voices must not merge.
        number = self.next_number.get(clean, 1)
        label = f"Speaker {clean}" if number == 1 else f"Speaker {clean} ({number})"
        while label in self.taken:
            number += 1
            label = f"Speaker {clean} ({number})"
        self.next_number[clean] = number + 1
        self.taken.add(label)
        return label

    def report(self, report: Report) -> None:
        for speaker_id, entry in self.unlisted.items():
            many = entry.segments != 1
            segments = f"{entry.segments} segment{'s' if many else ''}"
            if entry.label:
                shown = f'{"show" if many else "shows"} as "{entry.label}"; map it after the import'
            else:
                shown = f"{'have' if many else 'has'} no speaker"
            report.warn(
                IssueCode.UNLISTED_SPEAKER,
                None,
                f'The speaker id "{_clip(speaker_id, 40)}" is not in "speakers": {segments} {shown}.',
                f"{entry.path}.speaker",
            )


def _required_ms(segment: dict[str, Any], key: str, path: str, report: Report) -> int | None:
    if segment.get(key) is None:
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"{key}" is missing or null.', f"{path}.{key}")
        return None
    return optional_ms(segment, key, path, report)


def _segments(data: dict[str, Any], speakers: _SpeakerMap, report: Report) -> list[RawCue]:
    segments = list_field(data, "segments", report)
    ensure_room(len(segments))
    cues: list[RawCue] = []
    for index, segment in enumerate(segments):
        path = f"$.segments[{index}]"
        if not isinstance(segment, dict):
            report.error(IssueCode.INVALID_STRUCTURE, None, "A segment must be an object.", path)
            continue
        text = required_text(segment, "text", path, report)
        speaker_id = optional_text(segment, "speaker", path, report)
        speaker = None if speaker_id is None else speakers.label(speaker_id, path)
        start = _required_ms(segment, "start_ms", path, report)
        end = _required_ms(segment, "end_ms", path, report)
        cues.append(RawCue(None, text, speaker, start, end, path))
    return cues


def _entries(data: dict[str, Any], key: str) -> list[tuple[int, dict[str, Any]]]:
    """The object entries of the list ``data[key]`` with their index, at most :data:`_MAX_SERVICE_ENTRIES`."""
    value = data.get(key)
    if not isinstance(value, list):
        return []
    return [(i, entry) for i, entry in enumerate(value[:_MAX_SERVICE_ENTRIES]) if isinstance(entry, dict)]


def _warning_text(warning: dict[str, Any]) -> str:
    code = _clip(warning.get("code"), _MAX_NAME_CHARS)
    context = [
        _clip(warning.get(key), _MAX_NAME_CHARS) for key in ("stage", "language") if isinstance(warning.get(key), str)
    ]
    segments = warning.get("segments")
    if type(segments) is int and segments >= 0:
        context.append(f"segments: {segments}")
    head = f"{code} ({', '.join(c for c in context if c)})" if any(context) else code
    message = _clip(warning.get("message"), _MAX_MESSAGE_CHARS)
    return f"{head}: {message}" if message else head


def _report_warnings(data: dict[str, Any], report: Report) -> None:
    if data.get("complete") is False:
        report.warn(
            IssueCode.SPEECH_WARNING,
            None,
            "The transcript is partial: the transcription had not finished or it failed.",
            "$.complete",
        )
    for index, warning in _entries(data, "warnings"):
        if _clip(warning.get("code"), _MAX_NAME_CHARS):
            report.warn(IssueCode.SPEECH_WARNING, None, _warning_text(warning), f"$.warnings[{index}]")


def _stage_models(stage: dict[str, Any]) -> str:
    """``model``, or ``models`` as ``th model-a, en model-b``; '' when the stage names none."""
    models = stage.get("models")
    if isinstance(models, dict):
        named = (
            (_clip(language, _MAX_NAME_CHARS), _clip(model, _MAX_NAME_CHARS)) for language, model in models.items()
        )
        pairs = [f"{language} {model}".strip() for language, model in islice(named, _MAX_STAGE_MODELS) if model]
        if pairs:
            return ", ".join(pairs)
    return _clip(stage.get("model"), _MAX_NAME_CHARS)


def _stage_text(stage: dict[str, Any], models: str) -> str:
    name = _clip(stage.get("stage"), _MAX_NAME_CHARS) or "stage"
    status = _clip(stage.get("status"), _MAX_NAME_CHARS)
    if status and status != "ok":
        reason = _clip(stage.get("reason"), _MAX_NAME_CHARS)
        name = f"{name}, {status}" + (f" ({reason})" if reason else "")
    # Where it ran: "remote" means the audio left the deployment, so the vendor and region come with it.
    where = [_clip(stage.get(key), _MAX_NAME_CHARS) for key in ("location", "vendor", "region", "device")]
    fallback = _clip(stage.get("fallback_from"), _MAX_NAME_CHARS)
    if fallback:
        where.append(f"after {fallback} failed")
    detail = ", ".join(part for part in where if part)
    return f"{name}: {models}" + (f" ({detail})" if detail else "")


def _report_models(data: dict[str, Any], report: Report) -> None:
    for index, stage in _entries(data, "stages"):
        models = _stage_models(stage)
        if models:
            report.warn(IssueCode.SPEECH_MODEL, None, _stage_text(stage, models), f"$.stages[{index}]")


def parse_speech(data: Any, report: Report) -> list[RawCue]:
    """Raw cues of a loaded ``speech-transcript`` document; the service's warnings and models go to *report*."""
    if not isinstance(data, dict):
        raise fatal(IssueCode.INVALID_STRUCTURE, "Expected a JSON object at the top level.", path="$")
    _check_header(data, report)
    # The service's entries first: they are bounded, the parser's own warnings are not.
    _report_warnings(data, report)
    _report_models(data, report)
    speakers = _SpeakerMap(_speaker_labels(data, report))
    cues = _segments(data, speakers, report)
    report.raise_errors()
    speakers.report(report)
    return cues
