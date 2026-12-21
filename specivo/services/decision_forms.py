"""The decision form of the web pages: prefilled values, reading what was posted, and the writes it makes.

**Prefill** (:func:`prefill`): "Record decision" on an issue, a comment or a
wiki page opens the form with ``source`` set; "Record as decision" adds a
title, a status and an item to link as ``relates``; "Record a new decision
that replaces this one" adds ``supersedes`` and the old decision's title
(only the title: a statement would make the address too long, and the new
decision states its own).

**Source** (:func:`describe_source`): what the form says about the source it
was opened with, only when the writer may open it; with a warning when the
source is a private issue or a private comment, because the statement
will be visible to everyone who reads the project's decisions.

**Deciders** are typed as one line: logins and names separated by commas. A
token that is the login of a person the writer may see is that user; any
other token is kept as a name, as written. A token in double quotes is
always a name, and so is one equal to a name the decision already has.

**Edits** send only what the form changed against the values it was
rendered with (``*_was`` fields): a source the writer cannot see is not in
the form, so leaving that field alone keeps it; the form says that there is
one (:func:`has_hidden_source`), never what it is, and that it cannot be
changed: typing a source there is refused under the field, with the text kept. Deciders the writer cannot
see are not in the form either; the form counts them, and saving keeps them
whatever the field says (``DecisionService.update``).

The writes go through ``DecisionService`` and ``decision_relations`` with the
``web`` channel: the same permission checks, "on behalf of" guard and audit
as the REST API. A refusal comes back as a sentence for the field it is about.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select

from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.decision import (
    DECIDER_NAME_MAX,
    LINK_RELATES,
    LINK_TYPES,
    STATUS_SUPERSEDED,
    TITLE_MAX,
    Decision,
    DecisionDecider,
)
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.user import User
from specivo.schemas.decision import MAX_DECIDERS, REF_MAX, TEXT_MAX, DeciderIn, DecisionCreate, DecisionUpdate
from specivo.services import decision_access, decision_relations
from specivo.services.acting_principal import OnBehalfOfError
from specivo.services.decision_items import describe, resolve_source
from specivo.services.decision_service import CHANNEL_WEB, DecisionService, decision_number
from specivo.services.nameable_users import viewers_users_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.schemas.decision import DeciderOut, DecisionOut

_decisions = DecisionService()

#: The form's text fields, as posted.
FIELDS: tuple[str, ...] = (
    "title",
    "statement",
    "rationale",
    "status",
    "decided_on",
    "needs_implementation",
    "deciders",
    "source",
    "supersedes",
    "relates",
    "lock_version",
    "deciders_was",
    "source_was",
    "status_was",
    "by",
    "link_type",
    "target",
)
#: The statuses the form offers (``superseded`` comes only from superseding).
FORM_STATUSES: tuple[str, ...] = ("accepted", "proposed", "rejected")
#: Errors that are about the whole form, not one field.
FORM_ERROR = "_form"
_SPLIT = re.compile(r"[,\n;]+")
# A name in double quotes keeps its commas and semicolons ("Smith, J."); see decider_token.
_TOKEN = re.compile(r'"([^"\n]*)"|([^,\n;"]+)')


class FormErrors(dict[str, str]):
    """Field name to the sentence shown under it (``_form`` for the whole form).

    ``conflict``: the write was refused because someone saved the decision
    since the form was opened (a stale ``lock_version``).
    """

    conflict: bool = False

    @classmethod
    def stale(cls, message: str) -> FormErrors:
        errors = cls({FORM_ERROR: message})
        errors.conflict = True
        return errors


def _clip(value: str, limit: int) -> str:
    return value[:limit]


def prefill(params: dict[str, str]) -> dict[str, str]:
    """The new-decision form's starting values from the address (see the module docstring)."""
    status = params.get("status", "")
    return {
        "title": _clip(params.get("title", "").strip(), TITLE_MAX),
        "statement": _clip(params.get("statement", ""), TEXT_MAX),
        "status": status if status in FORM_STATUSES else "accepted",
        "source": _clip(params.get("source", "").strip(), REF_MAX),
        "supersedes": params.get("supersedes", "").strip()[:10],
        "relates": _clip(params.get("relates", "").strip(), REF_MAX),
        "needs_implementation": "1",
    }


