"""Stamping provenance on stored links, and the derived states read from it.

:func:`stamp` returns the provenance column values of a new link, taking the
key, agent session and the person acted for from the acting principal
(:mod:`specivo.services.acting_principal`), so a write path passes only what
it knows: the actor, and the origin when it is not a plain act of the actor.
:func:`confirmation_stamp` returns the ``confirmed_*`` values of a person or
agent accepting a link.

Derived states (pure, see the unit tests):

- :func:`confirmation`: ``explicit`` (person, agent, text, import, unknown;
  an agent's row that a person or agent accepted, an accepted meeting
  proposal, reads as that acceptance),
  ``confirmed`` (accepted by a person in a browser session), ``agent_confirmed``
  (accepted through an API key or MCP, on behalf of a person or not),
  ``unconfirmed`` or ``rejected``; ``confirmed_channel_unknown`` for a link
  accepted before provenance was recorded, or with a login token sent as
  ``Authorization: Bearer``, which anything holding it can send (who is
  known, the channel not). An agent accepting on behalf of a person
  does not count as confirmed by a person: only the person's own act does.
- :func:`acting`: for origins an agent or a run can have, whether it acted
  ``on_behalf_of`` a person, ``autonomous``-ly, or ``unknown`` (a row older
  than provenance, or whose person was deleted); ``not_applicable`` otherwise.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from specivo.models.provenance import (
    ORIGIN_AGENT,
    ORIGIN_IMPORT,
    ORIGIN_LLM,
    ORIGIN_PERSON,
    ORIGIN_RULE,
    ORIGIN_TEXT,
    ORIGIN_UNKNOWN,
    ORIGINS,
)
from specivo.services import acting_principal

if TYPE_CHECKING:
    from specivo.models.user import User

logger = logging.getLogger(__name__)

CONFIRMATION_EXPLICIT = "explicit"
CONFIRMATION_CONFIRMED = "confirmed"
CONFIRMATION_AGENT_CONFIRMED = "agent_confirmed"
CONFIRMATION_CHANNEL_UNKNOWN = "confirmed_channel_unknown"
CONFIRMATION_UNCONFIRMED = "unconfirmed"
CONFIRMATION_REJECTED = "rejected"

ACTING_ON_BEHALF_OF = "on_behalf_of"
ACTING_AUTONOMOUS = "autonomous"
ACTING_UNKNOWN = "unknown"
ACTING_NOT_APPLICABLE = "not_applicable"

#: Origins that are explicit by nature: nobody needs to confirm them.
EXPLICIT_ORIGINS = frozenset({ORIGIN_PERSON, ORIGIN_AGENT, ORIGIN_TEXT, ORIGIN_IMPORT, ORIGIN_UNKNOWN})
#: Origins an agent or an unattended run produces: they say whom it acted for.
ACTED_ORIGINS = frozenset({ORIGIN_AGENT, ORIGIN_LLM, ORIGIN_RULE, ORIGIN_UNKNOWN})
#: Origins of a run (a model, a rule) that may have no actor of its own.
RUN_ORIGINS = frozenset({ORIGIN_LLM, ORIGIN_RULE})


@dataclass(frozen=True, slots=True)
class Stamp:
    """The ``created_*`` provenance values of a new link."""

    origin: str
    origin_detail: str | None = None
    created_by_id: int | None = None
    created_via_api_key_id: int | None = None
    created_agent_session_id: int | None = None
    created_on_behalf_of_id: int | None = None
    created_autonomous: bool = False

    def columns(self) -> dict[str, Any]:
        """The values as column keyword arguments (for a model constructor or an insert)."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ConfirmationStamp:
    """The ``confirmed_*`` values of a person or agent accepting a link."""

    confirmed_by_id: int
    confirmed_at: datetime
    confirmed_via_api_key_id: int | None = None
    confirmed_on_behalf_of_id: int | None = None
    confirmed_channel_unknown: bool = False

    def columns(self) -> dict[str, Any]:
        return asdict(self)


