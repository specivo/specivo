"""Audit rows about a chat or a meeting that the reader may not open.

For somebody outside a chat or a restricted meeting it does not exist, and a
project manager who is no member is the first reader that rule is about. The
readers of an agent's steps (the session page, its REST twin, the timeline,
the figures and the evidence trail, all through
``agent_work_session_reads.hidden_steps_clause``) must therefore not show a
row that names one: its ref alone tells that it exists, who works in it and
when. The rule is applied when the rows are read, so older rows are covered.

It fails closed. A row is left out

- when a string anywhere in its ``details`` is a ref (``chat:KEY/1``,
  ``meeting:KEY/1``, with or without an anchor) of one the reader may not
  open, whatever the row is about (a link, a tag, a context pack);
- when the row is about chats or meetings (its event, resource, tool or REST
  route says so) and does not lead to one the reader may open: by resource,
  by ref, or by the ``number`` in its details or route parameters. A row
  about something else of theirs (a source, a series, an erasure) leads to
  none.

Rows that only tell that a list or a report was asked for (:data:`LIST_TOOLS`,
a REST read with no parameter but the project's key) name nothing and stay. A
REST write without a number (a chat or meeting was created, or the row is older
than the stored number) cannot be resolved, so it goes.

A ref of something deleted leads nowhere either, so its rows go too: that it
existed is no more the reader's business than before. Only an instance
administrator, who opens every chat and meeting, is shown every row. A project is found by
its current and its retired keys; where a key has led to two, the chat must
be open to the reader in both.

What an agent typed may name a chat in ways no rule finds (its title, an
address): the text is shown to its person and administrators only
(``audit_search_text``).

A passage link is confirmed, rejected and removed only through its meeting (a
route with the number, or a tool with the ``ref``), which the row names: it is
hidden with the meeting.
The review of other links (``link_review``) logs only the edge's id, but finds
neither a passage link nor a mention in a transcript: its links start in an
issue, a comment or a wiki page.

Accepted limit: ``step_count`` of a session's issue links is stored when the
session is built, for all readers. A step that names one issue and also a chat
or a meeting (a passage linked to the issue) counts on that issue's link and
widens its first and last time; when no other step names the issue, it makes
the link, and the session shows among those that touched the issue. So
somebody who sees the issue but may not open the chat can tell that there were
more steps on it than are listed for them, and when the first or last was, not
what they named. The counts taken for the reader
(``tool_call_count``, the list's total) leave such steps out.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Integer,
    Text,
    and_,
    any_,
    case,
    cast,
    exists,
    false,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.meeting import Meeting
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_scope import is_global_admin
from specivo.services.meeting_visibility import visible_meetings_clause
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User

#: Tools whose rows without a ref tell only that a list or a report of the project was asked for.
LIST_TOOLS = ("list_conversations", "list_meetings", "conversation_report", "conversation_requests")

#: Words in an event, resource, tool or route that make the row one about chats or meetings.
ABOUT_RE = "chat|conversation|meeting|transcript|passage|series"
#: The strings of the details that may hold a ref, alone or inside a text (a search query), any space or case
#: the ref grammar accepts around the scheme.
_REF_VALUES = '$.** ? (@.type() == "string" && @ like_regex "(chat|meeting)[^a-z]*:" flag "is")'
#: Scheme, project key and number of a ref, upper-cased first.
_REF_RE = r"(?<![A-Z])(CHAT|MEETING)[^A-Z]*:[^A-Z]*([A-Z][A-Z0-9_]*)[^A-Z0-9_]*/[^0-9A-Z]*([0-9]{1,9})(?![0-9])"
_NUMBER_RE = "^[0-9]{1,9}$"


@dataclass(frozen=True, slots=True)
class _Open:
    """What the reader may open: the chats, read beforehand, and the rule of meetings.

    No statement joins the ``conv`` schema with core (ADR 0004), so the chats come as two lists: their ids,
    and ``<project id>/<number>``.
    """

    chat_ids: list[int]
    chat_numbers: list[str]
    meetings: ColumnElement[bool]

    def chat(self, row_id: Any) -> ColumnElement[bool]:
        return func.coalesce(id_in(row_id, self.chat_ids), false())

    def meeting(self, row_id: Any) -> ColumnElement[bool]:
        return exists(select(literal(1)).select_from(Meeting).where(Meeting.id == row_id, self.meetings))

    def numbered(self, is_meeting: ColumnElement[bool], projects: Any, number: Any) -> ColumnElement[bool]:
        """Whether the meeting, or else the chat, *number* is open to the reader in each of *projects*."""
        meeting = (
            select(func.bool_and(func.coalesce(self.meetings, false())))
            .select_from(Meeting)
            .where(Meeting.project_id.in_(projects), Meeting.number == number)
            .correlate_except(Meeting)
        )
        named = func.concat(Project.id, "/", number)
        chat = (
            select(func.bool_and(named == any_(cast(literal(self.chat_numbers, ARRAY(Text)), ARRAY(Text)))))
            .select_from(Project)
            .where(Project.id.in_(projects))
            .correlate_except(Project)
        )
        # bool_and over nothing is NULL, and nothing is not open.
        found = case((is_meeting, meeting.scalar_subquery()), else_=chat.scalar_subquery())
        return func.coalesce(found, false())


async def _open_to(session: AsyncSession, viewer: User) -> _Open:
    chat = conversations.Conversation
    clause = await conversations.visible_conversations_clause(session, viewer, kinds=(conversations.KIND_CHAT,))
    rows = (await session.execute(select(chat.id, chat.project_id, chat.number).where(clause))).all()
    return _Open(
        [row_id for row_id, _project, _number in rows],
        [f"{project}/{number}" for _id, project, number in rows],
        await visible_meetings_clause(session, viewer),
    )


def _projects_of(key: ColumnElement[Any]) -> Any:
    """The ids of the projects *key* (upper case) is or was a key of."""
    current = select(Project.id).where(func.upper(Project.key) == key).correlate_except(Project)
    retired = (
        select(ProjectKeyAlias.project_id)
        .where(func.upper(ProjectKeyAlias.old_key) == key)
        .correlate_except(ProjectKeyAlias)
    )
    return current.union_all(retired)


def _detail(name: str) -> ColumnElement[str]:
    return SecurityAuditLog.details.op("->>", return_type=Text)(literal_column(f"'{name}'"))


def _param(name: str) -> ColumnElement[str]:
    return SecurityAuditLog.details.op("#>>", return_type=Text)(literal_column(f"'{{params,{name}}}'::text[]"))


def _number(text: ColumnElement[str]) -> ColumnElement[int | None]:
    """*text* as a number, NULL when it is none (a request's parameter is whatever the caller sent)."""
    return case((text.op("~", is_comparison=True)(_NUMBER_RE), cast(text, Integer)), else_=None)


def _named_refs(may: _Open, *, hidden_only: bool) -> ColumnElement[bool]:
    """Whether the details hold a chat or meeting ref; with *hidden_only*, one the reader may not open."""
    values = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_REF_VALUES), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("detail_conversation_refs")
    )
    text = values.c.value.op("#>>", return_type=Text)(literal_column("'{}'::text[]"))
    ref = func.regexp_matches(func.upper(text), _REF_RE, "g", type_=ARRAY(Text)).column_valued(
        "conversation_ref", joins_implicitly=True
    )
    found = select(literal(1)).select_from(values, ref.scalar_alias)
    if hidden_only:
        found = found.where(not_(may.numbered(ref[1] == "MEETING", _projects_of(ref[2]), cast(ref[3], Integer))))
    return exists(found)