def deciders_text(deciders: list[DeciderOut]) -> str:
    """The deciders as the form edits them: logins and names, comma-separated (hidden users left out)."""
    return ", ".join(_decider_token(d) for d in deciders if not d.hidden and (d.login or d.name))


def _decider_token(d: DeciderOut) -> str:
    """A login as is; a name in double quotes when it holds a separator, so it reads back as one name."""
    if d.login:
        return d.login
    name = (d.name or "").replace('"', "'")
    return f'"{name}"' if any(sep in name for sep in ",;") else name


def form_of(out: DecisionOut) -> dict[str, str]:
    """The edit form's values for a decision as its writer sees it."""
    deciders = deciders_text(out.deciders)
    source = out.source.ref if out.source is not None else ""
    return {
        "title": out.title,
        "statement": out.statement,
        "rationale": out.rationale or "",
        "status": out.status,
        "decided_on": out.decided_on.isoformat() if out.decided_on else "",
        "needs_implementation": "1" if out.needs_implementation else "",
        "deciders": deciders,
        "deciders_was": deciders,
        "source": source,
        "source_was": source,
        "status_was": out.status,
        "lock_version": str(out.lock_version),
    }


async def has_hidden_source(session: AsyncSession, writer: User, decision: Decision) -> bool:
    """Whether *decision* has a live source *writer* may not open, so may not change; the form says so, never what."""
    return await decision_access.source_locked(session, writer, decision)


def posted(raw: dict[str, Any]) -> dict[str, str]:
    """The form's fields from a posted form (strings only, unknown fields dropped)."""
    return {name: str(raw[name]) for name in FIELDS if isinstance(raw.get(name), str)}


# ---------------------------------------------------------------------------
# The source the form was opened with
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceInfo:
    type: str
    ref: str
    title: str
    url: str | None
    private: bool


async def describe_source(session: AsyncSession, writer: User, ref: str) -> SourceInfo | None:
    """The source *ref* names, if *writer* may open it; else None (said nothing about)."""
    if not ref:
        return None
    try:
        source = await resolve_source(session, writer, ref)
    except AppError:
        return None
    shown = await describe(session, writer, source)
    if shown is None:
        return None
    kind, shown_ref, url = shown["type"], shown["ref"], shown["url"]
    if source.passage is not None:
        # Not stored yet (the write makes its excerpt): the passage as the ref names it.
        kind, shown_ref = "passage", f"{shown_ref}#p{source.passage.number}"
        url = f"{url}#p{source.passage.number}" if url else url
    return SourceInfo(kind, shown_ref, shown["title"], url, await _private(session, source))


async def _private(session: AsyncSession, source: Any) -> bool:
    if source.meeting_id is not None:
        return bool(source.restricted)
    if source.journal_id is not None:
        journal = await session.get(Journal, source.journal_id)
        if journal is not None and journal.is_private:
            return True
        issue_id = journal.issue_id if journal is not None else None
    else:
        issue_id = source.issue_id
    if issue_id is None:
        return False
    return bool(await session.scalar(select(Issue.is_private).where(Issue.id == issue_id)))


# ---------------------------------------------------------------------------
# Reading the form
# ---------------------------------------------------------------------------


def _tokens(text: str) -> list[tuple[str, bool]]:
    """The comma-separated entries of *text*, trimmed, each once (any case), with whether it was in double quotes."""
    tokens: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for quoted, bare in _TOKEN.findall(text or ""):
        token = (quoted or bare).strip()
        if token and token.lower() not in seen:
            seen.add(token.lower())
            tokens.append((token, bool(quoted)))
    return tokens


async def _known_logins(session: AsyncSession, writer: User, tokens: list[str]) -> set[str]:
    """The tokens (lower case) that are logins of people *writer*, and the person an agent acts for, may see."""
    if not tokens:
        return set()
    stmt = select(func.lower(User.login)).where(
        func.lower(User.login).in_([t.lower() for t in tokens]), User.is_service_account.is_(False)
    )
    clause = await viewers_users_clause(session, writer)
    if clause is not None:
        stmt = stmt.where(clause)
    return set((await session.execute(stmt)).scalars())