def stamp(actor: User | None, origin: str | None = None, detail: str | None = None) -> Stamp:
    """The provenance of a link *actor* makes now (or a run makes, with *actor* None).

    Without *origin* the link is a deliberate act of *actor*: ``agent`` when
    the current principal is *actor* calling through an API key, ``person``
    when *actor* is the signed-in person of this request
    (``acting_principal.sign_in``), else ``unknown`` (see below). With an
    origin (``text``, ``rule``, ``similarity``, ``llm``, ``import``), *actor*
    is whoever is recorded as its creator, if anyone. The key, agent session
    and person acted for come from the principal, only when it belongs to
    *actor*; a model or rule run with no actor takes the task's principal (on
    behalf of who started it, or autonomous).

    **Nothing proves who acted: ``unknown``, not an error.** A deliberate act
    with neither an API key principal of *actor* nor *actor* signed in (code
    outside a request, a Celery task or a command that set no principal) is
    stored as origin ``unknown`` with no creator, and a warning is logged.
    ``person`` is never assumed, and the write is not refused: provenance
    records what is known, and ``unknown`` is the label the design keeps for
    links nobody can attribute; refusing would turn a missing record into a
    lost write, and refusing only in tests would test a path production does
    not take. Every task and command that writes links sets its principal
    (``acting_principal.for_user`` or ``autonomous``), so the warning marks a
    caller to fix.
    """
    if origin is not None and origin not in ORIGINS:
        raise ValueError(f"Unknown link origin: {origin!r}")
    principal = _principal(actor, origin)
    if origin is None:
        origin = _deliberate_origin(actor, principal)
    if origin in (ORIGIN_TEXT, ORIGIN_UNKNOWN):
        # The author of a text link is the author of the text, read live; an
        # unknown act names nobody.
        return Stamp(origin=origin, origin_detail=detail)
    created_by_id = actor.id if actor is not None else None
    if principal is None or origin == ORIGIN_PERSON:
        return Stamp(origin=origin, origin_detail=detail, created_by_id=created_by_id)
    return _principal_stamp(origin, detail, created_by_id, principal)


def _deliberate_origin(actor: User | None, principal: acting_principal.ActingPrincipal | None) -> str:
    """``agent``, ``person`` or ``unknown`` for a link *actor* makes on purpose (see :func:`stamp`)."""
    if principal is not None and principal.api_key_id is not None:
        return ORIGIN_AGENT
    if actor is not None and acting_principal.is_signed_in(actor.id):
        return ORIGIN_PERSON
    logger.warning(
        "A link by user %s was written with no acting principal and nobody signed in; stored as origin "
        "'unknown' (set acting_principal.for_user or autonomous around the task or command that writes it)",
        actor.id if actor is not None else None,
    )
    return ORIGIN_UNKNOWN


def _principal_stamp(
    origin: str, detail: str | None, created_by_id: int | None, principal: acting_principal.ActingPrincipal
) -> Stamp:
    """A stamp with the key, agent session and person acted for of *principal*."""
    return Stamp(
        origin=origin,
        origin_detail=detail,
        created_by_id=principal.actor_id if created_by_id is None else created_by_id,
        created_via_api_key_id=principal.api_key_id,
        created_agent_session_id=principal.agent_session_id,
        created_on_behalf_of_id=principal.on_behalf_of_id,
        created_autonomous=principal.autonomous,
    )


def _principal(actor: User | None, origin: str | None) -> acting_principal.ActingPrincipal | None:
    """The principal a stamp may take its key and "on behalf of" from: *actor*'s own, or a run's task principal."""
    if actor is not None:
        return acting_principal.principal_for(actor.id)
    if origin is None:
        raise ValueError("A link made on purpose needs an actor")
    return acting_principal.current() if origin in RUN_ORIGINS else None


def confirmation_stamp(actor: User) -> ConfirmationStamp:
    """The ``confirmed_*`` values of *actor* accepting a link now (through a key or in a browser).

    As with :func:`stamp`, a browser is never assumed: with neither *actor*'s
    key principal nor *actor* signed in to a browser, who confirmed is
    recorded and the channel is not (``confirmed_channel_unknown``). A login
    token sent as ``Authorization: Bearer`` is not a browser
    (``acting_principal.in_browser``): it records the channel as unknown.
    """
    from specivo.core.utils import utcnow

    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        # Only a browser session proves a person; a login token may be held by anything.
        return ConfirmationStamp(
            confirmed_by_id=actor.id,
            confirmed_at=utcnow(),
            confirmed_channel_unknown=not acting_principal.in_browser(actor.id),
        )
    return ConfirmationStamp(
        confirmed_by_id=actor.id,
        confirmed_at=utcnow(),
        confirmed_via_api_key_id=principal.api_key_id,
        confirmed_on_behalf_of_id=principal.on_behalf_of_id,
    )


