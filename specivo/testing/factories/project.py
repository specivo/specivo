"""factory_boy factory for Project model.

A project the app creates has its modules switched on (``ProjectService``).
A built project gets the issue tracking module, which every issue read
requires, when it is inserted: pass ``modules=()`` for a project with issue
tracking off, or name the modules it should have. A test that adds the same
module row itself by hand keeps working: the duplicate of a row this module
added is dropped before the flush.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import factory
from sqlalchemy import event, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from specivo.models.project import EnabledModule, Project
from specivo.testing.factories.worker import WORKER_SUFFIX

#: The modules a built project gets unless the test names others.
DEFAULT_TEST_MODULES = ("issue_tracking",)
#: The attribute carrying a built project's modules to the insert listener.
_MODULES_ATTR = "_specivo_test_modules"
#: ``(project id, module)`` rows the insert listener added: only these are deduplicated.
_inserted: set[tuple[int, str]] = set()


class ProjectFactory(factory.Factory):
    """Builds Project model instances.

    All fields have sensible defaults. Override any field by passing kwargs::

        project = ProjectFactory.build(key="ACME", is_public=False)
        bare = ProjectFactory.build(modules=())  # no module on, issue tracking off
    """

    class Meta:
        model = Project

    name = factory.Sequence(lambda n: f"Test Project {n}")
    identifier = factory.Sequence(lambda n: f"test-project-{n}{WORKER_SUFFIX}")
    key = factory.Sequence(lambda n: f"TP{n:02d}{WORKER_SUFFIX.upper()}")
    description = None
    parent_id = None
    path = factory.LazyAttribute(lambda obj: obj.identifier.replace("-", "_"))
    is_public = False
    inherit_members = False
    status = 1
    issue_sequence = 0
    settings = factory.LazyFunction(dict)

    @factory.post_generation
    def modules(obj: Project, _create: bool, extracted: Iterable[str] | None, **_kwargs: Any) -> None:  # noqa: N805
        """Remember the modules to switch on when the project is inserted (default: issue tracking)."""
        names = DEFAULT_TEST_MODULES if extracted is None else tuple(extracted)
        setattr(obj, _MODULES_ATTR, names)


@event.listens_for(Project, "after_insert")
def _insert_test_modules(_mapper: Any, connection: Any, project: Project) -> None:
    """Switch on the modules of a built project (none for a project the app or a test made otherwise)."""
    names = getattr(project, _MODULES_ATTR, ())
    if names:
        _inserted.update((project.id, name) for name in names)
        connection.execute(
            insert(EnabledModule)
            .values([{"project_id": project.id, "name": name} for name in names])
            .on_conflict_do_nothing(index_elements=["project_id", "name"])
        )


@event.listens_for(Session, "before_flush")
def _drop_duplicate_modules(session: Session, _context: Any, _instances: Any) -> None:
    """Drop a module row a test adds for a built project that already has it (the listener above added it).

    Only rows the listener added count: a test inserting a duplicate on purpose still gets its error.
    """
    for obj in list(session.new):
        if not isinstance(obj, EnabledModule) or (obj.project_id, obj.name) not in _inserted:
            continue
        exists = session.execute(
            select(EnabledModule.id).where(EnabledModule.project_id == obj.project_id, EnabledModule.name == obj.name)
        ).first()
        if exists is not None:
            session.expunge(obj)