async def parse_deciders(
    session: AsyncSession, writer: User, text: str, names: Collection[str] = ()
) -> list[DeciderIn]:
    """The deciders of the one-line field (see the module docstring); ValueError with a sentence when too many.

    A token in double quotes, and one equal to a name the decision already has
    (*names*, any case), stays a name even when it is also a login: editing
    the field never turns a stored name into somebody's account.
    """
    entries = _tokens(text)
    if len(entries) > MAX_DECIDERS:
        raise ValueError(_("Name at most %(count)s deciders.") % {"count": MAX_DECIDERS})
    if any(len(t) > DECIDER_NAME_MAX for t, _quoted in entries):
        raise ValueError(_("A decider's name is at most %(count)s characters.") % {"count": DECIDER_NAME_MAX})
    kept = {name.lower() for name in names}
    lookup = [t for t, quoted in entries if not quoted and t.lower() not in kept]
    logins = await _known_logins(session, writer, lookup)
    return [DeciderIn(login=t) if t.lower() in logins else DeciderIn(name=t) for t, _quoted in entries]


async def _stored_names(session: AsyncSession, decision: Decision) -> list[str]:
    """The free-text decider names *decision* has (the form keeps them names, :func:`parse_deciders`)."""
    rows = await session.execute(
        select(DecisionDecider.name).where(
            DecisionDecider.decision_id == decision.id, DecisionDecider.name.is_not(None)
        )
    )
    return [name for name in rows.scalars() if name]


def _date(raw: str) -> date | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(_("Give the date as year-month-day, for example 2026-12-09.")) from None


def _validation_errors(exc: PydanticValidationError) -> FormErrors:
    messages = {
        "title": _("Give the decision a title of at most %(count)s characters.") % {"count": TITLE_MAX},
        "statement": _("Write what was decided."),
        "rationale": _("The rationale is too long."),
        "status": _("Pick a status from the list."),
        "source": _("The reference is too long."),
        "deciders": _("Name at most %(count)s deciders.") % {"count": MAX_DECIDERS},
    }
    errors = FormErrors()
    for error in exc.errors():
        name = str(error["loc"][0]) if error["loc"] else FORM_ERROR
        errors.setdefault(name, messages.get(name, _("Check this field.")))
    return errors


#: Fields that name another decision of the project, not an issue or a page.
_DECISION_FIELDS = frozenset({"by", "supersedes"})


def _ref_error(exc: AppError, field: str) -> str:
    if exc.code == "not_found" and field in _DECISION_FIELDS:
        return _("There is no decision with this number in the project.")
    if exc.code in ("source_not_found", "target_not_found", "not_found"):
        return _("No issue, comment or wiki page you can open has this reference.")
    return exc.message


@dataclass(slots=True)
class Parsed:
    fields: dict[str, Any]
    errors: FormErrors