def confirmation(
    origin: str,
    confirmed_at: datetime | None,
    confirmed_via_api_key_id: int | None,
    rejected_at: datetime | None = None,
    *,
    channel_unknown: bool = False,
) -> str:
    """The confirmation state of a link (see the module docstring).

    *channel_unknown*: confirmed before provenance was recorded, so neither
    ``confirmed`` (a person in a browser) nor ``agent_confirmed`` is proven.
    """
    if rejected_at is not None:
        return CONFIRMATION_REJECTED
    if origin in EXPLICIT_ORIGINS and not (origin == ORIGIN_AGENT and confirmed_at is not None):
        # An agent's row with a confirmation is an accepted agent proposal (meeting proposals): it
        # reads as who accepted it, like a model's.
        return CONFIRMATION_EXPLICIT
    if confirmed_at is None:
        return CONFIRMATION_UNCONFIRMED
    if confirmed_via_api_key_id is not None:
        return CONFIRMATION_AGENT_CONFIRMED
    if channel_unknown:
        return CONFIRMATION_CHANNEL_UNKNOWN
    return CONFIRMATION_CONFIRMED


def acting(origin: str, on_behalf_of_id: int | None, autonomous: bool) -> str:
    """Whom an agent or run acted for: ``on_behalf_of``, ``autonomous``, ``unknown`` or ``not_applicable``."""
    if origin not in ACTED_ORIGINS:
        return ACTING_NOT_APPLICABLE
    if on_behalf_of_id is not None:
        return ACTING_ON_BEHALF_OF
    if autonomous:
        return ACTING_AUTONOMOUS
    return ACTING_UNKNOWN


def describe(row: Any) -> dict[str, Any]:
    """The derived provenance of a stored link (any model with ``ProvenanceMixin``), with ids, not names.

    The read surface (logins, the agent's client and key label, what the
    reader may see) builds on this.
    """
    return {
        "origin": row.origin,
        "detail": row.origin_detail,
        "by_id": row.created_by_id,
        "api_key_id": row.created_via_api_key_id,
        "agent_session_id": row.created_agent_session_id,
        "on_behalf_of_id": row.created_on_behalf_of_id,
        "acting": acting(row.origin, row.created_on_behalf_of_id, row.created_autonomous),
        "confirmation": confirmation(
            row.origin,
            row.confirmed_at,
            row.confirmed_via_api_key_id,
            getattr(row, "rejected_at", None),
            channel_unknown=row.confirmed_channel_unknown,
        ),
        "confirmed_by_id": row.confirmed_by_id,
        "confirmed_on_behalf_of_id": row.confirmed_on_behalf_of_id,
        "confirmed_at": row.confirmed_at,
        # Only a concept mention keeps a rejection, and who made it.
        "rejected_by_id": getattr(row, "rejected_by_id", None),
        "rejected_on_behalf_of_id": getattr(row, "rejected_on_behalf_of_id", None),
        "rejected_at": getattr(row, "rejected_at", None),
    }


# ---------------------------------------------------------------------------
# Confirming and rejecting a stored link (``link_review`` does it)
# ---------------------------------------------------------------------------

#: The project setting that lets an agent (an API key or MCP) confirm links; off unless set.
AGENT_CONFIRM_SETTING = "ai_agent_confirm"

CODE_NOT_CONFIRMABLE = "not_confirmable"
CODE_AGENT_CONFIRM_NOT_ALLOWED = "agent_confirm_not_allowed"


def agent_confirm_allowed(settings: dict[str, Any] | None) -> bool:
    """Whether the project lets an agent confirm links (``ai_agent_confirm``, default false)."""
    return bool((settings or {}).get(AGENT_CONFIRM_SETTING) is True)


def refuse_key_enabling_agent_confirm(actor: User | None, *, enabling: bool) -> None:
    """Only a person signed in lets agents confirm links: a key switching it on is 403 ``api_key_not_allowed``.

    An agent could otherwise turn on the setting that lets its own confirmations count. A login token
    (Bearer, or the cookie without its browser binding) counts as a key here
    (``acting_principal.through_key_or_token``).
    Switching it off through a key stays allowed.
    """
    from specivo.core.exceptions import AppError

    if not enabling or actor is None:
        return
    if acting_principal.through_key_or_token(actor.id):
        raise AppError(
            code="api_key_not_allowed",
            message="An API key or login token cannot let agents confirm links; sign in to change this setting",
            status_code=403,
        )
