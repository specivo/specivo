"""factory_boy factories for meetings, external participants, speakers and passages.

``project_id`` must be overridden with a real project id. A meeting built
here bypasses ``MeetingService.create``: give it a ``number`` that is unique
in its project (the factory's sequence is) and remember that the project's
``meeting_sequence`` is not advanced.

Usage::

    meeting = MeetingFactory.build(project_id=project.id, author_id=author.id, visibility="participants")
    db.add(meeting)
    await db.flush()
"""

from __future__ import annotations

from datetime import UTC, datetime

import factory

from specivo.models.meeting import ExternalParticipant, Meeting
from specivo.models.passage import MeetingSpeaker, Passage, normalize_label


class MeetingFactory(factory.Factory):
    class Meta:
        model = Meeting

    project_id = 1
    number = factory.Sequence(lambda n: n + 1)
    title = factory.Sequence(lambda n: f"Planning meeting {n}")
    starts_at = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    ends_at = None
    timezone = "UTC"
    location = None
    status = "scheduled"
    transcript_status = "none"
    visibility = "project"
    author_id = None


class ExternalParticipantFactory(factory.Factory):
    class Meta:
        model = ExternalParticipant

    project_id = 1
    name = factory.Sequence(lambda n: f"Guest {n}")
    email = None
    organisation = None


class MeetingSpeakerFactory(factory.Factory):
    """An unmapped speaker label; override ``meeting_id``."""

    class Meta:
        model = MeetingSpeaker

    meeting_id = 1
    label = factory.Sequence(lambda n: f"Speaker {n}")
    label_normalized = factory.LazyAttribute(lambda o: normalize_label(o.label))


class PassageFactory(factory.Factory):
    """A passage of a meeting; override ``meeting_id``, ``project_id`` and, for more than one, ``number``.

    Built here it bypasses ``TranscriptService``: the meeting's
    ``passage_sequence`` is not advanced, so give numbers above it.
    """

    class Meta:
        model = Passage

    meeting_id = 1
    project_id = 1
    number = factory.Sequence(lambda n: n + 1)
    position = factory.LazyAttribute(lambda o: o.number)
    speaker_id = None
    start_ms = None
    end_ms = None
    text = factory.Sequence(lambda n: f"Passage text {n}.")