def _about_conversations() -> ColumnElement[bool]:
    return or_(
        *(
            func.coalesce(column.op("~*", is_comparison=True)(ABOUT_RE), false())
            for column in (
                SecurityAuditLog.event_type,
                SecurityAuditLog.resource_type,
                _detail("tool"),
                _detail("route"),
            )
        )
    )


def _is_about_a_meeting() -> ColumnElement[bool]:
    """Whether the ``number`` of a row's details is a meeting's: the ``kind`` it states, else what it is about."""
    about = (SecurityAuditLog.event_type, SecurityAuditLog.resource_type, _detail("tool"))
    return case(
        (_detail("kind").in_(("chat", "meeting")), _detail("kind") == "meeting"),
        else_=or_(
            *(func.coalesce(column.op("~*", is_comparison=True)("meeting|transcript"), false()) for column in about)
        ),
    )


def _leads_to_an_open_one(may: _Open) -> ColumnElement[bool]:
    """Whether a row about chats or meetings leads to one the reader may open, or names none at all."""
    audit = SecurityAuditLog
    route, number = _detail("route"), _number(_detail("number"))
    is_meeting = _is_about_a_meeting()
    is_meeting_route = or_(route.like("%/meetings/%"), func.coalesce(_param("kind"), "") == "meeting")
    route_project = _projects_of(func.upper(func.btrim(_param("project_key"))))
    # A read of a list or a report. A write without a number (something was created) is not known to be open.
    is_list = and_(
        _detail("method") == "GET",
        func.replace(route, "{project_key}", "").not_like("%{%"),
    )
    return case(
        # A conversation row of a meeting (a legal hold) names it by number: its resource is the transcript.
        (and_(audit.resource_type == "conversation", not_(is_meeting)), may.chat(audit.resource_id)),
        (audit.resource_type == "meeting", may.meeting(audit.resource_id)),
        (
            audit.event_type == str(AuditEvent.API_REQUEST),
            or_(
                func.coalesce(is_list, false()),
                may.numbered(is_meeting_route, route_project, _number(_param("number"))),
            ),
        ),
        (_named_refs(may, hidden_only=False), literal_column("true")),
        (
            number.is_not(None),
            may.numbered(is_meeting, select(audit.project_id).correlate(audit), number),
        ),
        else_=func.coalesce(_detail("tool").in_(LIST_TOOLS), false()),
    )


async def hidden_conversations_clause(session: AsyncSession, viewer: User) -> ColumnElement[bool] | None:
    """A predicate keeping the rows that name no chat or meeting *viewer* may not open; None for an administrator."""
    if is_global_admin(viewer):
        return None
    may = await _open_to(session, viewer)
    # A cheap test first: a ref anywhere has its scheme in the details' text.
    may_hold_ref = cast(SecurityAuditLog.details, Text).op("~*", is_comparison=True)("chat|meeting")
    return and_(
        or_(not_(may_hold_ref), not_(_named_refs(may, hidden_only=True))),
        or_(not_(_about_conversations()), _leads_to_an_open_one(may)),
    )


__all__ = ["ABOUT_RE", "LIST_TOOLS", "hidden_conversations_clause"]