def _lf(text: str) -> str:
    """Browsers send textarea line breaks as CRLF; the API stores LF, so an unchanged text compares equal."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


async def _parse(session: AsyncSession, writer: User, form: dict[str, str], names: Collection[str] = ()) -> Parsed:
    """The plain values of *form*, and the errors of the fields that are not pydantic's to check.

    *names*: the free-text decider names the decision already has (an edit).
    """
    errors = FormErrors()
    fields: dict[str, Any] = {
        "title": form.get("title", "").strip(),
        "statement": _lf(form.get("statement", "")),
        "rationale": _lf(form.get("rationale", "")) or None,
        "needs_implementation": bool(form.get("needs_implementation")),
        "source": form.get("source", "").strip() or None,
    }
    try:
        fields["decided_on"] = _date(form.get("decided_on", ""))
    except ValueError as exc:
        errors["decided_on"] = str(exc)
    try:
        fields["deciders"] = await parse_deciders(session, writer, form.get("deciders", ""), names)
    except ValueError as exc:
        errors["deciders"] = str(exc)
    return Parsed(fields, errors)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _lock(form: dict[str, str]) -> int | None:
    raw = form.get("lock_version", "").strip()
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 9 else None


def number_of(raw: str) -> int | None:
    return decision_number(raw)


# The steps of a create after the decision itself: their refusals belong to these fields, not the target's.
_STEP_FIELDS = frozenset({"supersedes", "relates"})


def _forbidden(field: str) -> str:
    """The sentence of a 403 on *field*: the writer may manage decisions, but not with what this field names."""
    if field in _DECISION_FIELDS:
        return _("You may not supersede this decision with that one.")
    if field in ("relates", "target"):
        return _("You may not link decisions to this item.")
    return _("You may not record decisions from this source.")


async def _refusal[T](write: Any, field: str) -> T | FormErrors:
    """*write*'s result, or its refusal as the sentence of the field it is about (other errors propagate)."""
    try:
        result: T = await write()
    except AppError as exc:
        if exc.status_code == 409:
            return FormErrors.stale(exc.message)
        if isinstance(exc, OnBehalfOfError):
            # What the field names is refused (the guard audited it, without naming the item).
            return FormErrors({field: _forbidden(field)})
        if exc.status_code == 403 and field == "source" and exc.field == "source":
            # The decision's own source is refused (replacing one the writer may not open).
            return FormErrors({field: exc.message})
        if exc.status_code == 403:
            # The writer may no longer manage decisions at all (a role changed while the form was open).
            return FormErrors({FORM_ERROR: exc.message})
        if exc.status_code != 422:
            raise
        name = field if field in _DECISION_FIELDS | _STEP_FIELDS or exc.field not in FIELDS else exc.field
        return FormErrors({name: _ref_error(exc, name)})
    return result


async def _create_data(
    session: AsyncSession, writer: User, form: dict[str, str]
) -> tuple[DecisionCreate | None, int | None, FormErrors]:
    """The create request *form* describes, the number it supersedes, and the errors of its fields."""
    parsed = await _parse(session, writer, form)
    supersedes = number_of(form.get("supersedes", ""))
    if form.get("supersedes", "").strip() and supersedes is None:
        parsed.errors["supersedes"] = _("Give the number of the decision this one supersedes.")
    data = None
    try:
        data = DecisionCreate(**parsed.fields, status=form.get("status") or "accepted")
    except PydanticValidationError as exc:
        parsed.errors.update({k: v for k, v in _validation_errors(exc).items() if k not in parsed.errors})
    return data, supersedes, parsed.errors


async def _supersede_old(
    session: AsyncSession, project: Project, made: Decision, number: int, writer: User
) -> FormErrors | None:
    """Mark decision *number* superseded by the new decision *made*; the errors, if refused."""
    try:
        old = await _decisions.get(session, project, number)
    except NotFoundError:
        return FormErrors({"supersedes": _("There is no decision with this number in the project.")})
    done = await _refusal(
        lambda: decision_relations.supersede(session, project, old, made.number, writer, channel=CHANNEL_WEB),
        "supersedes",
    )
    return done if isinstance(done, FormErrors) else None


async def _link_related(
    session: AsyncSession, project: Project, made: Decision, ref: str, writer: User
) -> FormErrors | None:
    linked = await _refusal(
        lambda: decision_relations.link(session, project, made, LINK_RELATES, ref, writer, channel=CHANNEL_WEB),
        "relates",
    )
    return linked if isinstance(linked, FormErrors) else None


async def create(session: AsyncSession, project: Project, form: dict[str, str], writer: User) -> Decision | FormErrors:
    """Record the decision *form* describes, then supersede and link as it asks; the caller holds a savepoint."""
    data, supersedes, errors = await _create_data(session, writer, form)
    if errors or data is None:
        return errors
    made = await _refusal(lambda: _decisions.create(session, project, data, writer, channel=CHANNEL_WEB), "source")
    if isinstance(made, FormErrors):
        return made
    refused = await _supersede_old(session, project, made, supersedes, writer) if supersedes is not None else None
    relates = form.get("relates", "").strip()
    if refused is None and relates:
        refused = await _link_related(session, project, made, relates, writer)
    return refused if refused is not None else made


