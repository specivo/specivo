"""Meetings: correct a transcript's passages and connect them to the tracker (toolset ``meetings``).

Like every meetings wrapper, each runs inside ``held_audit`` (``register.meetings._call``).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import mcp
from specivo.mcp.register.meetings import Ref, _call
from specivo.mcp.tools.meeting_passages import PassageEdit, PassageLinkIn, _edit_passage, _link_passage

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
    annotations=TOOL_ANNOTATIONS["specivo_edit_passage"],
    summary=(
        "Correct a meeting transcript (manage_meetings): op='edit' a passage's text or speaker, 'split' it at "
        "a character offset, 'merge' it with the next one, or 'delete' it. Any change unverifies the transcript."
    ),
    params={
        "ref": "",
        "number": "The passage number (p34 is 34).",
        "op": "edit, split, merge or delete.",
        "text": "edit: the new text.",
        "speaker_label": "edit: the speaker label (new labels are created).",
        "at": "split: the offset in characters.",
        "force": "merge: merge passages of different speakers.",
        "lock_version": "Refuse if the passage changed since.",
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
    async with _call() as (session, user):
        return await _edit_passage(session, user, ref, number, op, edit)


@mcp.tool(
    annotations=TOOL_ANNOTATIONS["specivo_link_passage"],
    summary=(
        "Connect a meeting passage to the tracker: op='link' or 'unlink' an issue or page (target_ref), "
        "'create_issue' from it (subject, tracker; copy_quote), 'decision' or 'action_item' (not recorded yet)."
    ),
    params={
        "ref": "",
        "number": "The passage number (p34 is 34).",
        "op": "link, unlink, create_issue, decision or action_item.",
        "end_number": "link, create_issue: the last passage of a range.",
        "target_ref": "link, unlink: ACME-41 or wiki:ACME/slug.",
        "link_type": "link: discussed (default) or action_for; unlink: one type (default all).",
        "subject": "create_issue: the subject.",
        "tracker": "create_issue: tracker name or id.",
        "assignee": "create_issue: login or id.",
        "description": "create_issue: the description.",
        "project_key": "create_issue: default the meeting's project.",
        "copy_quote": "create_issue: copy the passage into the description.",
        "due_date": "action_item: YYYY-MM-DD.",
        "title": "decision: a short title.",
        "statement": "decision: what was decided.",
    },
)
async def specivo_link_passage(  # noqa: PLR0913 - the parameters are the tool's schema
    ref: Ref,
    number: Number,
    op: Annotated[
        Literal["link", "unlink", "create_issue", "decision", "action_item"],
        Field(description="link, unlink, create_issue, decision or action_item."),
    ],
    end_number: Annotated[
        int | None,
        Field(description="For link and create_issue: the last passage of a range (a later passage).", gt=0),
    ] = None,
    target_ref: Annotated[
        str | None, Field(description="For link and unlink: an issue key (ACME-41) or a wiki page (wiki:ACME/slug).")
    ] = None,
    link_type: Annotated[
        Literal["discussed", "action_for", "created_from"] | None,
        Field(
            description=(
                "For link: discussed (default) or action_for. For unlink: only links of this type (created_from "
                "too); omitted, every link of the passage to the target."
            )
        ),
    ] = None,
    subject: Annotated[str | None, Field(description="For create_issue: the issue's subject.")] = None,
    tracker: Annotated[
        str | None, Field(description="For create_issue: the tracker, by name or id (specivo_list_lookups).")
    ] = None,
    assignee: Annotated[str | None, Field(description="For create_issue: the assignee's login (or id).")] = None,
    description: Annotated[str | None, Field(description="For create_issue: the issue's description.")] = None,
    project_key: Annotated[
        str | None, Field(description="For create_issue: the issue's project; the meeting's when omitted.")
    ] = None,
    copy_quote: Annotated[
        bool | None,
        Field(
            description=(
                "For create_issue: copy the passage text into the description, where every reader of the issue "
                "sees it. Default: true only for an open meeting and an issue of its own project."
            )
        ),
    ] = None,
    due_date: Annotated[str | None, Field(description="For action_item: the due date, YYYY-MM-DD.")] = None,
    title: Annotated[str | None, Field(description="For decision: a short title.")] = None,
    statement: Annotated[str | None, Field(description="For decision: what was decided.")] = None,
) -> str:
    """Connect a passage of a meeting's transcript to issues and pages.

    op='link' links the passage (or the range to end_number) to target_ref
    (needs manage_meetings, and edit_issues or manage_wiki on the target); a
    repeat answers "already linked" and changes nothing. op='unlink' removes
    the passage's links to target_ref (of link_type, or all); a repeat
    answers "not linked". op='create_issue' creates an issue from the passage
    (needs add_issues where it goes) with a created_from link and returns its
    key; the quote is copied into the description only by default for an open
    meeting and an issue of its own project, otherwise only with
    copy_quote=true: copied text is then visible to everyone who reads the
    issue. op='decision' and op='action_item' are not recorded by meetings
    yet and store nothing.

    A meeting you may not open, and a target you may not see, are "not
    found". An agent acting for a person needs that person to open the
    meeting and hold the same permissions. Every link records who made it and
    for whom. Audited.
    """
    data = PassageLinkIn(
        end_number,
        target_ref,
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
    )
    async with _call() as (session, user):
        return await _link_passage(session, user, ref, number, op, data)
