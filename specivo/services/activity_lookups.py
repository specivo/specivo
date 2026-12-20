"""Names for the ids an issue's history holds.

A field change in an issue's history keeps the ids of the records it names
(``status_id``, ``fixed_version_id``, …), and readers are shown the records'
names. The issue page, the activity partial that pages through the feed, the
REST API and the MCP tools build the same maps here, so a change reads the
same everywhere and names, and leaves out, the same things for one reader.

A value that is not an id (imported history keeps the source's text for a
record that was not imported) has no entry, and the feed shows it as stored.

Imported custom field changes whose values name a person or a version
(``cf_user`` / ``cf_version`` details) are named by the same maps, and by the
same rules, as an assignee or a target version.

A custom field change is labelled by the field's name, the ``title`` its
metadata schema gives it, or else its key humanised (see
:mod:`specivo.services.metadata_fields`); so is a key of the issue's metadata.
The values an issue's user and version fields hold are named by the same maps
and rules as history names them (:func:`metadata_value_names`).

A file attached or removed (an ``attachment`` detail) is named by its
attachment's file name when the reader may open that file, and otherwise by
the name the detail stored (the file may be gone). A visitor without an
account, who is shown no files, is shown no such change.

An issue generated from a recurring pattern (a ``recurring`` detail) names
the pattern by its current name, only when the reader may see the pattern
(``pattern_visibility``: a private pattern only for its owners). The name
stored at generation is never shown, so a hidden pattern's name cannot leak;
the change itself stays, without a name.

A sprint started or completed (a ``sprint`` detail) is named by the sprint's
current name, by the rule sprint changes follow: only when the reader may
open the sprint's project. The detail also stores the name the sprint had,
but that is never what is shown: a change whose sprint cannot be named (it
was deleted, or the issue has since moved to a project whose reader may not
open the sprint's) is left out, so the stored name cannot leak.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import ColumnElement, and_, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.attachment import Attachment
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.journal import (
    ATTACHMENT_DETAIL,
    CF_USER,
    CF_VERSION,
    RECURRING_DETAIL,
    RELATION_DELAY_DETAIL,
    SCHEDULE_DETAIL,
    SPRINT_DETAIL,
    Journal,
    JournalDetail,
)
from specivo.models.lookups import IssueCategory, IssuePriority, IssueStatus, Tracker
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.metadata_fields import field_labels, field_refs, humanise, issue_schemas
from specivo.services.metadata_fields import referenced_ids as metadata_ids
from specivo.services.project_service import ProjectService
from specivo.services.user_listing import visible_users_clause

# Attributes whose names are looked up from the ids the history holds.
_LOADED_ATTRIBUTES = (
    "status_id",
    "tracker_id",
    "priority_id",
    "sprint_id",
    "fixed_version_id",
    "category_id",
    "project_id",
    "assigned_to_id",
)
# Records any reader may see named, whatever project the issue is in.
_GLOBAL_LOOKUPS: dict[str, Any] = {"status_id": IssueStatus, "tracker_id": Tracker, "priority_id": IssuePriority}

_project_svc = ProjectService()

# A value that reads as an issue's display key, ``KEY-N``.
_ISSUE_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)-(\d+)$")

# The lookup map holding the parent and relation keys the feed leaves out, as ``{key: ""}``.
HIDDEN_PARENTS = "parent_id_hidden"
PARENT_KEYS = "parent_id"
# The lookup map naming the files attachment changes name, ``{attachment id: file name}``.
ATTACHMENTS = "attachment"
# The lookup map naming the custom fields of the issues' projects, ``{metadata key: field name}``.
FIELD_LABELS = "custom_field_labels"
# The lookup map giving the project key of each sprint named, ``{sprint id: project key}``, for links.
SPRINT_PROJECTS = "sprint_project_key"
# The lookup map naming the recurring patterns the reader may see, ``{pattern id: current name}``.
PATTERNS = "recurring_pattern"
# Custom field changes, whose ``prop_key`` is the field's metadata key.
_CUSTOM_FIELD_PROPERTIES = frozenset({"cf", CF_USER, CF_VERSION})

# Attributes whose values are ids the feed names.
_NAMED_ATTRIBUTES = frozenset(_LOADED_ATTRIBUTES)
# Custom field changes whose values are ids, and the attribute whose map names them.
_NAMED_CUSTOM_FIELDS = {CF_USER: "assigned_to_id", CF_VERSION: "fixed_version_id"}


def lookup_key(prop: str, prop_key: str) -> str | None:
    """Return the map naming a field change's values, or ``None`` when they are not ids."""
    if prop == "attr":
        return prop_key if prop_key in _NAMED_ATTRIBUTES else None
    return _NAMED_CUSTOM_FIELDS.get(prop)


