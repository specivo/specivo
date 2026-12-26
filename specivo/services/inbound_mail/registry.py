"""Inbound mail handlers: the :class:`InboundHandler` protocol, its value types and the registry.

A handler decides whether a message is for it (:meth:`InboundHandler.claim`)
and what to do with it (:meth:`InboundHandler.process`). The core asks the
registered handlers in priority order (lower first, then by key); the first
that claims a message owns it. See :mod:`specivo.services.inbound_mail.pipeline`
for the rules every handler can rely on.

Handlers come from two places, kept apart so that loading the plugins again
(the web app and the worker each bootstrap, tests bootstrap many times)
replaces the plugin set instead of adding to it:

- core handlers, registered by :func:`register_core_handlers` (called at app
  start-up and in the Celery worker's ``_bootstrap_worker``);
- plugin handlers, returned by a plugin's ``get_inbound_mail_handlers()`` and
  installed by ``specivo.core.plugin_manager.bootstrap`` through
  :func:`install_plugin_handlers`.

A key is unique across both.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from specivo.models.inbound_mail import CODE_RE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.inbound_mail import InboundMessage
    from specivo.services.inbound_mail.parsing import ParsedMail

logger = logging.getLogger(__name__)

OutcomeStatus = Literal["processed", "rejected", "ignored", "failed"]


class HandlerError(ValueError):
    """A handler or a value it returned breaks the contract."""


def _check_code(value: str | None, what: str, *, required: bool = False) -> None:
    if value is None:
        if required:
            raise HandlerError(f"{what} is required")
        return
    if not CODE_RE.match(value):
        raise HandlerError(f"{what} must be a lower-case code (letters, digits, underscores; at most 40)")


@dataclass(frozen=True, slots=True)
class Claim:
    """A handler's claim on a message, with what it found (for its own :meth:`InboundHandler.process`).

    ``data`` is the handler's own, never stored or logged by the core (it may
    hold a token).
    """

    data: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class Notice:
    """A rejection notice a handler asks for: always to a user id, never to an address from the mail.

    The notice rules (rate limits, loop-safe headers, silence for anything
    unauthenticated) are the core's, so a handler only asks. Supply the issue
    id and owner epoch established during verification when requesting delivery.
    """

    to_user_id: int
    template: str
    context: dict[str, Any] = field(default_factory=dict)
    issue_id: int | None = None
    owner_epoch: int | None = None
    skipped_filenames: tuple[str, ...] = ()
    #: The trust level the handler established for the recipient (``Outcome.trust_level`` values).
    trust_level: str = "capability"

    def __post_init__(self) -> None:
        _check_code(self.template, "Notice template", required=True)


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a handler did with a message.

    ``processed``, ``rejected`` and ``ignored`` are final: the handler's writes and this
    outcome commit together. ``failed`` is a technical failure: the handler's
    writes are rolled back and the message is retried.
    """

    status: OutcomeStatus
    reason: str | None = None
    trust_level: str | None = None
    sender_user_id: int | None = None
    project_id: int | None = None
    issue_id: int | None = None
    journal_id: int | None = None
    notice: Notice | None = None
    #: Notes for the admin log (skipped attachments and the like); never body text, tokens or secrets.
    details: dict[str, Any] = field(default_factory=dict)

    #: Undo non-database work if saving the outcome or committing fails.
    on_rollback: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.status not in ("processed", "rejected", "ignored", "failed"):
            raise HandlerError(f"Unknown outcome status {self.status!r}")
        _check_code(self.reason, "Outcome reason", required=self.status in ("rejected", "ignored"))
        _check_code(self.trust_level, "Outcome trust level")
        _check_details(self.details)


#: Keys of ``Outcome.details`` the pipeline writes itself.
RESERVED_DETAIL_KEYS = frozenset({"notice"})
#: The largest ``Outcome.details``, as JSON.
DETAILS_MAX_BYTES = 8 * 1024


