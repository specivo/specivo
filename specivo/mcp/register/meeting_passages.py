"""Meetings: correct a transcript's passages and connect them to the tracker (toolset ``meetings``).

Like every tool call, each runs inside ``held_audit`` (``specivo.mcp.app._get_session_and_user``).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.register.meetings import Ref
from specivo.mcp.tools.meeting_passage_links import PassageLinkIn, Selection, _link_passage
from specivo.mcp.tools.meeting_passages import PassageEdit, _edit_passage
from specivo.mcp.untrusted import UserText

Number = Annotated[
    int, Field(description="The passage number, as specivo_read_transcript prints it (p34 is 34).", gt=0)
]
LockVersion = Annotated[
    int | None,
    Field(
        description=(
            "The passage's lock_version as you read it: the change is refused if someone changed the passage "
            "since. Omitted: the current one is used (the last change wins)."
        ),
        ge=0,
    ),
]


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_edit_passage"],
    summary=(
        "Correct a transcript passage (manage_meetings): op='edit' text or speaker, 'split' at a character "
        "offset, 'merge' with the next, 'delete'. A change unverifies the transcript."
    ),
    params={
        "ref": "",
        "number": "The passage number (p34 is 34).",
        "op": "",
        "text": "",
        "speaker_label": "",
        "at": "Offset in characters.",
        "force": "Merge across speakers.",
        "lock_version": "Refuse if changed since.",
    },
)
async def specivo_edit_passage(
    ref: Ref,
    number: Number,
    op: Annotated[Literal["edit", "split", "merge", "delete"], Field(description="edit, split, merge or delete.")],
    text: Annotated[str | None, Field(description="For edit: the passage's new text (replaces it whole).")] = None,
    speaker_label: Annotated[
        str | None,
        Field(description="For edit: the speaker label; a label the transcript does not have yet is created."),
    ] = None,
    at: Annotated[
        int | None,
        Field(
            description=(
                "For split: where to cut, in characters (Unicode code points) from the start of the stored text. "
                "A cut inside one written character (a Thai letter with its marks, an emoji) moves to its start."
            ),
            gt=0,
        ),
    ] = None,
    force: Annotated[
        bool, Field(description="For merge: merge passages of different speakers (the first one's is kept).")
    ] = False,
    lock_version: LockVersion = None,
) -> str:
    """Correct a passage of a meeting's transcript; needs manage_meetings.

    op='edit' replaces the text and/or the speaker label. op='split' cuts the
    passage at character offset at: the first part keeps the number, the
    second gets a new one (numbers are never reused), later passages keep
    theirs. op='merge' joins the passage with the next one in reading order
    (different speakers only with force). op='delete' removes it; a passage
    that is linked to an issue or page is refused until its links are removed
    with specivo_link_passage(op='unlink').

    The answer prints the passages as they are now (inside the meeting content
    block), their lock_version, and the transcript status: any change to a
    verified transcript makes it unverified, and the answer says so. Marking a
    transcript verified is a person's act, not a tool. Every change is kept in
    the transcript's history with you and the person you act for. A meeting
    you may not open is "not found"; an agent acting for a person needs that
    person to open the meeting and hold manage_meetings. Audited.
    """
    edit = PassageEdit(text, speaker_label, at, force, lock_version)
    async with _get_session_and_user() as (session, user):
        return await _edit_passage(session, user, ref, number, op, edit)


class PartArg(BaseModel):
    """One part of a selection: passages ``from`` to ``to``, words from ``start_offset`` to ``end_offset``."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    first: int = Field(alias="from", gt=0, description="The first passage (p12 is 12).")
    last: int | None = Field(default=None, alias="to", gt=0, description="The last passage; omitted: only the first.")
    start_offset: int | None = Field(
        default=None, ge=0, description="Code point of the first passage where the words begin (omitted: its start)."
    )
    end_offset: int | None = Field(
        default=None, gt=0, description="Code point of the last passage where they stop (omitted: its end)."
    )


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_link_passage"],
    summary=(
        "Connect passages of a meeting (number, parts or excerpt_id): op='link'/'unlink' an issue or page, "
        "'create_issue', 'decision', 'action_item'."
    ),
    params={
        "ref": "",
        "op": "",
        "number": "One passage (p34 is 34).",
        "parts": "[{from, to, start_offset, end_offset}].",
        "excerpt_id": "An excerpt of the meeting.",
        "other_ref": "ACME-41 or wiki:ACME/slug.",
        "link_type": "",
        "subject": "",
        "tracker": "Name or id.",
        "assignee": "Login or id.",
        "description": "",
        "project_key": "Default: the meeting's.",
        "copy_quote": "Copy the quoted text.",
        "due_date": "YYYY-MM-DD.",
        "title": "",
        "statement": "",
        "text": "",
    },
)
async def specivo_link_passage(  # noqa: PLR0913 - the parameters are the tool's schema
    ref: Ref,
    op: Annotated[
        Literal["link", "unlink", "create_issue", "decision", "action_item"],
        Field(description="link, unlink, create_issue, decision or action_item."),
    ],
    number: Annotated[
        int | None,
        Field(
            description=(
                "One passage, as specivo_read_transcript prints it (p34 is 34): the whole passage, or for unlink "
                "the passage whose links go."
            ),
            gt=0,
        ),
    ] = None,
    parts: Annotated[
        list[PartArg] | None,
        Field(
            description=(
                'Passages in one or more parts, e.g. [{"from": 12, "to": 15}, {"from": 31, "to": 33, '
                '"end_offset": 40}]: sorted by time, overlapping or touching parts merged; one quote with "…" '
                "between parts."
            ),
            min_length=1,
        ),
    ] = None,
    excerpt_id: Annotated[
        int | None, Field(description="An excerpt of this meeting (as printed by a link or the excerpts API).", gt=0)
    ] = None,
    other_ref: Annotated[
        str | None, Field(description="For link and unlink: an issue key (ACME-41) or a wiki page (wiki:ACME/slug).")
    ] = None,
    link_type: Annotated[
        Literal["discussed", "action_for", "created_from"] | None,
        Field(
            description=(
                "For link: discussed (default) or action_for. For unlink: only links of this type (created_from "
                "too); omitted, every link taking in the passage to the target."
            )
        ),
    ] = None,
    subject: Annotated[str | None, Field(description="For create_issue: the issue's subject.")] = None,
    tracker: Annotated[
        str | None, Field(description="For create_issue: the tracker, by name or id (specivo_list_lookups).")
    ] = None,
    assignee: Annotated[
        str | None, Field(description="For create_issue and action_item: the assignee's login (or id).")
    ] = None,
    description: Annotated[str | None, Field(description="For create_issue: the issue's description.")] = None,
    project_key: Annotated[
        str | None, Field(description="For create_issue: the issue's project; the meeting's when omitted.")
    ] = None,
    copy_quote: Annotated[
        bool | None,
        Field(
            description=(
                "For create_issue: copy the quoted text into the description, where every reader of the issue "
                "sees it. Default: true only for an open meeting and an issue of its own project, "
                "if that project is not public. Ignored in a meeting with redactions: never copied there."
            )
        ),
    ] = None,
    due_date: Annotated[str | None, Field(description="For action_item: the due date, YYYY-MM-DD.")] = None,
    title: Annotated[str | None, Field(description="For decision: a short title.")] = None,
    statement: Annotated[str | None, Field(description="For decision: what was decided.")] = None,
    text: Annotated[str | None, Field(description="For action_item: what is to be done.")] = None,
) -> str:
    """Connect passages of a meeting's transcript to issues, pages, decisions and action items.

    The passages are a selection: number (one passage), parts (one or more
    ranges, offsets optional; stored sorted by time, overlapping or touching
    parts merged), or excerpt_id (an excerpt of the meeting made before).
    op='link' links the selection to other_ref (needs manage_meetings, and
    edit_issues or manage_wiki on the target); a repeat answers "already
    linked" and changes nothing. op='unlink' removes the links to other_ref
    (of link_type, or all) whose passages take in passage number; a repeat
    answers "not linked". op='create_issue' creates an issue from the
    selection (needs add_issues where it goes) with a created_from link and
    returns its key; the quote is copied into the description only by
    default for an open meeting and an issue of its own (not public)
    project, otherwise only with copy_quote=true: copied text is then visible
    to everyone who reads the issue. In a meeting with any redaction the
    words are never copied, whatever copy_quote says: the issue gets only the
    link, and the answer says why. op='decision' records a decision of the
    meeting's project (title, statement; needs manage_decisions) whose source
    is the selection. op='action_item' records an action item of the meeting
    (text, assignee, due_date; needs manage_meetings), from the selection or,
    without one, for the whole meeting.

    A meeting you may not open, and a target you may not see, are "not
    found". An agent acting for a person needs that person to open the
    meeting and hold the same permissions. Every write records who made it
    and for whom. Audited.
    """
    data = PassageLinkIn(
        other_ref,
        link_type,
        subject,
        tracker,
        assignee,
        description,
        project_key,
        copy_quote,
        due_date,
        title,
        statement,
        text,
    )
    selection = Selection(
        number=number,
        parts=[PartArg.model_validate(p).model_dump(by_alias=True, exclude_none=True) for p in parts]
        if parts is not None
        else None,
        excerpt_id=excerpt_id,
    )
    async with _get_session_and_user() as (session, user):
        return await _link_passage(session, user, ref, op, selection, data)