def is_parent_change(detail: JournalDetail) -> bool:
    return detail.property == "attr" and detail.prop_key == "parent_id"


def names_an_issue(detail: JournalDetail) -> bool:
    """Whether *detail* names another issue by key: a parent, relation or relation delay change."""
    return detail.property in ("relation", RELATION_DELAY_DETAIL) or is_parent_change(detail)


def _issue_keys_of(detail: JournalDetail) -> tuple[str | None, ...]:
    """The fields of *detail* that may hold another issue's key (a delay change keeps it in ``prop_key``)."""
    if detail.property == RELATION_DELAY_DETAIL:
        return (detail.prop_key,)
    return (detail.old_value, detail.new_value)


def _keys_an_issue(detail: JournalDetail) -> bool:
    """Whether *detail* may hold another issue's key: a parent, relation or scheduling cascade change."""
    return names_an_issue(detail) or detail.property == SCHEDULE_DETAIL


class ActivityLookups(dict[str, dict[str, str]]):
    """``{map: {id as text: name}}``, and how a field change reads through it."""

    def name(self, detail: JournalDetail, value: str | None) -> str | None:
        """Return the name for one of *detail*'s values, or ``None`` to show the value as stored.

        An attachment change's value is the file name it stored; it is named
        by the file's current name when the reader may open the file, else as
        stored.
        """
        if detail.property == ATTACHMENT_DETAIL:
            if value is None:
                return None
            return self.get(ATTACHMENTS, {}).get(detail.prop_key) or value
        by_id = _NAMED_BY_ID.get(detail.property)
        if by_id is not None:
            # Only the record's id (the old value) is named; the new value is
            # the stored name, never shown in place of the current one.
            return by_id(self, detail) if value is not None and value == detail.old_value else None
        if is_parent_change(detail) and value is not None:
            return self.get(PARENT_KEYS, {}).get(value)
        key = lookup_key(detail.property, detail.prop_key)
        if key is None or value is None:
            return None
        return self.get(key, {}).get(str(value))

    def field_label(self, detail: JournalDetail) -> str | None:
        """The name of the custom field a change is about, or ``None`` for a change of anything else."""
        if detail.property not in _CUSTOM_FIELD_PROPERTIES:
            return None
        return self.metadata_label(detail.prop_key)

    def metadata_label(self, key: str) -> str:
        """The name of the metadata field *key*: its schema's title, else the key humanised."""
        return self.get(FIELD_LABELS, {}).get(key) or humanise(key)

    def sprint_name(self, detail: JournalDetail) -> str | None:
        """The current name of the sprint a sprint started/completed change is about, or ``None``."""
        return self.get("sprint_id", {}).get(str(detail.old_value))

    def pattern_name(self, detail: JournalDetail) -> str | None:
        """The current name of the recurring pattern an issue was generated from, when the reader may see it."""
        return self.get(PATTERNS, {}).get(str(detail.old_value))

    def sprint_project_key(self, detail: JournalDetail) -> str | None:
        """The key of the project the sprint of a sprint started/completed change belongs to."""
        return self.get(SPRINT_PROJECTS, {}).get(str(detail.old_value))

    def schedule_ref(self, detail: JournalDetail, *, anonymous: bool) -> str | None:
        """The key of the issue a cascade move followed (or moved with), when this reader may see it, else None.

        The move itself is always shown; only the key is left out, so the line
        reads "follows a preceding issue" for a reader who may not see it.
        Fails closed: without the lookups, or for a visitor without an
        account, no key is shown.
        """
        if detail.property != SCHEDULE_DETAIL or anonymous or not detail.new_value:
            return None
        hidden = self.get(HIDDEN_PARENTS)
        return None if hidden is None or detail.new_value in hidden else detail.new_value

    def shown_value(self, detail: JournalDetail, value: str | None, *, anonymous: bool) -> str | None:
        """*value* of *detail* as a reader may be given it raw: a cascade move's key only when it is visible."""
        if detail.property == SCHEDULE_DETAIL and value is not None and value == detail.new_value:
            return self.schedule_ref(detail, anonymous=anonymous)
        if detail.property == RECURRING_DETAIL and value is not None and value == detail.new_value:
            # The name stored at generation: given as the pattern is named now, or not at all.
            return self.pattern_name(detail)
        return value

    def attachment_name(self, detail: JournalDetail) -> str | None:
        """Return the file name of an attachment change, or ``None`` when it has none to show."""
        return self.name(detail, detail.new_value) or self.name(detail, detail.old_value)

    def hides(self, detail: JournalDetail, *, anonymous: bool) -> bool:
        """Whether the feed leaves *detail* out for this reader.

        A visitor without an account may open no file, and is shown no file
        attached or removed either.

        A relation or parent change names another issue by key, and a visitor
        without an account is shown none of them. For anyone else such a change
        is left out when its key does not resolve to an issue they may see (see
        :func:`_hidden_parents`), as the relations list leaves out a relation to
        an issue the reader cannot see; without that list, every one is.
        """
        if detail.property == ATTACHMENT_DETAIL:
            return anonymous
        if detail.property == SPRINT_DETAIL:
            return self.sprint_name(detail) is None
        if not names_an_issue(detail):
            return False
        if anonymous:
            return True
        hidden = self.get(HIDDEN_PARENTS)
        return hidden is None or any(value in hidden for value in _issue_keys_of(detail))