def _check_details(details: dict[str, Any]) -> None:
    if not isinstance(details, dict):
        raise HandlerError("Outcome details must be a dict")
    reserved = RESERVED_DETAIL_KEYS & details.keys()
    if reserved:
        raise HandlerError(f"Outcome details may not set {sorted(reserved)}; use the outcome's fields")
    try:
        encoded = json.dumps(details)
    except (TypeError, ValueError) as exc:
        raise HandlerError("Outcome details must be JSON") from exc
    if len(encoded.encode()) > DETAILS_MAX_BYTES:
        raise HandlerError(f"Outcome details are over {DETAILS_MAX_BYTES} bytes")


@runtime_checkable
class InboundHandler(Protocol):
    """A handler of inbound mail.

    ``claim`` is cheap and synchronous: syntax only, no database, no secrets.
    ``process`` does the authentication, authorization and action on the
    session it is given and returns an :class:`Outcome`. It never commits:
    the pipeline commits its writes together with the outcome.
    """

    key: str
    priority: int

    def claim(self, mail: ParsedMail, message: InboundMessage) -> Claim | None: ...

    async def process(
        self, session: AsyncSession, mail: ParsedMail, message: InboundMessage, claim: Claim
    ) -> Outcome: ...


_core: dict[str, InboundHandler] = {}
_plugin: dict[str, InboundHandler] = {}


def _check_handler(handler: object) -> InboundHandler:
    if not isinstance(handler, InboundHandler):
        raise HandlerError(f"{type(handler).__name__} is not an inbound mail handler")
    _check_code(getattr(handler, "key", None), "Handler key", required=True)
    if not isinstance(handler.priority, int) or isinstance(handler.priority, bool):
        raise HandlerError(f"Handler {handler.key!r}: priority must be an integer")
    return handler


def register_handler(handler: InboundHandler) -> None:
    """Register a core handler. Raises :class:`HandlerError` for a key that is taken.

    Registering the same handler class again under its key is a no-op, so
    start-up code may run more than once.
    """
    checked = _check_handler(handler)
    existing = _core.get(checked.key) or _plugin.get(checked.key)
    if existing is not None:
        if type(existing) is type(checked) and checked.key in _core:
            return
        raise HandlerError(f"Duplicate inbound mail handler key: {checked.key!r}")
    _core[checked.key] = checked
    logger.info("Registered inbound mail handler: %s", checked.key)


def install_plugin_handlers(handlers: Iterable[tuple[str, Iterable[object]]]) -> None:
    """Replace the plugin handlers with *handlers* (``(plugin name, handlers)`` pairs).

    Raises :class:`HandlerError` for an object that is not a handler or a key
    that is taken (by a core handler or another plugin); nothing changes then.
    """
    installed: dict[str, InboundHandler] = {}
    for plugin_name, plugin_handlers in handlers:
        for handler in plugin_handlers:
            checked = _check_handler(handler)
            if checked.key in _core or checked.key in installed:
                raise HandlerError(f"Plugin {plugin_name!r}: duplicate inbound mail handler key {checked.key!r}")
            installed[checked.key] = checked
    _plugin.clear()
    _plugin.update(installed)
    if installed:
        logger.info("Installed plugin inbound mail handlers: %s", ", ".join(sorted(installed)))


def register_core_handlers() -> None:
    """Register the handlers that ship with Specivo. Safe to call more than once."""
    from specivo.services.inbound_mail.handlers.reply import ReplyHandler

    register_handler(ReplyHandler())


def get_handler(key: str) -> InboundHandler | None:
    return _core.get(key) or _plugin.get(key)


def handlers() -> list[InboundHandler]:
    """Every registered handler in the order they are asked: priority, then key."""
    return sorted([*_core.values(), *_plugin.values()], key=lambda h: (h.priority, h.key))


def snapshot() -> tuple[dict[str, InboundHandler], dict[str, InboundHandler]]:
    """A copy of the registry, for tests that change it (restore with :func:`restore`)."""
    return dict(_core), dict(_plugin)


def restore(state: tuple[dict[str, InboundHandler], dict[str, InboundHandler]]) -> None:
    """Put back a registry taken with :func:`snapshot`."""
    core, plugin = state
    _core.clear()
    _core.update(core)
    _plugin.clear()
    _plugin.update(plugin)
