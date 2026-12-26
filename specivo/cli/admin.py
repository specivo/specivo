"""Admin user management, password hashers, the import identifier map and the metadata check.

Usage::

    # Create admin (from bootstrap file — used by entrypoint)
    uv run python -m specivo.cli.admin create

    # Create admin (explicit args)
    uv run python -m specivo.cli.admin create --login admin --email admin@localhost --password secret

    # Reset password
    uv run python -m specivo.cli.admin reset-password --login admin --password newpass

    # Password hashers: what is registered and enabled, and how many accounts use each
    uv run python -m specivo.cli.admin password-hashers
    # Check a hasher against a known source row, without touching any account
    uv run python -m specivo.cli.admin password-hashers test redmine_sha1 \
        --field salt=... --field hashed_password=... --password '...'

    # Accounts still holding an imported (legacy) password hash
    uv run python -m specivo.cli.admin legacy-passwords
    # Expire them now: each has to set a new password through recovery
    uv run python -m specivo.cli.admin legacy-passwords expire --yes

    # Imports in the identifier map: one scope per source system and instance
    uv run python -m specivo.cli.admin import-map list
    # Move a scope to the key the next import will use (a dry run without --yes)
    uv run python -m specivo.cli.admin import-map rename --system redmine \
        --from 'postgresql://redmine:***@db.internal/redmine' --to tracker.example.com --yes
    # Text, relations and parents an import could not link yet, waiting in its links file
    uv run python -m specivo.cli.admin import-map pending --links-file /import/specivo-links.redmine.t.sqlite
    # Link what can be linked now (a dry run without --yes)
    uv run python -m specivo.cli.admin import-map resolve-pending --links-file /import/... --yes
    # After cut-over: forget a scope's rows (a dry run without --yes); no delta import after that
    uv run python -m specivo.cli.admin import-map purge --system redmine --instance tracker.example.com --yes

    # Issues whose stored metadata does not match their schemas (read-only; keys, never values)
    uv run python -m specivo.cli.admin metadata-check [--project KEY]

The ``create`` subcommand is idempotent: existing admins are skipped,
non-admin users are promoted.  When no CLI args are given it reads the
bootstrap file and deletes it after success: ``/app/data/state/bootstrap.json``,
where the container's root step moves it, or ``/app/data/.bootstrap.json``,
where the installer writes it.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from specivo.core.config import get_settings
from specivo.core.email_address import stored_email
from specivo.core.utils import utcnow
from specivo.importers.core.id_map import IdMapScope, ScopeRenameError, list_scopes, purge_scope, rename_scope
from specivo.importers.core.links_file import LinksFileError, LinksStore, read_scope
from specivo.importers.load.pending_links import LinksOutcome, resolve_links_file
from specivo.models.user import User
from specivo.realtime.control import access_changed
from specivo.realtime.publisher import drain
from specivo.services.agent_owner_service import AgentOwnerService
from specivo.services.anonymous_user_service import RESERVED_LOGIN_PREFIX, is_reserved_login
from specivo.services.auth_utils import hash_password, legacy_hashes_expired
from specivo.services.metadata_schema_service import InvalidIssues, MetadataSchemaService
from specivo.services.password_hashers import (
    BCRYPT_PREFIXES,
    CredentialImportError,
    PasswordHasherRegistry,
    get_password_hasher_registry,
)
from specivo.services.user_service import UserService

logger = logging.getLogger(__name__)

# In the order they are tried. The entrypoint, when started as root, moves the
# installer's file from the top of the data directory into state/, which the
# unprivileged app user owns and so can delete it from.
BOOTSTRAP_PATHS = (Path("/app/data/state/bootstrap.json"), Path("/app/data/.bootstrap.json"))


def _bootstrap_path() -> Path | None:
    return next((path for path in BOOTSTRAP_PATHS if path.exists()), None)


async def _create_admin(
    session: AsyncSession,
    login: str,
    email: str,
    password: str,
) -> None:
    """Create or promote an admin user."""
    if is_reserved_login(login):
        print(f"Error: logins starting with '{RESERVED_LOGIN_PREFIX}' are reserved for the system.", file=sys.stderr)
        sys.exit(1)

    result = await session.execute(select(User).where(func.lower(User.login) == login.lower()))
    user = result.scalar_one_or_none()

    if user is not None:
        if user.is_admin:
            print(f"Admin user '{login}' already exists — skipping.")
            return
        refusal = await AgentOwnerService.promotion_refusal(session, user)
        if refusal is not None:
            print(f"Error: {refusal}", file=sys.stderr)
            sys.exit(1)
        user.is_admin = True
        # Live update subscriptions of this user are re-resolved as an admin's.
        access_changed(session, user_id=user.id)
        await session.commit()
        await drain()
        print(f"User '{login}' promoted to admin.")
        return

    stored = stored_email(email)
    if stored is None:
        print(f"Error: '{email}' is not a valid email address.", file=sys.stderr)
        sys.exit(1)
    now = utcnow()
    user = User(
        login=login,
        email=stored,
        password_hash=hash_password(password),
        display_name=login.capitalize(),
        status="active",
        is_admin=True,
        email_verified_at=now,
        password_changed_at=now,
    )
    session.add(user)
    await session.commit()
    print(f"Admin user '{login}' created.")


async def _reset_password(
    session: AsyncSession,
    login: str,
    password: str,
) -> None:
    """Reset password for an existing user."""
    result = await session.execute(select(User).where(func.lower(User.login) == login.lower()))
    user = result.scalar_one_or_none()

    if user is None:
        print(f"Error: user '{login}' not found.", file=sys.stderr)
        sys.exit(1)
    if user.is_system_principal:
        print("Error: system accounts (the anonymous user, '$' logins) cannot have a password.", file=sys.stderr)
        sys.exit(1)

    user.password_hash = hash_password(password)
    user.password_changed_at = utcnow()
    user.failed_login_count = 0
    user.locked_until = None
    # An operator reset is compromise recovery: every existing session of the
    # account ends now, its access tokens included, and so do its calendar feed URLs.
    revoked = await UserService().revoke_sessions_and_feeds(session, user.id, reason="admin_cli_password_reset")
    await session.commit()
    print(
        f"Password reset for user '{login}'. Sessions revoked: {revoked.sessions_revoked}. "
        f"Calendar feeds revoked: {revoked.calendar_feeds_revoked}."
    )


async def _run_create(args: argparse.Namespace) -> None:
    login = args.login
    email = args.email
    password = args.password
    bootstrap_path = _bootstrap_path() if not password else None

    if bootstrap_path is not None:
        data = json.loads(bootstrap_path.read_text())
        login = login or data.get("login", "admin")
        email = email or data.get("email", "admin@localhost")
        password = data.get("password", "")

    if not password:
        print("Error: password required (via --password or bootstrap file).", file=sys.stderr)
        sys.exit(1)

    if len(password) < 8:
        print("Error: password must be at least 8 characters.", file=sys.stderr)
        sys.exit(1)

    settings = get_settings()
    engine = create_async_engine(settings.database_url, echo=False)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as session:
        await _create_admin(session, login, email, password)

    await engine.dispose()

    if bootstrap_path is not None:
        try:
            bootstrap_path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"Warning: could not delete {bootstrap_path} ({exc}); delete it by hand.", file=sys.stderr)
        else:
            print("Bootstrap file consumed and deleted.")


async def _run_reset(args: argparse.Namespace) -> None:
    if not args.login:
        print("Error: --login is required.", file=sys.stderr)
        sys.exit(1)
    if not args.password:
        print("Error: --password is required.", file=sys.stderr)
        sys.exit(1)
    if len(args.password) < 8:
        print("Error: password must be at least 8 characters.", file=sys.stderr)
        sys.exit(1)

    settings = get_settings()
    engine = create_async_engine(settings.database_url, echo=False)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as session:
        await _reset_password(session, args.login, args.password)

    await engine.dispose()


# ---------------------------------------------------------------------------
# Password hashers and legacy hashes
# ---------------------------------------------------------------------------


def _legacy_hash_clause():
    """Rows whose hash is stored under a legacy ``<algorithm>$`` prefix."""
    return User.password_hash.is_not(None) & ~User.password_hash.startswith("$")


def _algorithm_of_hash_expr():
    """SQL for the ``<algorithm>`` part of a legacy hash."""
    return func.split_part(User.password_hash, "$", 1)


async def _hash_counts(session: AsyncSession) -> dict[str, int]:
    """Return how many accounts hold a hash under each algorithm id."""
    counts: dict[str, int] = {}
    native = (
        await session.execute(
            select(func.count()).where(
                User.password_hash.is_not(None),
                func.substr(User.password_hash, 1, 4).in_(BCRYPT_PREFIXES),
            )
        )
    ).scalar_one()
    counts["bcrypt"] = native
    algorithm = _algorithm_of_hash_expr()
    rows = await session.execute(select(algorithm, func.count()).where(_legacy_hash_clause()).group_by(algorithm))
    for name, count in rows.all():
        counts[name] = count  # noqa: PERF403
    return counts


def _print_hashers(registry: PasswordHasherRegistry, counts: dict[str, int]) -> None:
    settings = get_settings()
    enabled = set(settings.legacy_password_algorithms)
    rows = [("bcrypt", "core (preferred)", "yes", counts.get("bcrypt", 0))]
    for algorithm, entry in sorted(registry.legacy().items()):
        rows.append((algorithm, entry.origin, "yes" if algorithm in enabled else "no", counts.get(algorithm, 0)))
    for algorithm in sorted(set(counts) - {"bcrypt"} - set(registry.legacy())):
        rows.append((algorithm, "NOT REGISTERED", "no", counts[algorithm]))  # noqa: PERF401

    print(f"{'ALGORITHM':<24} {'ORIGIN':<40} {'ENABLED':<8} USERS")
    for algorithm, origin, is_enabled, count in rows:
        print(f"{algorithm:<24} {origin:<40} {is_enabled:<8} {count}")

    missing = sorted(enabled - set(registry.legacy()))
    if missing:
        print(f"\nWarning: LEGACY_PASSWORD_ALGORITHMS lists unregistered ids: {', '.join(missing)}")
    cutoff = settings.legacy_password_hashes_expire_at
    if cutoff is not None:
        state = "passed: legacy hashes no longer verify" if legacy_hashes_expired() else "not reached yet"
        print(f"\nLEGACY_PASSWORD_HASHES_EXPIRE_AT: {cutoff.isoformat()} ({state})")


async def _run_password_hashers(args: argparse.Namespace) -> None:  # noqa: ARG001
    registry = get_password_hasher_registry()
    settings = get_settings()
    engine = create_async_engine(settings.database_url, echo=False)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        counts = await _hash_counts(session)
    await engine.dispose()
    _print_hashers(registry, counts)


def _parse_fields(pairs: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for pair in pairs:
        key, separator, value = pair.partition("=")
        if not separator or not key:
            raise SystemExit(f"Error: --field expects name=value, got {pair!r}")
        fields[key] = value
    return fields


def _run_password_hasher_test(args: argparse.Namespace) -> int:
    """Build a stored value from source fields and check a password against it.

    Touches no account and does not require the algorithm to be enabled: it is
    for checking a hasher against a known vector before turning it on.
    """
    registry = get_password_hasher_registry()
    hasher = registry.get(args.algorithm)
    if hasher is None:
        known = ", ".join(sorted(registry.legacy())) or "none"
        print(f"Error: no password hasher '{args.algorithm}' is registered (registered: {known}).", file=sys.stderr)
        return 2

    password = args.password if args.password is not None else getpass.getpass("Password to check: ")
    try:
        encoded = hasher.from_source(_parse_fields(args.field or []))
    except CredentialImportError as exc:
        print(f"Error: the source fields were rejected: {exc}", file=sys.stderr)
        return 2

    matched = bool(hasher.verify(password, encoded))
    enabled = args.algorithm in get_settings().legacy_password_algorithms
    print(f"Stored form: {encoded.split('$', 1)[0]}$... ({len(encoded)} characters)")
    print("Result: MATCH" if matched else "Result: NO MATCH")
    if not enabled:
        print(f"Note: '{args.algorithm}' is not in LEGACY_PASSWORD_ALGORITHMS, so sign-in would not use it yet.")
    return 0 if matched else 1


async def legacy_password_rows(session: AsyncSession) -> list[tuple[str, str, str, object]]:
    """Return ``(login, status, algorithm, last_login_at)`` for every legacy hash."""
    algorithm = _algorithm_of_hash_expr()
    stmt = (
        select(User.login, User.status, algorithm, User.last_login_at)
        .where(_legacy_hash_clause())
        .order_by(algorithm, User.login)
    )
    return [tuple(row) for row in (await session.execute(stmt)).all()]


async def expire_legacy_passwords(session: AsyncSession, algorithm: str | None = None) -> int:
    """Replace legacy hashes with an unusable one and flag a password change.

    Limited to *algorithm* when given. Returns how many accounts were expired;
    the caller commits.
    """
    clause = _legacy_hash_clause()
    if algorithm:
        clause = clause & (_algorithm_of_hash_expr() == algorithm)
    # In id order: each account's row is locked by the feed sweep until the batch commits.
    user_ids = list((await session.execute(select(User.id).where(clause).order_by(User.id))).scalars().all())
    count = len(user_ids)
    if not count:
        return 0
    # The password is replaced by one nobody knows: every session of these
    # accounts ends now (a session left behind could not even complete the
    # forced change, which asks for the current password). Their calendar feed
    # URLs end too, as with every forced password change.
    users = UserService()
    for user_id in user_ids:
        await users.revoke_sessions_and_feeds(session, user_id, reason="legacy_password_expired")
    # One hash of a discarded random secret serves every row: nobody can
    # produce a password matching it, so sharing it reveals nothing.
    unusable = hash_password(secrets.token_urlsafe(32))
    # Service accounts authenticate with API keys and cannot carry the
    # forced-change flag (a CHECK forbids it); they simply lose the hash.
    await session.execute(
        update(User)
        .where(clause, User.is_service_account.is_(True))
        .values(password_hash=None)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(User)
        .where(clause)
        .values(password_hash=unusable, must_change_password=True)
        .execution_options(synchronize_session=False)
    )
    return count


async def _run_legacy_report(args: argparse.Namespace) -> None:  # noqa: ARG001
    settings = get_settings()
    engine = create_async_engine(settings.database_url, echo=False)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        rows = await legacy_password_rows(session)
    await engine.dispose()

    if not rows:
        print("No account holds a legacy password hash.")
        return
    by_algorithm: dict[str, int] = {}
    print(f"{'LOGIN':<32} {'STATUS':<22} {'ALGORITHM':<24} LAST SIGN-IN")
    for login, status, name, last_login in rows:
        by_algorithm[name] = by_algorithm.get(name, 0) + 1
        seen = last_login.isoformat() if isinstance(last_login, datetime) else "never"
        print(f"{login:<32} {status:<22} {name:<24} {seen}")
    print()
    for name, count in sorted(by_algorithm.items()):
        print(f"{name}: {count} account(s)")


async def _run_legacy_expire(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, echo=False)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        if not args.yes:
            rows = await legacy_password_rows(session)
            count = sum(1 for row in rows if not args.algorithm or row[2] == args.algorithm)
            print(f"{count} account(s) would lose their imported password. Re-run with --yes to expire them.")
        else:
            count = await expire_legacy_passwords(session, args.algorithm)
            await session.commit()
            print(f"Expired {count} legacy password hash(es). Those accounts must now use password recovery.")
    await engine.dispose()
    return 0


def format_scopes(scopes: list[IdMapScope]) -> str:
    """Return the ``import-map list`` table: one block per scope, its rows counted per entity type."""
    if not scopes:
        return "The identifier map is empty: nothing has been imported into this database."
    lines: list[str] = []
    for scope in scopes:
        last = scope.last_imported_at.isoformat(timespec="seconds") if scope.last_imported_at else "unknown"
        lines.append(f"{scope.source_system} @ {scope.source_instance}")
        lines.append(f"  {scope.total} row(s) from {scope.runs} run(s), last written {last}")
        width = max(len(name) for name in scope.counts)
        lines.extend(f"  {name:<{width}}  {count}" for name, count in sorted(scope.counts.items()))
        lines.append("")
    return "\n".join(lines).rstrip()


def _session_factory() -> tuple[async_sessionmaker[AsyncSession], AsyncEngine]:
    engine = create_async_engine(get_settings().database_url, echo=False)
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False), engine


async def _run_import_map_list(args: argparse.Namespace) -> int:  # noqa: ARG001
    factory, engine = _session_factory()
    try:
        async with factory() as session:
            scopes = await list_scopes(session)
    finally:
        await engine.dispose()
    print(format_scopes(scopes))
    return 0


def rename_targets(args: argparse.Namespace) -> tuple[str, str, str, str]:
    """Return ``(from_system, from_instance, to_system, to_instance)`` from the ``import-map rename`` options.

    ``--system`` gives both systems; ``--from-system``/``--to-system`` set one
    side each. An instance left out stays as it is.
    """
    from_system = args.from_system or args.system
    to_system = args.to_system or args.system or from_system
    if not from_system:
        raise ScopeRenameError("Give the scope's system with --system (or --from-system)")
    if args.from_instance is None:
        raise ScopeRenameError("Give the scope's current instance with --from")
    to_instance = args.from_instance if args.to_instance is None else args.to_instance
    return from_system, args.from_instance, to_system, to_instance


async def _run_import_map_rename(args: argparse.Namespace) -> int:
    try:
        from_system, from_instance, to_system, to_instance = rename_targets(args)
    except ScopeRenameError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    dry_run = args.dry_run or not args.yes
    factory, engine = _session_factory()
    try:
        async with factory() as session:
            try:
                moved = await rename_scope(
                    session,
                    from_system=from_system,
                    from_instance=from_instance,
                    to_system=to_system,
                    to_instance=to_instance,
                    dry_run=dry_run,
                )
            except ScopeRenameError as exc:
                await session.rollback()
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            await session.commit()
    finally:
        await engine.dispose()
    move = f"{from_system} @ {from_instance} to {to_system} @ {to_instance}"
    if dry_run:
        print(f"{moved} row(s) would move from {move}. Nothing was changed; re-run with --yes to move them.")
    else:
        print(f"Moved {moved} row(s) from {move}.")
    return 0


def format_pending(
    path: Path,
    scope: tuple[str, str] | None,
    texts: int,
    by_kind: dict[str, int],
    links: dict[str, int] | None = None,
) -> str:
    """Return the ``import-map pending`` listing.

    The file's scope; its texts, with the records waited for per kind; and the
    relations and issue parents waiting for an issue.
    """
    links = links or {}
    if scope is None or not (texts or links):
        return (
            f"Nothing is waiting in {path}: no imported text, relation or parent names a record that has not been "
            "imported."
        )
    lines: list[str] = []
    if texts:
        lines.append(f"{scope[0]} @ {scope[1]}: {texts} text(s) wait for records not imported yet")
        width = max(len(kind) for kind in by_kind)
        lines.extend(f"  {kind:<{width}}  {count}" for kind, count in sorted(by_kind.items()))
    if links:
        parts = []
        if links.get("relation"):
            parts.append(f"{links['relation']} relation(s)")
        if links.get("parent"):
            parts.append(f"{links['parent']} issue parent(s)")
        lines.append(f"{scope[0]} @ {scope[1]}: {' and '.join(parts)} wait for issues not imported yet")
    return "\n".join(lines)


def _edited(outcome: LinksOutcome) -> str:
    examples = ", ".join(f"{entity} {row_id}" for entity, row_id in outcome.edited[:5])
    suffix = f" ({examples})" if examples else ""
    return f"{len(outcome.edited)} left alone because they were edited after import{suffix}"


def format_resolve(outcome: LinksOutcome, *, dry_run: bool) -> str:
    """Return what ``import-map resolve-pending`` did, or would do."""
    if outcome.scope is None:
        return f"Nothing is waiting in {outcome.path}."
    ignored = ""
    if outcome.untrusted or outcome.foreign:
        ignored = (
            f" Ignored{' and removed' if not dry_run else ''}: {outcome.untrusted} row(s) this installation did not "
            f"write, {outcome.foreign} naming records this source did not import."
        )
    links = ""
    if outcome.relations_linked or outcome.parents_linked or outcome.link_problems or outcome.links_waiting:
        refused = len(outcome.link_problems)
        if dry_run:
            links = (
                f" {outcome.relations_linked} relation(s) would be made and {outcome.parents_linked} parent(s) set; "
                f"{refused} refused or left alone; {outcome.links_waiting} still waiting."
            )
        else:
            links = (
                f" Made {outcome.relations_linked} relation(s) and set {outcome.parents_linked} parent(s); "
                f"{refused} refused or left alone; {outcome.links_waiting} still waiting."
            )
    if dry_run:
        summary = (
            f"{len(outcome.linked)} text(s) would be linked, {_edited(outcome)}, {outcome.waiting} still waiting."
            f"{links} Nothing was changed; re-run with --yes to write them.{ignored}"
        )
    else:
        summary = (
            f"Linked {len(outcome.linked)} text(s); {_edited(outcome)}; {outcome.waiting} still waiting."
            f"{links}{ignored}"
        )
    return "\n".join([summary, *(f"  {line}" for line in outcome.link_problems)])


def format_purge(system: str, instance: str, count: int, *, dry_run: bool) -> str:
    """Return what ``import-map purge`` did, or would do."""
    if not count:
        return f"The scope {system} @ {instance} has no rows; nothing to purge."
    if dry_run:
        return (
            f"{count} row(s) of {system} @ {instance} would be deleted. "
            "Nothing was changed; re-run with --yes to delete them."
        )
    return (
        f"Deleted {count} row(s) of {system} @ {instance}. A later import of this source can no longer tell what "
        "is already here."
    )


async def _run_import_map_pending(args: argparse.Namespace) -> int:
    path = Path(args.links_file)
    if not os.path.lexists(path):  # noqa: ASYNC240
        print(format_pending(path, None, 0, {}))
        return 0
    try:
        scope = read_scope(path)
        if scope is None:
            print(format_pending(path, None, 0, {}))
            return 0
        store = LinksStore.open(path, *scope, writable=False)
    except LinksFileError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    try:
        print(format_pending(path, scope, store.count_texts(), store.counts_by_kind(), store.waiting_links()))
    finally:
        store.rollback()
    return 0


async def _run_import_map_resolve_pending(args: argparse.Namespace) -> int:
    dry_run = not args.yes
    factory, engine = _session_factory()
    try:
        async with factory() as session:
            try:
                outcome = await resolve_links_file(session, Path(args.links_file), dry_run=dry_run)
            except LinksFileError as exc:
                await session.rollback()
                print(f"Error: {exc}", file=sys.stderr)
                return 1
    finally:
        await engine.dispose()
    print(format_resolve(outcome, dry_run=dry_run))
    return 0


async def _run_import_map_purge(args: argparse.Namespace) -> int:
    dry_run = not args.yes
    factory, engine = _session_factory()
    try:
        async with factory() as session:
            count = await purge_scope(session, args.system, args.instance, dry_run=dry_run)
            await session.commit()
    finally:
        await engine.dispose()
    print(format_purge(args.system, args.instance, count, dry_run=dry_run))
    return 0


_IMPORT_MAP_RUNNERS = {
    "list": _run_import_map_list,
    "rename": _run_import_map_rename,
    "pending": _run_import_map_pending,
    "resolve-pending": _run_import_map_resolve_pending,
    "purge": _run_import_map_purge,
}


def _add_import_map_commands(sub: argparse._SubParsersAction) -> None:
    import_map = sub.add_parser(
        "import-map",
        help="Inspect and rename the scopes of the import identifier map",
        description=(
            "Every import records which source record became which Specivo row, under a scope: the source "
            "system and instance. A later import with the same scope skips what is already there."
        ),
    )
    import_map_sub = import_map.add_subparsers(dest="import_map_command", required=True)
    import_map_sub.add_parser(
        "list", help="List the scopes: system, instance, rows per entity type, runs and when the last one wrote"
    )
    rename = import_map_sub.add_parser(
        "rename",
        help="Move a scope to a new system and/or instance, so the next import under that key finds its rows",
        description=(
            "Move every row of one scope to another in one transaction. Use it when the next import will be keyed "
            "differently from an earlier one: a direct Redmine import was keyed by its masked database URL, a "
            "bundle by the instance its manifest names. Refused when the target scope already holds rows. "
            "Without --yes it is a dry run: it checks and counts, and changes nothing."
        ),
    )
    rename.add_argument("--system", help="The source system on both sides, e.g. redmine")
    rename.add_argument("--from-system", help="The scope's current system, when it changes (e.g. bundle)")
    rename.add_argument("--to-system", help="The new system, when it changes")
    rename.add_argument(
        "--from", "--from-instance", dest="from_instance", metavar="INSTANCE", help="The scope's current instance"
    )
    rename.add_argument(
        "--to", "--to-instance", dest="to_instance", metavar="INSTANCE", help="The new instance (default: unchanged)"
    )
    rename.add_argument("--dry-run", action="store_true", help="Only check and count (the default without --yes)")
    rename.add_argument("--yes", action="store_true", help="Actually move the rows")

    links_help = "The links file the imports of the source keep (by default next to the bundles)"
    pending = import_map_sub.add_parser(
        "pending",
        help="Count the texts, relations and parents waiting in a links file for records not imported yet",
        description=(
            "An import writes a reference to a record it did not import as plain text, and keeps the text in its "
            "links file so a later import of the same source can turn it into a link; a relation or an issue "
            "parent naming an issue it did not import waits there too. This lists the file's scope, how many "
            "texts wait and for how many records of each kind, and how many relations and parents wait. Reads only."
        ),
    )
    pending.add_argument("--links-file", required=True, metavar="PATH", help=links_help)
    resolve = import_map_sub.add_parser(
        "resolve-pending",
        help="Link the texts, relations and parents in a links file whose records have been imported since",
        description=(
            "What every import of a bundle does, on demand: each waiting parent whose issue is now in the "
            "identifier map is set (unless the issue has another parent by now), each waiting relation whose two "
            "issues are is made, with the checks any relation gets, and each waiting text whose records are is "
            "expanded again, keeping its updated_at; a text edited since it was imported is left alone and "
            "dropped from the file. The file is rewritten, or deleted when nothing is left. Without --yes it is a "
            "dry run: it reports, and changes nothing."
        ),
    )
    resolve.add_argument("--links-file", required=True, metavar="PATH", help=links_help)
    resolve.add_argument("--yes", action="store_true", help="Actually write the links")
    purge = import_map_sub.add_parser(
        "purge",
        help="Delete one scope's rows after cut-over; delta imports of that source are impossible afterwards",
        description=(
            "Delete every identifier-map row of one scope, once its source is retired and will not be imported "
            "again. The imported records stay. WARNING: the rows are how a later import recognises what is already "
            "here, so after a purge delta imports of that source are impossible: a later import would create "
            "everything again. Delete the scope's links file too. Without --yes it is a dry run: it counts, and "
            "changes nothing."
        ),
    )
    purge.add_argument("--system", required=True, help="The scope's source system, e.g. redmine")
    purge.add_argument("--instance", required=True, help="The scope's instance")
    purge.add_argument("--yes", action="store_true", help="Actually delete the rows")


def format_metadata_check(reports: list[InvalidIssues]) -> str:
    """Return the ``metadata-check`` report: per project and schema, counts, key names and issue keys.

    Never prints a value: stored metadata can hold anything.
    """
    if not reports:
        return "No issue holds metadata that breaks its schemas."
    lines: list[str] = []
    for report in sorted(reports, key=lambda r: (r.project_key, r.schema_name)):
        lines.append(f'{report.project_key}, schema "{report.schema_name}": {len(report.issue_keys)} issue(s)')
        keys = sorted(report.keys.items(), key=lambda item: (-item[1], item[0]))
        lines.append("  keys:   " + ", ".join(f"{name or '(whole object)'} ({count})" for name, count in keys))
        lines.append("  issues: " + ", ".join(report.issue_keys))
        lines.append("")
    total = len({key for report in reports for key in report.issue_keys})
    lines.append(f"{total} issue(s) in all. They stay editable; a write to a listed key is refused until it is fixed.")
    return "\n".join(lines)


async def print_metadata_check(session: AsyncSession, project_key: str | None) -> int:
    """Print the ``metadata-check`` report for one project (by key) or all of them. Read-only."""
    from specivo.models.project import Project

    project_id = None
    if project_key:
        project_id = (
            await session.execute(select(Project.id).where(func.upper(Project.key) == project_key.upper()))
        ).scalar_one_or_none()
        if project_id is None:
            print(f"No project with key {project_key.upper()}.", file=sys.stderr)
            return 1
    reports = await MetadataSchemaService().find_invalid_issues(session, project_id)
    print(format_metadata_check(reports))
    return 0


async def _run_metadata_check(args: argparse.Namespace) -> int:
    factory, engine = _session_factory()
    try:
        async with factory() as session:
            return await print_metadata_check(session, args.project)
    finally:
        await engine.dispose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Specivo admin management")
    sub = parser.add_subparsers(dest="command", required=True)

    create_parser = sub.add_parser("create", help="Create admin user")
    create_parser.add_argument("--login", default="admin")
    create_parser.add_argument("--email", default="admin@localhost")
    create_parser.add_argument("--password", default="")

    reset_parser = sub.add_parser("reset-password", help="Reset user password")
    reset_parser.add_argument("--login", required=True)
    reset_parser.add_argument("--password", required=True)

    hashers_parser = sub.add_parser(
        "password-hashers", help="List password hashers, whether each is enabled, and how many accounts use it"
    )
    hashers_sub = hashers_parser.add_subparsers(dest="hashers_command")
    hashers_test = hashers_sub.add_parser("test", help="Check a hasher against a known source row")
    hashers_test.add_argument("algorithm", help="Algorithm id, e.g. redmine_sha1")
    hashers_test.add_argument(
        "--field",
        "--fields",
        action="append",
        metavar="NAME=VALUE",
        help="A source credential column, repeatable (e.g. --field salt=... --field hashed_password=...)",
    )
    hashers_test.add_argument("--password", help="The password to check. Prompted for when omitted.")

    legacy_parser = sub.add_parser("legacy-passwords", help="Report accounts still holding an imported password hash")
    legacy_sub = legacy_parser.add_subparsers(dest="legacy_command")
    legacy_expire = legacy_sub.add_parser(
        "expire", help="Replace legacy hashes with unusable ones; the accounts must use password recovery"
    )
    legacy_expire.add_argument("--algorithm", help="Only expire hashes under this algorithm id")
    legacy_expire.add_argument("--yes", action="store_true", help="Actually do it (otherwise only count)")

    _add_import_map_commands(sub)

    check_parser = sub.add_parser(
        "metadata-check",
        help="List issues whose stored metadata does not match their schemas (read-only, prints no values)",
    )
    check_parser.add_argument("--project", help="Only this project, by key")
    return parser


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    args = build_parser().parse_args()

    # Load plugins as the web app does, so plugin-provided hashers are listed.
    from specivo.core.plugin_manager import bootstrap

    bootstrap()

    if args.command == "create":
        asyncio.run(_run_create(args))
    elif args.command == "reset-password":
        asyncio.run(_run_reset(args))
    elif args.command == "password-hashers":
        if args.hashers_command == "test":
            sys.exit(_run_password_hasher_test(args))
        asyncio.run(_run_password_hashers(args))
    elif args.command == "legacy-passwords":
        if args.legacy_command == "expire":
            sys.exit(asyncio.run(_run_legacy_expire(args)))
        asyncio.run(_run_legacy_report(args))
    elif args.command == "import-map":
        sys.exit(asyncio.run(_IMPORT_MAP_RUNNERS[args.import_map_command](args)))
    elif args.command == "metadata-check":
        sys.exit(asyncio.run(_run_metadata_check(args)))


if __name__ == "__main__":
    main()