#: Changes that keep a record's id as the old value and its name then as the new value, and how each is named now.
_NAMED_BY_ID = {SPRINT_DETAIL: ActivityLookups.sprint_name, RECURRING_DETAIL: ActivityLookups.pattern_name}


def referenced_ids(journals: Iterable[Journal]) -> dict[str, set[int]]:
    """Return the ids the journals' field changes name, by lookup map, ignoring values that are not ids."""
    referenced: dict[str, set[int]] = {key: set() for key in _LOADED_ATTRIBUTES}
    for journal in journals:
        for detail in journal.details:
            if detail.property == SPRINT_DETAIL:
                if detail.old_value is not None and str(detail.old_value).isdigit():
                    referenced["sprint_id"].add(int(detail.old_value))
                continue
            key = lookup_key(detail.property, detail.prop_key)
            ids = referenced.get(key) if key is not None else None
            if ids is None:
                continue
            for value in (detail.old_value, detail.new_value):
                if value is not None and str(value).isdigit():
                    ids.add(int(value))
    return referenced


async def activity_lookup_maps(
    db: AsyncSession,
    user: User,
    journals: Iterable[Journal],
    *,
    members: Sequence[dict[str, Any]] = (),
    sprint_id: int | None = None,
    people_by_login: bool = True,
    schemas_by_project: dict[int, list[Any]] | None = None,
) -> ActivityLookups:
    """Return ``{map: {id as text: name}}`` for the activity feed of *journals*.

    Every name is loaded for the ids the history names, from the database, so
    a record another worker created or renamed reads as it is now. Statuses,
    trackers and priorities (inactive ones too) are named for any reader;
    versions, sprints and categories are named
    only when *user* may open their project; so is a project (imported history
    records moves between projects). A parent change naming an issue *user*
    may not see is listed under :data:`HIDDEN_PARENTS` for the feed to leave
    out. A former assignee who is no longer a member only
    when *user* may see them. Signed-in readers see people by login, an
    anonymous visitor by display name; with *people_by_login* off (the API's
    convention), everyone by display name. *members*, the issue's project's
    members, are named without a further check. People and versions an
    imported custom field change names are named by the same rules.
    *schemas_by_project* holds issue metadata schemas the caller has loaded
    already (project id to schemas); only the other projects' are read.

    The project limit of the authenticating API key applies through the
    access rules themselves (``specivo.services.api_key_scope``): records,
    parents and people outside the key's projects are not named.
    """
    referenced = referenced_ids(journals)
    readable = await _project_svc.accessible_projects_clause(db, user)
    if sprint_id is not None:
        referenced["sprint_id"].add(sprint_id)
    sprint_names, sprint_projects = await _sprints(db, readable, referenced["sprint_id"])
    hidden_parents, parent_keys = await _hidden_parents(db, user, journals)

    return ActivityLookups(
        {
            **{key: await _global_names(db, model, referenced[key]) for key, model in _GLOBAL_LOOKUPS.items()},
            "assigned_to_id": await _people(db, user, referenced["assigned_to_id"], members, by_login=people_by_login),
            "sprint_id": sprint_names,
            SPRINT_PROJECTS: sprint_projects,
            "fixed_version_id": await _names(db, readable, Version, referenced["fixed_version_id"]),
            "category_id": await _names(db, readable, IssueCategory, referenced["category_id"]),
            "project_id": await _projects(db, readable, referenced["project_id"]),
            HIDDEN_PARENTS: hidden_parents,
            PARENT_KEYS: parent_keys,
            PATTERNS: await _patterns(db, user, journals),
            ATTACHMENTS: await _attachments(db, user, journals),
            FIELD_LABELS: field_labels(await _journal_schemas(db, journals, schemas_by_project or {})),
        }
    )


