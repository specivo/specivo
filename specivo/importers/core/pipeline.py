"""Phase pipeline that drives an import from end to end.

The pipeline owns three things: the order phases run in, the transaction each
phase runs in, and the summary the operator reads afterwards. It knows nothing
about any specific source or target entity — loaders register themselves
against a phase and the pipeline calls them.

**Ordering.** Phases run in the order declared by :class:`ImportPhase`, which
is a dependency order: an entity is never loaded before the entities it points
at. Relations and the issue-reference rewrite come late because they need every
issue in the run, not just the current project's.

**Transactions.** A normal run uses one session per phase and commits at the
end of it, so a failure in a late phase never discards verified earlier work
and ``--resume`` can pick up from there. The long phases also commit as they
go (see :meth:`PhaseContext.checkpoint`): after each project, and every
``commit_every`` records within one, so a failure late in a phase of millions
of rows keeps what came before it, row locks are not held for the whole phase,
and ``--resume`` continues from the last commit. That is safe because each
record is mapped in the id map in the same transaction as the row it became:
a retried record is found and skipped. A dry run instead shares a single
session across all phases and always rolls it back, which exercises the real
write path while guaranteeing nothing is persisted.

**Unregistered phases are skipped.** That keeps the pipeline usable while
loaders are still being written, and lets a source that has no wiki simply not
register the wiki phases.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.importers.core.id_map import ImportIdMap
from specivo.importers.core.progress import NullProgressReporter, ProgressReporter
from specivo.importers.core.source import SourceAdapter, id_map_system

logger = logging.getLogger(__name__)


class ImportPhase(StrEnum):
    """Import phases in dependency order.

    Declaration order is execution order — :data:`PHASE_ORDER` is derived from
    it, so inserting a phase here is all that is needed to schedule it.
    """

    BOOTSTRAP = "bootstrap"
    LOOKUPS = "lookups"
    USERS = "users"
    PROJECTS = "projects"
    PROJECT_LOOKUPS = "project_lookups"
    MEMBERSHIPS = "memberships"
    CUSTOM_FIELD_SCHEMAS = "custom_field_schemas"
    ISSUES = "issues"
    WATCHERS = "watchers"
    # Before the journals: history names the files it added and removed.
    ISSUE_ATTACHMENTS = "issue_attachments"
    JOURNALS = "journals"
    RELATIONS = "relations"
    VERSION_STATUSES = "version_statuses"
    WIKI_PAGES = "wiki_pages"
    WIKI_ATTACHMENTS = "wiki_attachments"
    TIME_ENTRIES = "time_entries"
    LINK_GRAPH = "link_graph"
    SEARCH_BACKFILL = "search_backfill"


PHASE_ORDER: tuple[ImportPhase, ...] = tuple(ImportPhase)


@dataclass(slots=True)
class ImportOptions:
    """Operator-supplied settings for one import run.

    Most fields come straight from the generic flags of the import command.
    Options only one source understands (its own file locations, say) belong to that source's adapter, not here.
    """

    source_instance: str
    dry_run: bool = False
    project_refs: tuple[str, ...] | None = None
    resume_run_id: uuid.UUID | None = None
    stop_after_phase: ImportPhase | None = None
    batch_size: int = 500
    # Records a long phase writes between commits (see PhaseContext.checkpoint).
    commit_every: int = 1000
    strict: bool = False
    dispatch_celery: bool = False
    project_key_map: dict[str, str] = field(default_factory=dict)
    flatten_excess_depth: bool = False
    merge_duplicate_statuses: bool = False
    # Carry source passwords over (opt-in). Takes effect only for algorithms
    # also listed in LEGACY_PASSWORD_ALGORITHMS, and never for administrators.
    import_passwords: bool = False
    # Make the source's administrators Specivo administrators (opt-in). Without
    # it they are imported as ordinary accounts and listed in the summary.
    import_admins: bool = False
    # Add to an earlier import of the same scope. Needed only by a source whose
    # scope comes from its data (a bundle); a resumed run implies it.
    continue_import: bool = False


@dataclass(slots=True)
class ImportWarning:
    """Something the operator should look at, which did not stop the import."""

    phase: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable form."""
        return {"phase": self.phase, "message": self.message, "context": self.context}


