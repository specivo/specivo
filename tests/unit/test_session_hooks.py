"""Session hooks and after-commit queues may be added at any time, even while a commit runs.

SQLAlchemy walks the listeners of a ``Session`` event in a deque: a listener
added during that walk (a module imported lazily by an after-commit dispatch)
used to fail the commit with ``deque mutated during iteration``. The sessions
here have no bind: ``begin()`` and ``commit()`` fire the transaction events
without a database.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session

from specivo.core import after_commit, session_hooks
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.session_hooks import add_session_hook

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _restore_registries() -> Iterator[None]:
    """Drop the hooks and queues a test adds; in place, since the runners hold the lists."""
    hooks = {name: list(fns) for name, fns in session_hooks._hooks.items()}
    queues = list(after_commit._queues)
    yield
    for name, fns in hooks.items():
        session_hooks._hooks[name][:] = fns
    after_commit._queues[:] = queues


def _commit(session: Session) -> None:
    session.begin()
    session.commit()


def test_a_hook_added_during_after_commit_runs_from_the_next_commit() -> None:
    calls: list[str] = []
    added = False

    def late(_session: Session) -> None:
        calls.append("late")

    def adds_a_hook(_session: Session) -> None:
        nonlocal added
        if not added:
            added = True
            add_session_hook("after_commit", late)

    add_session_hook("after_commit", adds_a_hook)
    with Session() as session:
        _commit(session)
        assert calls == []
        _commit(session)
    assert calls == ["late"]


def test_a_queue_made_during_a_dispatch_is_used_from_the_next_transaction() -> None:
    made: list[AfterCommitQueue[int]] = []
    dispatched: list[list[int]] = []

    def make_a_queue(_items: list[str]) -> None:
        # What a lazy import of a module that defines a queue does.
        made.append(AfterCommitQueue("test_session_hooks.late_queue", dispatched.append))

    first: AfterCommitQueue[str] = AfterCommitQueue("test_session_hooks.first_queue", make_a_queue)
    with Session() as session:
        session.begin()
        first.append(session, "go")
        session.commit()
        assert len(made) == 1

        session.begin()
        made[0].append(session, 7)
        session.commit()
    assert dispatched == [[7]]


_SUBPROCESS_ENV = {
    # A minimal environment: no Celery or test settings of the parent leak in.
    **{key: os.environ[key] for key in ("PATH", "HOME", "VIRTUAL_ENV", "TMPDIR") if key in os.environ},
    "SECRET_KEY": "x" * 40,
    # Nothing listens there: a queued task fails fast and is logged, the commit stands.
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "CELERY_BROKER_URL": "redis://127.0.0.1:1/0",
    "DATABASE_URL": "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/none",
}


def _run(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        text=True,
        env=_SUBPROCESS_ENV,
        timeout=180,
    )


def test_a_script_commit_that_loads_the_tasks_lazily_succeeds() -> None:
    """The compose smoke's seed script: models and two services loaded, then a commit that queues an embedding.

    The dispatch imports ``specivo.tasks`` lazily, which creates more after-commit
    queues and session hooks while ``after_commit`` runs.
    """
    result = _run(
        """
        import sys
        from sqlalchemy.orm import Session
        import specivo.core.database
        import specivo.models.lookups, specivo.models.user, specivo.schemas.issue, specivo.schemas.project
        import specivo.services.issue_service, specivo.services.project_service
        from specivo.services import search_index_service

        assert "specivo.tasks" not in sys.modules, "the check needs the tasks to load during the commit"
        with Session() as session:
            session.begin()
            session.info.setdefault(search_index_service._PENDING_KEY, set()).add(("issue", 1))
            session.commit()
        assert "specivo.tasks" in sys.modules
        print("committed")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "committed"


def test_no_module_listens_to_the_hook_events_directly() -> None:
    """Every ``Session`` transaction listener goes through ``specivo.core.session_hooks``.

    A module that registers ``event.listens_for(Session, "after_commit")`` (or another
    hook event) itself breaks any commit that imports it lazily.
    """
    result = _run(
        """
        import importlib, pkgutil
        from sqlalchemy.orm import Session
        import specivo
        from specivo.core.session_hooks import HOOK_EVENTS

        skip = ("specivo.testing", "specivo.main", "specivo.__main__")
        for info in pkgutil.walk_packages(specivo.__path__, "specivo."):
            if not info.name.startswith(skip) and not info.name.endswith("__main__"):
                importlib.import_module(info.name)
        for name in HOOK_EVENTS:
            # Every Session class (RequestSession and other subclasses too).
            for cls, listeners in getattr(Session.dispatch, name)._clslevel.items():
                names = [f"{fn.__module__}.{fn.__qualname__}" for fn in listeners]
                assert names in ([], [f"specivo.core.session_hooks.run_{name}_hooks"]), (name, cls, names)
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "ok"