async def _journal_schemas(db: AsyncSession, journals: Iterable[Journal], known: dict[int, list[Any]]) -> list[Any]:
    """The issue metadata schemas of the journals' projects, reading only those not in *known*."""
    project_ids = {j.project_id for j in journals if j.project_id}
    missing = project_ids - known.keys()
    loaded = await issue_schemas(db, missing) if missing else []
    have = [
        schema
        for project_id in sorted(project_ids & known.keys())
        for schema in sorted(known[project_id], key=lambda s: (s.tracker_id is not None, s.name))
    ]
    return sorted([*have, *loaded], key=lambda s: (s.project_id, s.tracker_id is not None, s.name))


async def metadata_value_names(
    db: AsyncSession,
    user: User,
    schemas: Iterable[Any],
    metadata: dict[str, Any] | None,
    *,
    members: Sequence[dict[str, Any]] = (),
    people_by_login: bool = True,
) -> dict[str, dict[str, str]]:
    """Name the people and versions an issue's user and version fields hold: ``{key: {id as text: name}}``.

    By the rules the history names them by (:func:`activity_lookup_maps`): a
    member of the issue's project by login, anyone else only when *user* may
    see them; a version only when *user* may open its project. An id left out
    shows as stored.
    """
    refs = field_refs(schemas)
    ids = metadata_ids(metadata, refs)
    if not ids["user"] and not ids["version"]:
        return {}
    people = await _people(db, user, ids["user"], members, by_login=people_by_login) if ids["user"] else {}
    readable = await _project_svc.accessible_projects_clause(db, user)
    versions = await _names(db, readable, Version, ids["version"])
    named: dict[str, dict[str, str]] = {}
    for key, kind in refs.items():
        found = people if kind == "user" else versions
        single = metadata_ids({key: (metadata or {}).get(key)}, {key: kind})[kind]
        names = {str(i): found[str(i)] for i in single if str(i) in found}
        if names:
            named[key] = names
    return named


async def _global_names(db: AsyncSession, model: Any, ids: set[int]) -> dict[str, str]:
    """Name the records of *model* (a status, tracker or priority) the history names."""
    if not ids:
        return {}
    rows = (await db.execute(select(model.id, model.name).where(model.id.in_(ids)))).all()
    return {str(row.id): row.name for row in rows}


async def _names(db: AsyncSession, readable: ColumnElement[bool] | None, model: Any, ids: set[int]) -> dict[str, str]:
    """Name the records of *model* (each belongs to a project) whose project the reader may open.

    The rule version sharing follows too: sharing decides which projects a
    version reaches, never that a reader sees one whose own project they
    cannot open. An id left out shows as stored.
    """
    if not ids:
        return {}
    stmt = select(model.id, model.name).join(Project, Project.id == model.project_id).where(model.id.in_(ids))
    if readable is not None:
        stmt = stmt.where(readable)
    return {str(row.id): row.name for row in (await db.execute(stmt)).all()}


async def _sprints(
    db: AsyncSession, readable: ColumnElement[bool] | None, ids: set[int]
) -> tuple[dict[str, str], dict[str, str]]:
    """Name the sprints whose project the reader may open, and give each one's project key, as :func:`_names`."""
    if not ids:
        return {}, {}
    stmt = (
        select(Sprint.id, Sprint.name, Project.key)
        .join(Project, Project.id == Sprint.project_id)
        .where(Sprint.id.in_(ids))
    )
    if readable is not None:
        stmt = stmt.where(readable)
    rows = (await db.execute(stmt)).all()
    return {str(r.id): r.name for r in rows}, {str(r.id): r.key for r in rows}


