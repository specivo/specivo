"""Whom an administrator picks for an erasure, and the requests there were.

A person is picked as a token, ``a:<id>`` for an account of a chat source and
``p:<id>`` for an external participant of a project. Names are read for
administrators only (the caller has checked that), and only while somebody is
picked: the list of requests holds ids, counts and who asked.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pydantic
from sqlalchemy import func, or_, select

from specivo.conversations import api as conversations
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.core.sql_like import containing
from specivo.models.meeting import ExternalParticipant
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.conversation_erasure import MAX_PICKED, ErasureAccountIn, ErasureRequestCreate

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_TOKEN = re.compile(r"([ap]):([1-9][0-9]{0,17})")
_MAX_INTEGER = 2_147_483_647

_reads = conversations.erasure_reads


@dataclass(frozen=True, slots=True)
class PersonChoice:
    """One suggestion of the search, or one that was picked: its token, the name and where it is from."""

    id: str
    name: str
    note: str


@dataclass(frozen=True, slots=True)
class RequestRow:
    """One request of the list; *requested_by* is None once that person was deleted."""

    request: conversations.ErasureRequest
    requested_by: str | None

    @property
    def accounts(self) -> int:
        return len(self.request.subject["accounts"])

    @property
    def participants(self) -> int:
        return len(self.request.subject["external_participants"])


def _account_choice(account: conversations.ChatIdentity, source: str) -> PersonChoice:
    name = account.display_name or account.username or account.external_user_id
    if account.username and account.username != name:
        name = f"{name} (@{account.username.removeprefix('@')})"
    note = _("%(source)s, account %(id)s") % {"source": source, "id": account.external_user_id}
    if account.user_id is not None:
        note = _("%(account)s, linked to a user") % {"account": note}
    return PersonChoice(f"a:{account.id}", name, note)


def _participant_choice(person: ExternalParticipant, project_key: str) -> PersonChoice:
    note = _("%(project)s, person without an account") % {"project": project_key}
    if person.organisation:
        note = f"{note}, {person.organisation}"
    return PersonChoice(f"p:{person.id}", person.name, note)


async def search(session: AsyncSession, q: str, offset: int, limit: int) -> list[PersonChoice]:
    """Accounts of chat sources whose name or id holds *q*, then external participants."""
    words = q.strip()
    accounts, total = await _reads.search_accounts(session, words, offset, limit)
    found = [_account_choice(account, source) for account, source in accounts]
    if len(found) == limit:
        return found
    pattern = containing(words)
    rows = await session.execute(
        select(ExternalParticipant, Project.key)
        .join(Project, Project.id == ExternalParticipant.project_id)
        .where(
            or_(
                ExternalParticipant.name.ilike(pattern, escape="\\"),
                ExternalParticipant.email.ilike(pattern, escape="\\"),
            )
        )
        .order_by(func.lower(ExternalParticipant.name), ExternalParticipant.id)
        .offset(max(0, offset - total))
        .limit(limit - len(found))
    )
    return found + [_participant_choice(person, key) for person, key in rows.tuples()]


def _ids(tokens: Collection[str]) -> tuple[list[int], list[int]]:
    """The account ids and participant ids of *tokens*, each once; what is no token is left out."""
    accounts: dict[int, None] = {}
    people: dict[int, None] = {}
    for token in tokens:
        match = _TOKEN.fullmatch(token)
        if match is None:
            continue
        number = int(match[2])
        if match[1] == "a":
            accounts[number] = None
        elif number <= _MAX_INTEGER:
            people[number] = None
    return list(accounts), list(people)


async def picked(session: AsyncSession, tokens: Sequence[str]) -> list[PersonChoice]:
    """Those of *tokens* that still name somebody, in their order, to show them again."""
    accounts, people = _ids(tokens[: 2 * MAX_PICKED])
    found = await _reads.accounts_by_ids(session, accounts)
    choices = {f"a:{aid}": _account_choice(account, source) for aid, (account, source) in found.items()}
    rows = await session.execute(
        select(ExternalParticipant, Project.key)
        .join(Project, Project.id == ExternalParticipant.project_id)
        .where(id_in(ExternalParticipant.id, people))
    )
    choices |= {f"p:{person.id}": _participant_choice(person, key) for person, key in rows.tuples()}
    return [choices[token] for token in dict.fromkeys(tokens) if token in choices]


async def request_of(session: AsyncSession, tokens: Sequence[str], *, block: bool) -> ErasureRequestCreate:
    """What the picked people come to as a request; 422 on ``people`` when nobody is left or too many are."""
    accounts, people = _ids(tokens)
    found = await _reads.accounts_by_ids(session, accounts)
    if len(found) != len(accounts):
        raise ValidationError(_("One of the accounts is not stored any more. Pick again."), field="people")
    if not accounts and not people:
        raise ValidationError(_("Pick at least one account or person"), field="people")
    if max(len(accounts), len(people)) > MAX_PICKED:
        raise ValidationError(
            _("Pick at most %(count)s accounts and as many people") % {"count": MAX_PICKED}, field="people"
        )
    try:
        return ErasureRequestCreate(
            accounts=[
                ErasureAccountIn(source_id=account.source_id, external_user_id=account.external_user_id)
                for account, _source in found.values()
            ],
            external_participant_ids=people,
            block=block,
        )
    except pydantic.ValidationError:
        raise ValidationError(_("Check who you picked"), field="people") from None


async def tokens_of(session: AsyncSession, request_id: int) -> list[str]:
    """Whom the request names, as tokens, to make it again; a person deleted since is left out by :func:`picked`."""
    request = await conversations.erasure.find_request(session, request_id)
    if request is None:
        return []
    subject = request.subject
    return [f"a:{aid}" for aid in subject["accounts"]] + [f"p:{pid}" for pid in subject["external_participants"]]


async def requests(session: AsyncSession, offset: int, limit: int) -> tuple[list[RequestRow], int]:
    """The requests, the newest first, and how many there are."""
    rows, total = await _reads.page(session, offset, limit)
    askers = {row.requested_by_id for row in rows if row.requested_by_id is not None}
    named = await session.execute(select(User.id, User.display_name, User.login).where(id_in(User.id, askers)))
    names = {uid: name or login for uid, name, login in named.tuples()}
    return [
        RequestRow(row, names.get(row.requested_by_id) if row.requested_by_id is not None else None) for row in rows
    ], total