@dataclass
class ImportSummary:
    """What the run did: counts, warnings, and things needing follow-up."""

    run_id: uuid.UUID
    source_system: str
    source_instance: str
    dry_run: bool
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    created: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    reused: Counter[str] = field(default_factory=Counter)
    phases_run: list[str] = field(default_factory=list)
    warnings: list[ImportWarning] = field(default_factory=list)
    notes: dict[str, list[str]] = field(default_factory=dict)

    def record_created(self, entity_type: str, count: int = 1) -> None:
        """Count newly created rows of *entity_type*."""
        self.created[str(entity_type)] += count

    def record_skipped(self, entity_type: str, count: int = 1) -> None:
        """Count rows skipped because they were already imported."""
        self.skipped[str(entity_type)] += count

    def record_reused(self, entity_type: str, count: int = 1) -> None:
        """Count source entities matched onto a row Specivo already had.

        Distinct from skipped: nothing was created, but the source entity was
        mapped rather than passed over.
        """
        self.reused[str(entity_type)] += count

    def add_warning(self, phase: str, message: str, context: dict[str, Any] | None = None) -> None:
        """Append a warning for the final report."""
        self.warnings.append(ImportWarning(phase=str(phase), message=message, context=context or {}))

    def add_note(self, category: str, item: str) -> None:
        """Append *item* to a named follow-up list (e.g. logins needing a reset)."""
        self.notes.setdefault(category, []).append(item)

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable form for ``--report-json``."""
        return {
            "run_id": str(self.run_id),
            "source_system": self.source_system,
            "source_instance": self.source_instance,
            "dry_run": self.dry_run,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "created": dict(sorted(self.created.items())),
            "skipped": dict(sorted(self.skipped.items())),
            "reused": dict(sorted(self.reused.items())),
            "phases_run": list(self.phases_run),
            "warnings": [w.as_dict() for w in self.warnings],
            "notes": {k: list(v) for k, v in sorted(self.notes.items())},
        }

    def format_text(self) -> str:
        """Return the human-readable report printed at the end of a run."""
        lines: list[str] = []
        mode = "DRY RUN (nothing was written)" if self.dry_run else "IMPORT"
        lines.append(f"{mode} — {self.source_system} @ {self.source_instance}")
        lines.append(f"run id: {self.run_id}")
        if self.created:
            lines.append("")
            lines.append("Created:")
            for name, count in sorted(self.created.items()):
                lines.append(f"  {name:<20} {count}")
        if self.reused:
            lines.append("")
            lines.append("Matched onto existing rows:")
            for name, count in sorted(self.reused.items()):
                lines.append(f"  {name:<20} {count}")
        if self.skipped:
            lines.append("")
            lines.append("Skipped (already present):")
            for name, count in sorted(self.skipped.items()):
                lines.append(f"  {name:<20} {count}")
        for category, items in sorted(self.notes.items()):
            lines.append("")
            lines.append(f"{category} ({len(items)}):")
            lines.extend(f"  {item}" for item in items)
        if self.warnings:
            lines.append("")
            lines.append(f"Warnings ({len(self.warnings)}):")
            for warning in self.warnings:
                detail = ", ".join(f"{k}={v}" for k, v in sorted(warning.context.items()))
                suffix = f" ({detail})" if detail else ""
                lines.append(f"  [{warning.phase}] {warning.message}{suffix}")
        return "\n".join(lines)


@dataclass(slots=True)
class PhaseContext:
    """Everything a phase handler is given.

    ``project_refs`` is the resolved scope for the run. The projects phase fills
    it, so later phases iterate exactly the projects that were imported rather
    than re-deriving the scope.

    ``state`` is a scratch space carried between phases for anything one phase
    works out and a later one needs — group membership, for instance, which is
    read with the users but only applied when projects exist.

    ``can_commit`` says the phase owns its session and may commit part of its
    work early (see :meth:`checkpoint`); it is false in a dry run.
    """

    phase: ImportPhase
    session: AsyncSession
    adapter: SourceAdapter
    options: ImportOptions
    summary: ImportSummary
    reporter: ProgressReporter
    id_map: ImportIdMap
    project_refs: list[str] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    phase_end_hooks: list[Callable[[bool], None]] = field(default_factory=list)
    can_commit: bool = False
    uncommitted: int = 0

    async def checkpoint(self) -> None:
        """Commit what the phase has written so far.

        For a long phase, at a point where everything written is complete:
        after a project, or between two records. A failure after it then
        loses only the work since, and a resumed run skips what was committed,
        since every record is in the id map with the row it became. Does
        nothing in a dry run, which must not persist anything, nor in a phase
        that registered an :meth:`at_phase_end` hook, whose work outside the
        database is kept in step with the phase's one commit.
        """
        if not self.can_commit or self.phase_end_hooks:
            return
        await self.session.commit()
        self.uncommitted = 0

    async def record_written(self) -> None:
        """Count one record written, and :meth:`checkpoint` every ``commit_every`` of them."""
        self.uncommitted += 1
        if self.uncommitted >= max(self.options.commit_every, 1):
            await self.checkpoint()

    def at_phase_end(self, hook: Callable[[bool], None]) -> None:
        """Call *hook* once the phase's transaction has ended.

        It is passed ``True`` when the transaction committed, and ``False`` when
        it was rolled back: the phase failed, or the run is a dry run. For work
        outside the database (a file) that must only become permanent once the
        rows it describes are. A hook must not raise.
        """
        self.phase_end_hooks.append(hook)

    def warn(self, message: str, **context: Any) -> None:
        """Record a warning on both the reporter and the summary.

        Raises ``ImportError`` instead when the run is strict, turning anything
        skippable into a hard failure — used by CI and the test suite.
        """
        if self.options.strict:
            raise PhaseFailedError(f"[{self.phase}] {message} {context}".strip())
        self.reporter.warning(message, {"phase": str(self.phase), **context})
        self.summary.add_warning(str(self.phase), message, context)

    def tick(self, count: int = 1) -> None:
        """Report *count* processed items for the current phase."""
        self.reporter.item_done(str(self.phase), count)


def _end_phase(hooks: list[Callable[[bool], None]], *, committed: bool) -> None:
    for hook in hooks:
        try:
            hook(committed)
        except Exception:  # pragma: no cover - hooks report their own failures
            logger.exception("A phase-end hook failed")


class PhaseFailedError(RuntimeError):
    """A phase could not complete. Earlier committed phases are unaffected."""


PhaseHandler = Callable[[PhaseContext], Awaitable[None]]


class ImportPipeline:
    """Runs registered phase handlers in dependency order."""

    def __init__(
        self,
        adapter: SourceAdapter,
        session_factory: async_sessionmaker[AsyncSession],
        options: ImportOptions,
        reporter: ProgressReporter | None = None,
    ) -> None:
        self._adapter = adapter
        self._session_factory = session_factory
        self._options = options
        self._reporter = reporter or NullProgressReporter()
        self._handlers: dict[ImportPhase, list[PhaseHandler]] = {}

    def register(self, phase: ImportPhase, handler: PhaseHandler) -> None:
        """Add *handler* to *phase*. Handlers run in registration order."""
        self._handlers.setdefault(phase, []).append(handler)

    def register_all(self, handlers: dict[ImportPhase, PhaseHandler]) -> None:
        """Register one handler per phase from a mapping."""
        for phase, handler in handlers.items():
            self.register(phase, handler)

    def registered_phases(self) -> list[ImportPhase]:
        """Return the phases that have at least one handler, in run order."""
        return [phase for phase in PHASE_ORDER if self._handlers.get(phase)]

    async def run(self) -> ImportSummary:
        """Execute every registered phase and return the summary.

        The adapter is connected before the first phase and closed afterwards,
        including when a phase raises.
        """
        # Usually the source's own name; a bundle names the system it came from.
        system = id_map_system(self._adapter)
        summary = ImportSummary(
            run_id=self._options.resume_run_id or uuid.uuid4(),
            source_system=system,
            source_instance=self._options.source_instance,
            dry_run=self._options.dry_run,
        )

        # One map for the whole run: it caches lookups across the per-phase
        # sessions, and its identity is what makes a resumed run recognise the
        # rows an earlier attempt wrote.
        id_map = ImportIdMap(
            source_system=system,
            source_instance=self._options.source_instance,
            run_id=summary.run_id,
        )

        # Nobody in Specivo starts an import (it runs from the command line):
        # whatever it writes with a principal's provenance is autonomous.
        from specivo.services import acting_principal

        await self._adapter.connect()
        try:
            with acting_principal.autonomous():
                if self._options.dry_run:
                    # One transaction for the whole run, rolled back unconditionally:
                    # a dry run must exercise the real writes and persist none of them.
                    async with self._session_factory() as shared:
                        try:
                            await self._run_phases(summary, shared, id_map)
                        finally:
                            await shared.rollback()
                else:
                    await self._run_phases(summary, None, id_map)
        finally:
            await self._adapter.close()
            summary.finished_at = datetime.now(UTC)

        return summary

    async def _run_phases(self, summary: ImportSummary, shared: AsyncSession | None, id_map: ImportIdMap) -> None:
        """Run each registered phase, committing per phase unless sharing a session."""
        project_refs: list[str] = list(self._options.project_refs or [])
        state: dict[str, Any] = {}

        for phase in PHASE_ORDER:
            handlers = self._handlers.get(phase)
            if not handlers:
                logger.debug("Phase %s has no handler; skipping", phase)
                continue

            self._reporter.phase_started(str(phase))
            hooks: list[Callable[[bool], None]] = []
            try:
                async with self._phase_session(shared) as session:
                    context = PhaseContext(
                        phase=phase,
                        session=session,
                        adapter=self._adapter,
                        options=self._options,
                        summary=summary,
                        reporter=self._reporter,
                        id_map=id_map,
                        project_refs=project_refs,
                        state=state,
                        phase_end_hooks=hooks,
                        can_commit=shared is None,
                    )
                    for handler in handlers:
                        await handler(context)
                    # A handler may narrow or discover the project scope (the
                    # projects phase does), so carry its view into later phases.
                    project_refs = context.project_refs
                    state = context.state
            except BaseException:
                _end_phase(hooks, committed=False)
                raise
            # A shared session (a dry run) is rolled back at the end, never committed.
            _end_phase(hooks, committed=shared is None)

            summary.phases_run.append(str(phase))
            self._reporter.phase_done(str(phase))

            if self._options.stop_after_phase is not None and phase == self._options.stop_after_phase:
                logger.info("Stopping after phase %s as requested", phase)
                break

    @asynccontextmanager
    async def _phase_session(self, shared: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        """Yield the session for one phase.

        With a shared session (dry run) the caller owns the rollback. Otherwise
        the phase gets its own session and commits on success.

        Either way the session does not index content as it is written: the
        link graph and search backfill phases index everything once, after the
        references in imported text have been rewritten. Nor does it send outgoing webhook
        events: an import is not a stream of user changes.
        """
        from specivo.services.entity_link_index import defer_entity_links
        from specivo.services.search_index_service import defer_search_index
        from specivo.services.webhook_events import suppress_webhook_events

        if shared is not None:
            defer_search_index(shared)
            defer_entity_links(shared)
            suppress_webhook_events(shared)
            yield shared
            return

        async with self._session_factory() as session:
            defer_search_index(session)
            defer_entity_links(session)
            suppress_webhook_events(session)
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