async def _hidden_parents(
    db: AsyncSession, user: User, journals: Iterable[Journal]
) -> tuple[dict[str, str], dict[str, str]]:
    """Return hidden reference values and the current display keys of visible numeric parent ids.

    Imported changes may store display keys. Resolve those through the current
    key and aliases, and leave legacy references like `#123` as written.
    Missing and unreadable parent ids and issue keys hide the entire change.
    The same issue visibility rule covers administrators, including module-off
    projects and API key project limits.
    """
    keys = _history_issue_keys(journals)
    parent_ids = {
        value
        for journal in journals
        for detail in journal.details
        if is_parent_change(detail)
        for value in _issue_keys_of(detail)
        if value and value.isascii() and value.isdecimal()
    }
    resolved = await _resolve_issue_keys(db, set(keys)) if keys else {}
    numeric_ids = {issue_id for value in parent_ids if len(value) <= 10 and (issue_id := int(value)) < 2**31}
    ids = numeric_ids | set(resolved.values())
    visible = await _visible_issue_keys(db, user, ids)
    hidden = {value: "" for key, values in keys.items() if resolved.get(key) not in visible for value in values}
    parent_keys = {str(issue_id): key for issue_id, key in visible.items() if str(issue_id) in parent_ids}
    hidden.update(dict.fromkeys(parent_ids - parent_keys.keys(), ""))
    return hidden, parent_keys


def _history_issue_keys(journals: Iterable[Journal]) -> dict[tuple[str, int], set[str]]:
    """Group issue keys in history by their normalised form for alias resolution."""
    keys: dict[tuple[str, int], set[str]] = {}
    for journal in journals:
        for detail in journal.details:
            if not _keys_an_issue(detail):
                continue
            for value in _issue_keys_of(detail):
                match = _ISSUE_KEY.match(value or "")
                if match:
                    keys.setdefault((match[1].upper(), int(match[2])), set()).add(str(value))
    return keys


