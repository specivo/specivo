"""Meetings and the speech service: start a transcription or a playback copy, read the meeting's speech jobs."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.meeting_speech import _meeting_speech
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_meeting_speech"],
    summary=(
        "A meeting's recording and the speech service: op='status' (what may start, jobs), "
        "op='transcribe' or 'convert' (manage_meetings) sends it."
    ),
    params={"ref": "", "op": "status, transcribe or convert.", "confirm_restricted": "Restricted meetings only."},
)
async def specivo_meeting_speech(
    ref: Annotated[str, Field(description="The meeting: meeting:KEY/<number>, e.g. meeting:ACME/12.")],
    op: Annotated[
        Literal["status", "transcribe", "convert"], Field(description="status (default), transcribe or convert.")
    ] = "status",
    confirm_restricted: Annotated[
        bool,
        Field(description="For a restricted meeting: confirms the recording goes to the service status names."),
    ] = False,
) -> str:
    """Send a meeting's uploaded recording to the instance's speech service, or read its speech jobs.

    op='status' prints whether a transcription or a conversion may start
    now (else the first reason: speech_not_available, speech_not_enabled,
    remote_not_allowed, no_recording, redacted_meeting, restricted_meeting)
    and the meeting's jobs with their result. op='transcribe' asks for a
    transcript: a meeting without passages gets it imported as "not
    verified" passages; one with passages gets a pending import that a
    person reviews in the meeting page (seven days). op='convert' asks for a
    playback copy that becomes the meeting's recording. Both need
    manage_meetings, for you and the person you work for; both of you are
    recorded on the job. The project must opt in; a restricted meeting needs
    a participant and confirm_restricted=true. Audited.
    """
    async with _get_session_and_user() as (session, user):
        return await _meeting_speech(session, user, ref, op, confirm_restricted)