def _changes(form: dict[str, str], parsed: Parsed, decision: Decision) -> dict[str, Any]:
    """The fields an edit sends: the plain ones always; status, deciders and source only when changed."""
    changes = {k: v for k, v in parsed.fields.items() if k not in ("deciders", "source")}
    status = form.get("status", "")
    # Against the status the form was rendered with, so a status someone else set since is not undone.
    status_was = form.get("status_was") or decision.status
    if status not in (status_was, decision.status, STATUS_SUPERSEDED):
        changes["status"] = status
    if form.get("deciders", "").strip() != form.get("deciders_was", "").strip():
        changes["deciders"] = parsed.fields["deciders"]
    if form.get("source", "").strip() != form.get("source_was", "").strip():
        changes["source"] = parsed.fields["source"]
    return changes


async def update(
    session: AsyncSession, project: Project, decision: Decision, form: dict[str, str], writer: User
) -> Decision | FormErrors:
    """Save the edit form; a stale ``lock_version`` is the form-level conflict message."""
    parsed = await _parse(session, writer, form, await _stored_names(session, decision))
    lock = _lock(form)
    if lock is None:
        parsed.errors[FORM_ERROR] = _("The form is out of date. Reload the page and make your changes again.")
    if parsed.errors:
        return parsed.errors
    try:
        data = DecisionUpdate(lock_version=lock, **_changes(form, parsed, decision))
    except PydanticValidationError as exc:
        return _validation_errors(exc)
    done = await _refusal(
        lambda: _decisions.update(session, project, decision, data, writer, channel=CHANNEL_WEB), "source"
    )
    if isinstance(done, FormErrors) and done.conflict:
        done[FORM_ERROR] = _(
            "Someone else saved this decision after you opened the form. Your text is kept below; "
            "check it and save again to replace their version with yours."
        )
    return done


def rebased(form: dict[str, str], current: DecisionOut) -> dict[str, str]:
    """The typed *form* after a lock conflict, ready to save over the version *current* now holds.

    The lock and the ``*_was`` fields come from *current*, so the next save
    is not refused again. A deciders, source or status field the writer had
    left as it was takes the saved value, so saving does not undo the other person's
    change to it; everything typed is kept.
    """
    saved = form_of(current)
    again = dict(form)
    for name in ("deciders", "source", "status"):
        if form.get(name, "").strip() == form.get(f"{name}_was", "").strip():
            again[name] = saved[name]
        again[f"{name}_was"] = saved[f"{name}_was"]
    again["lock_version"] = saved["lock_version"]
    return again


async def supersede(
    session: AsyncSession, project: Project, decision: Decision, form: dict[str, str], writer: User
) -> Decision | FormErrors:
    """Mark *decision* superseded by the decision the form names (``by``: a number, "#12" or "12 ...")."""
    raw = form.get("by", "").strip()
    match = re.match(r"#?(\d{1,9})\b", raw)
    if match is None:
        return FormErrors({"by": _("Pick a decision, or give its number.")})
    lock = _lock(form)
    done = await _refusal(
        lambda: decision_relations.supersede(
            session, project, decision, int(match.group(1)), writer, lock_version=lock, channel=CHANNEL_WEB
        ),
        "by",
    )
    if isinstance(done, FormErrors):
        return done
    return done[0]


async def add_link(
    session: AsyncSession, project: Project, decision: Decision, form: dict[str, str], writer: User
) -> str | None:
    """Link *decision* as the form says; None when done, else the sentence of the refusal."""
    link_type = form.get("link_type", "")
    target = form.get("target", "").strip()[:REF_MAX]
    if link_type not in LINK_TYPES:
        return _("Pick how to link it.")
    if not target:
        return _("Give an issue key or a wiki page.")
    try:
        await decision_relations.link(session, project, decision, link_type, target, writer, channel=CHANNEL_WEB)
    except AppError as exc:
        if isinstance(exc, OnBehalfOfError):
            return _forbidden("target")
        if exc.status_code == 403:
            return exc.message
        if exc.status_code != 422:
            raise
        return _ref_error(exc, "target")
    return None


async def remove_link(session: AsyncSession, project: Project, decision: Decision, link_id: int, writer: User) -> None:
    await decision_relations.unlink(session, project, decision, link_id, writer, channel=CHANNEL_WEB)
