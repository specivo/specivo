"""Session transaction hooks that are safe to add at any time, even while a commit runs.

SQLAlchemy keeps the listeners of a ``Session`` event in a deque and walks it
when the event fires. Adding a listener to that deque while it is being
walked fails the event with ``RuntimeError: deque mutated during iteration``.
That happens as soon as a listener imports a module lazily (an after-commit
dispatch that imports ``specivo.tasks``, which loads every task and the
services they use) and that module registers a ``Session`` listener for the
same event at import time. A small script that loads only the models and a
couple of services, then commits, hits it on its first commit.

This module registers one ``Session`` listener per transaction event, once,
at import, and each walks a snapshot of the hooks added through
:func:`session_hook`. Adding a hook never touches SQLAlchemy's collections, so
a module may register hooks whenever it happens to be imported: a hook added
while its event runs takes part from the next event on.

Hooks run in the order they were added, all at the place of this module's
listener among the event's other listeners. Use :func:`session_hook` for the
events listed in :data:`HOOK_EVENTS` instead of ``event.listens_for(Session, ...)``.

``do_orm_execute`` stays a plain SQLAlchemy listener: its listeners may return
a result that replaces the statement's, which a hook cannot. It is safe as
long as no ``do_orm_execute`` listener imports a module lazily.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from sqlalchemy import event
from sqlalchemy.orm import Session

type HookEvent = Literal[
    "after_commit", "after_flush", "after_soft_rollback", "after_transaction_create", "after_transaction_end"
]

#: The ``Session`` events :func:`session_hook` covers.
HOOK_EVENTS: tuple[HookEvent, ...] = (
    "after_commit",
    "after_flush",
    "after_soft_rollback",
    "after_transaction_create",
    "after_transaction_end",
)

_hooks: dict[str, list[Callable[..., None]]] = {name: [] for name in HOOK_EVENTS}


def session_hook[F: Callable[..., None]](name: HookEvent) -> Callable[[F], F]:
    """Decorator: run the function on *name* for every ``Session``, with the event's arguments."""

    def register(fn: F) -> F:
        add_session_hook(name, fn)
        return fn

    return register


def add_session_hook(name: HookEvent, fn: Callable[..., None]) -> None:
    """Run *fn* on the ``Session`` event *name*; safe to call while that event runs.

    Adding the same function twice keeps one, as ``event.listen`` did.
    """
    if fn not in _hooks[name]:
        _hooks[name].append(fn)


def _runner(name: str) -> Callable[..., None]:
    hooks = _hooks[name]

    def run(*args: Any) -> None:
        # A snapshot: a hook added by a lazy import during this walk waits for the next event.
        for fn in tuple(hooks):
            fn(*args)

    run.__name__ = run.__qualname__ = f"run_{name}_hooks"
    return run


for _name in HOOK_EVENTS:
    event.listen(Session, _name, _runner(_name))