async def _visible_issue_keys(db: AsyncSession, user: User, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    from specivo.services.issue_service import IssueService

    stmt = select(Issue.id, Issue.project_key, Issue.sequence_number).where(id_in(Issue.id, ids))
    clause = await IssueService().visible_issues_clause(db, user)
    if clause is not None:
        stmt = stmt.where(clause)
    return {issue_id: f"{project_key}-{number}" for issue_id, project_key, number in (await db.execute(stmt)).all()}


async def _resolve_issue_keys(db: AsyncSession, keys: set[tuple[str, int]]) -> dict[tuple[str, int], int]:
    """Return the issue id each ``(project key, number)`` names, as ``IssueService.get_by_display_key`` finds it."""
    resolved: dict[tuple[str, int], int] = {}
    rows = await db.execute(
        select(Issue.project_key, Issue.sequence_number, Issue.id).where(
            tuple_(Issue.project_key, Issue.sequence_number).in_(keys)
        )
    )
    resolved.update({(key, number): issue_id for key, number, issue_id in rows.all()})

    missing = keys - resolved.keys()
    if missing:
        rows = await db.execute(
            select(IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number, IssueRefAlias.issue_id).where(
                tuple_(IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number).in_(missing)
            )
        )
        resolved.update({(key, number): issue_id for key, number, issue_id in rows.all()})

    missing = keys - resolved.keys()
    if missing:
        renamed = dict(
            (
                await db.execute(
                    select(ProjectKeyAlias.old_key, ProjectKeyAlias.project_id).where(
                        ProjectKeyAlias.old_key.in_({key for key, _ in missing})
                    )
                )
            ).all()
        )
        wanted = {(renamed[key], number): (key, number) for key, number in missing if key in renamed}
        if wanted:
            rows = await db.execute(
                select(Issue.project_id, Issue.sequence_number, Issue.id).where(
                    tuple_(Issue.project_id, Issue.sequence_number).in_(set(wanted))
                )
            )
            for row in rows.all():
                resolved[wanted[(int(row.project_id), int(row.sequence_number))]] = int(row.id)
    return resolved


async def _attachments(db: AsyncSession, user: User, journals: Iterable[Journal]) -> dict[str, str]:
    """Name the files the journals' attachment changes name, those *user* may open.

    A file is named when it is attached to an issue *user* may see, or to a
    comment on one that is not a private note (admins see those too), as the
    attachment list and downloads decide. Anyone else's file, and a file that
    is gone, is named by what the change stored.
    """
    ids = {
        int(detail.prop_key)
        for journal in journals
        for detail in journal.details
        if detail.property == ATTACHMENT_DETAIL and detail.prop_key.isdigit()
    }
    if not ids or user.is_anonymous:
        return {}

    from specivo.services.issue_service import IssueService

    issue_ids = select(Issue.id)
    clause = await IssueService().visible_issues_clause(db, user)
    if clause is not None:
        issue_ids = issue_ids.where(clause)
    journal_ids = select(Journal.id).where(Journal.issue_id.in_(issue_ids))
    if not acts_as_admin(user):
        journal_ids = journal_ids.where(Journal.is_private.is_(False))
    stmt = select(Attachment.id, Attachment.filename).where(
        Attachment.id.in_(ids),
        or_(
            and_(Attachment.container_type == "Issue", Attachment.container_id.in_(issue_ids)),
            and_(Attachment.container_type == "Journal", Attachment.container_id.in_(journal_ids)),
        ),
    )
    return {str(row.id): row.filename for row in (await db.execute(stmt)).all()}


async def _patterns(db: AsyncSession, user: User, journals: Iterable[Journal]) -> dict[str, str]:
    """Name the recurring patterns the journals' ``recurring`` changes name, those *user* may see."""
    ids = {
        int(detail.old_value)
        for journal in journals
        for detail in journal.details
        if detail.property == RECURRING_DETAIL and detail.old_value is not None and detail.old_value.isdigit()
    }
    if not ids:
        return {}
    from specivo.services.pattern_visibility import visible_in_projects_clause

    project_ids = select(RecurringPattern.project_id).where(RecurringPattern.id.in_(ids))
    projects = list((await db.scalars(select(Project).where(Project.id.in_(project_ids)))).all())
    stmt = select(RecurringPattern.id, RecurringPattern.name).where(
        RecurringPattern.id.in_(ids), await visible_in_projects_clause(db, user, projects)
    )
    return {str(row.id): row.name for row in (await db.execute(stmt)).all()}


async def _projects(db: AsyncSession, readable: ColumnElement[bool] | None, ids: set[int]) -> dict[str, str]:
    if not ids:
        return {}
    stmt = select(Project.id, Project.name).where(Project.id.in_(ids))
    if readable is not None:
        stmt = stmt.where(readable)
    return {str(row.id): row.name for row in (await db.execute(stmt)).all()}


async def _people(
    db: AsyncSession, user: User, ids: set[int], members: Sequence[dict[str, Any]], *, by_login: bool
) -> dict[str, str]:
    if user.is_anonymous or not by_login:
        # The member list names people by login. An anonymous visitor (and an
        # API caller) gets display names, only for the people the history
        # actually mentions, and only for those the reader may see: for the
        # anonymous user, members of the projects it can open. Anyone else
        # shows as stored.
        if not ids:
            return {}
        stmt = select(User.id, User.display_name).where(User.id.in_(ids))
        visible = await visible_users_clause(db, user)
        if visible is not None:
            stmt = stmt.where(visible)
        return {str(row.id): row.display_name for row in (await db.execute(stmt)).all()}

    people = {str(m.get("user_id", m.get("id", ""))): m.get("login", m.get("display_name", "")) for m in members}
    # History can name people who are no longer members (imported history
    # often does); they are named when the reader may see them.
    former = {uid for uid in ids if str(uid) not in people}
    if former:
        stmt = select(User.id, User.login).where(User.id.in_(former))
        visible = await visible_users_clause(db, user)
        if visible is not None:
            stmt = stmt.where(visible)
        people.update({str(row.id): row.login for row in (await db.execute(stmt)).all()})
    return people


def detail_names(names: ActivityLookups, detail: JournalDetail) -> tuple[str | None, str | None]:
    """Return the names of a field change's old and new values, ``None`` for a value that has none to show."""
    return names.name(detail, detail.old_value), names.name(detail, detail.new_value)
