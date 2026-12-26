"""Load users, the import service account, and user groups.

Three things happen here that are worth knowing about.

**Passwords survive only when asked to.** With ``--import-passwords``, an
account whose source credential uses an algorithm listed in
``LEGACY_PASSWORD_ALGORITHMS`` keeps its password: the credential's raw source
columns go through the legacy hasher's ``from_source`` (for ``redmine_sha1``, the SHA1
digest wrapped in bcrypt), and the first sign-in replaces it with a native
hash. Everybody else — no flag, no credential (an LDAP account, a blank hash),
or an administrator, who always has to choose a new one — gets a random
unusable hash and is flagged ``must_change_password``, so whatever password the
account is eventually given by somebody else is not the one it keeps. The
report lists which accounts kept their password and which are waiting for one.

**Identity has to be squeezed into narrower columns.** Specivo requires an email
and enforces case-insensitive uniqueness on both login and email, while a source
can allow an account with no address at all. Anything that would collide or fail is
adjusted rather than dropped, and the adjustment is reported.

**Groups become groups.** A Specivo ``UserGroup`` holds project roles the same
way a user does, so a source group is imported as one, with its members, and the
memberships phase grants roles to the group itself. Group names are unique
case-insensitively in Specivo and may not be in the source, so a name that is already
taken is suffixed rather than merged onto whatever holds it.
"""

from __future__ import annotations

import logging
import re
import secrets
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.email_address import stored_email
from specivo.core.exceptions import ConflictError
from specivo.importers.core.backdate import backdate
from specivo.importers.core.ir import EntityType, IRGroup, IRUser
from specivo.importers.core.pipeline import PhaseContext, PhaseFailedError
from specivo.models.user import User
from specivo.models.user_group import UserGroup
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.auth_utils import hash_password
from specivo.services.password_hashers import CredentialImportError, get_password_hasher_registry
from specivo.services.user_group_service import UserGroupService

logger = logging.getLogger(__name__)

# Where the fallback author account's id is parked for later phases. Its id and
# not the object: each phase runs in its own session, so an instance loaded in
# an earlier one is detached by the time a later phase would use it.
IMPORT_ACCOUNT_STATE_KEY = "import_account_id"

# Report sections. The section name is printed as the heading of its list, so it
# has to read as a statement about the accounts under it.
NOTE_PASSWORD_SET_AT_FIRST_SIGN_IN = "accounts_that_will_be_asked_to_set_a_password_at_first_sign_in"  # noqa: S105
NOTE_SYNTHETIC_EMAIL = "accounts_given_a_placeholder_email"
NOTE_PASSWORD_KEPT = "accounts_that_keep_their_existing_password"  # noqa: S105
NOTE_ADMIN_PASSWORD_RESET = "administrators_asked_to_set_a_new_password"  # noqa: S105
NOTE_EXTERNAL_AUTH = "accounts_that_signed_in_through_an_external_directory"
NOTE_ADMINS_GRANTED = "accounts_imported_as_administrators"
NOTE_ADMINS_NOT_GRANTED = "source_administrators_imported_without_administrator_rights"
NOTE_NOT_ACTIVE = "accounts_imported_locked_or_not_active"

# Identifier under which the fallback author account is mapped, so a resumed
# run finds the one it made rather than creating another.
IMPORT_ACCOUNT_REF = "import_account"

# RFC 2606 reserves .invalid precisely so it can never resolve, which is what a
# placeholder address must guarantee.
_PLACEHOLDER_EMAIL_DOMAIN = "invalid"

_MAX_LOGIN = 100
# The login rule of every other account (schemas.user.UserCreate).
_MIN_LOGIN = 3
_LOGIN_DISALLOWED = re.compile(r"[^a-z0-9_-]+")
_REPEATED_DASH = re.compile(r"-{2,}")
_MAX_EMAIL = 255
_MAX_DISPLAY_NAME = 255
_MAX_GROUP_NAME = 255

_user_group_service = UserGroupService()


async def ensure_import_account(ctx: PhaseContext) -> User:
    """Return the service account that owns anything with no resolvable author.

    A source can keep a row whose author was deleted, and Specivo requires one, so
    the import needs an account to attribute those to. Marked as a service
    account so it is not mistaken for a person, and reused across runs.

    Always returns an instance attached to the current session, and always
    records the id, including when the account already existed. Returning early
    without recording it was a real defect: on a second or resumed run the
    account is found rather than created, and every later phase then looked for
    something that had never been put there.
    """
    cached_id = ctx.state.get(IMPORT_ACCOUNT_STATE_KEY)
    if isinstance(cached_id, int):
        cached = await ctx.session.get(User, cached_id)
        if cached is not None:
            return cached

    mapped_id = await ctx.id_map.get(ctx.session, EntityType.SYSTEM, IMPORT_ACCOUNT_REF)
    if mapped_id is not None:
        account = await ctx.session.get(User, mapped_id)
        if account is not None:
            ctx.state[IMPORT_ACCOUNT_STATE_KEY] = account.id
            return account

    # Named after the system the identifier map is keyed by, so a later bundle
    # of the same source reuses the account an earlier import created.
    system = ctx.id_map.source_system
    wanted = f"{system}-import"
    login, existing = await _import_account_login(ctx.session, wanted)
    if login != wanted:
        # A bundle names its own system, so the login it leads to may belong to
        # someone: a person, or a service account with another job. Neither is
        # ever made the author of imported records.
        ctx.warn(
            f"The login {wanted!r} belongs to an account the import did not create, so it was left alone; "
            "records without an author belong to another import account",
            account=login,
        )
    if existing is None:
        existing = User(
            login=login,
            email=_import_account_email(login),
            display_name=f"{system.replace('_', ' ').title()} Import",
            password_hash=_unusable_password(),
            status="active",
            is_admin=False,
            is_service_account=True,
            # Deliberately not flagged for a password change, and the CHECK on
            # users would reject the row if it were: this account authenticates
            # with an API key and has no password anyone could replace.
        )
        ctx.session.add(existing)
        await ctx.session.flush()
        ctx.summary.record_created(EntityType.SYSTEM)
    else:
        ctx.summary.record_reused(EntityType.SYSTEM)

    await ctx.id_map.put(ctx.session, EntityType.SYSTEM, IMPORT_ACCOUNT_REF, "users", existing.id)
    ctx.state[IMPORT_ACCOUNT_STATE_KEY] = existing.id
    return existing


def check_credential_import(ctx: PhaseContext) -> None:
    """Refuse to start an import with passwords that could not store them.

    Runs before anything is written. With ``--import-passwords``, every
    algorithm the adapter may emit has to be registered and listed in
    ``LEGACY_PASSWORD_ALGORITHMS``; otherwise the run stops here rather than
    importing accounts that would silently lose their passwords.
    """
    if not ctx.options.import_passwords:
        return
    algorithms = tuple(getattr(ctx.adapter, "credential_algorithms", ()))
    if not algorithms:
        ctx.warn("--import-passwords was given, but this source carries no passwords; every account will be reset")
        return
    for algorithm in algorithms:
        _require_enabled(algorithm)


def _require_enabled(algorithm: str) -> None:
    registry = get_password_hasher_registry()
    if registry.get(algorithm) is None:
        known = ", ".join(sorted(registry.legacy())) or "none"
        raise PhaseFailedError(
            f"Cannot import passwords: no password hasher is registered for '{algorithm}' (registered: {known})."
        )
    if algorithm not in get_settings().legacy_password_algorithms:
        raise PhaseFailedError(
            f"Cannot import passwords: the '{algorithm}' algorithm is not enabled. Add it to "
            "LEGACY_PASSWORD_ALGORITHMS, or run without --import-passwords to have every account set a new password."
        )


async def load_users(ctx: PhaseContext) -> None:
    """Create every source user that is not already imported."""
    async for ir in ctx.adapter.extract_users():
        if await ctx.id_map.get(ctx.session, EntityType.USER, ir.source_ref):
            ctx.summary.record_skipped(EntityType.USER)
            continue
        await load_user(ctx, ir)


async def load_user(ctx: PhaseContext, ir: IRUser) -> User:
    """Create one user from *ir*, adjusting identity where Specivo is stricter."""
    login = await _unique_login(ctx, ir)
    email, synthesised = await _unique_email(ctx, ir, login)
    kept_hash = _imported_password(ctx, ir, login)

    user = User(
        login=login,
        email=email,
        display_name=(ir.display_name or login)[:_MAX_DISPLAY_NAME],
        password_hash=kept_hash or _unusable_password(),
        status=ir.status,
        is_admin=ir.is_admin and ctx.options.import_admins,
        is_service_account=False,
        # Without a kept password nobody holds this one, so the first password
        # the account actually has will have been chosen by somebody else.
        # Making the owner replace it is the point; a person who recovers the
        # account by email picks their own and the flag clears itself. A kept
        # password keeps the source's own flag.
        must_change_password=ir.must_change_password if kept_hash else True,
        password_changed_at=ir.password_changed_at if kept_hash else None,
        language=_supported_language(ir.language),
        last_login_at=ir.last_login_at,
    )
    ctx.session.add(user)
    await ctx.session.flush()

    await backdate(ctx.session, User, user.id, created_at=ir.created_at, updated_at=ir.updated_at)
    await ctx.id_map.put(ctx.session, EntityType.USER, ir.source_ref, "users", user.id)

    ctx.summary.record_created(EntityType.USER)
    if kept_hash:
        ctx.summary.add_note(NOTE_PASSWORD_KEPT, login)
    else:
        ctx.summary.add_note(NOTE_PASSWORD_SET_AT_FIRST_SIGN_IN, login)
    _report_account(ctx, ir, login)
    if synthesised:
        ctx.summary.add_note(NOTE_SYNTHETIC_EMAIL, f"{login} ({email})")
    ctx.tick()
    return user


async def load_groups(ctx: PhaseContext) -> None:
    """Create a user group per source group, with the members that exist.

    Runs after :func:`load_users`, because a group can only hold the people the
    run has already imported. The group itself is what the memberships phase
    grants roles to, so this has to happen before projects are reached.
    """
    async for ir in ctx.adapter.extract_groups():
        if await ctx.id_map.get(ctx.session, EntityType.GROUP, ir.source_ref):
            # A resumed run finds the group the earlier attempt created. The
            # mapping and the group are written in the same transaction, so
            # either both survived or neither did.
            ctx.summary.record_skipped(EntityType.GROUP)
            continue
        await load_group(ctx, ir)


async def load_group(ctx: PhaseContext, ir: IRGroup) -> UserGroup | None:
    """Create one group from *ir* and put its imported members in it.

    Returns ``None`` when the group could not be created, which leaves its
    project grants unimported and reported rather than ending the run.

    A name collision is settled before the insert, twice: ``_unique_group_name``
    picks a free one, and ``UserGroupService.create`` checks again and raises
    :class:`ConflictError` rather than letting ``uq_user_groups_name_ci`` reject
    the row. That matters because the index is the only backstop left, and an
    ``IntegrityError`` from it cannot be handled here — it poisons the session,
    so the phase would have to roll back whole rather than skip one group.
    """
    name = await _unique_group_name(ctx, ir)
    try:
        group = await _user_group_service.create(ctx.session, name)
    except ConflictError:
        # Only reachable if something claimed the name between the two checks.
        # Reported and passed over: retrying under yet another name is the loop
        # _unique_group_name just ran, and it would race the same way.
        ctx.warn("Group name was taken while it was being imported; group skipped", group=ir.name, name=name)
        return None

    await ctx.id_map.put(ctx.session, EntityType.GROUP, ir.source_ref, "user_groups", group.id)
    ctx.summary.record_created(EntityType.GROUP)

    for member_ref in ir.member_refs:
        user_id = await ctx.id_map.get(ctx.session, EntityType.USER, member_ref)
        if user_id is None:
            ctx.warn("Group member was not imported; left out of the group", group=name, source_ref=member_ref)
            continue
        await _user_group_service.add_user(ctx.session, group.id, user_id)

    ctx.tick()
    return group


def _report_account(ctx: PhaseContext, ir: IRUser, login: str) -> None:
    """List the accounts an administrator should look at after the import.

    Administrators come first: the source's administrators only become
    Specivo administrators when the operator asked for it with
    ``--import-admins``, because the import source decides who they are, and
    a bundle can be written by anyone.
    """
    if ir.is_admin:
        if ctx.options.import_admins:
            ctx.summary.add_note(NOTE_ADMINS_GRANTED, login)
        else:
            ctx.summary.add_note(NOTE_ADMINS_NOT_GRANTED, f"{login} (re-run with --import-admins to keep the rights)")
    if ir.external_auth:
        ctx.summary.add_note(NOTE_EXTERNAL_AUTH, login)
    if ir.status != "active":
        ctx.summary.add_note(NOTE_NOT_ACTIVE, f"{login} ({ir.status})")


def _imported_password(ctx: PhaseContext, ir: IRUser, login: str) -> str | None:
    """Return the stored value that keeps the account's source password, or ``None``.

    ``None`` means the account takes the reset path: passwords were not asked
    for, it has no credential, it is an administrator, or the credential could
    not be converted (reported as a warning, without any of its contents).
    """
    if not ctx.options.import_passwords:
        return None
    if ir.is_admin:
        # An administrator's account is the one most worth taking over, and the
        # source system's hash is weaker than ours. Never carried over.
        ctx.summary.add_note(NOTE_ADMIN_PASSWORD_RESET, login)
        return None
    credential = ir.credential
    if credential is None:
        return None

    # Checked up front by check_credential_import for the algorithms the
    # adapter declares; checked again for whatever it actually emitted.
    _require_enabled(credential.algorithm)
    hasher = get_password_hasher_registry().get(credential.algorithm)
    assert hasher is not None  # noqa: S101
    try:
        return hasher.from_source(credential.fields)
    except CredentialImportError as exc:
        ctx.warn("Password could not be carried over; the account will set a new one", login=login, reason=str(exc))
    except Exception:  # a plugin hasher's bug must not end the import
        logger.exception("Password hasher %r failed on an imported account", credential.algorithm)
        ctx.warn(
            "Password could not be carried over; the account will set a new one",
            login=login,
            reason=f"{credential.algorithm} hasher failed",
        )
    return None


def _unusable_password() -> str:
    """Return a bcrypt hash of a random secret nobody holds.

    A null hash would be indistinguishable from an account still being set up,
    so a real hash of an unknown value is used: the account exists and is
    locked out of password login until it is reset.
    """
    return hash_password(secrets.token_urlsafe(32))


def _supported_language(language: str | None) -> str:
    """Return *language* if this instance ships it, else the instance default."""
    settings = get_settings()
    if language and language in settings.available_languages:
        return language
    return settings.default_language


def _import_account_email(login: str) -> str:
    """The placeholder address an import account is created with, which also marks it as one."""
    return f"{login}@{_PLACEHOLDER_EMAIL_DOMAIN}"


def _is_import_account(user: User) -> bool:
    """Whether *user* is an account an import created for itself, and so may be reused."""
    return bool(user.is_service_account) and (user.email or "").lower() == _import_account_email(user.login).lower()


async def _import_account_login(session: AsyncSession, wanted: str) -> tuple[str, User | None]:
    """Return the login to use for the import account, and the account if it already exists.

    *wanted* when it is free or already an import account; otherwise the first
    of ``<wanted>-2``, ``<wanted>-3``, ... that is.
    """
    for attempt in range(1, 1000):
        login = wanted if attempt == 1 else f"{wanted}-{attempt}"
        found = await _find_user_by_login(session, login)
        if found is not None:
            if _is_import_account(found):
                return login, found
            continue
        if not await _exists(session, User.login, login):
            return login, None
    raise PhaseFailedError(f"No free login for the import account starting with {wanted!r}")


async def _find_user_by_login(session: AsyncSession, login: str) -> User | None:
    stmt = select(User).where(func.lower(User.login) == login.lower(), real_users_clause()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _exists(session: AsyncSession, column: Any, value: str) -> bool:
    stmt = select(User.id).where(func.lower(column) == value.lower()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


def normalise_login(raw: str) -> str:
    """*raw* in the login alphabet: NFKC, lowercase, anything but ``a-z0-9_-`` turned into ``-``."""
    import unicodedata

    folded = unicodedata.normalize("NFKC", raw).lower()
    cleaned = _LOGIN_DISALLOWED.sub("-", folded)
    return _REPEATED_DASH.sub("-", cleaned).strip("-")


async def _unique_login(ctx: PhaseContext, ir: IRUser) -> str:
    """Return a login that fits the column and does not collide.

    The source login is kept wherever possible — people recognise their own —
    but it must follow the rule every other account follows (lowercase
    letters, digits, ``_`` and ``-``): otherwise a bundle could create
    ``аlex`` with a Cyrillic ``а`` beside the real ``alex``. It is normalised
    to that rule, replaced when nothing usable is left, and suffixed on a
    clash; each change is reported.
    """
    raw = (ir.login or "").strip()
    base = normalise_login(raw)[:_MAX_LOGIN].strip("-")
    if len(base) < _MIN_LOGIN:
        base = normalise_login(f"user-{ir.source_ref}")[:_MAX_LOGIN]
        ctx.warn("Source account has no usable login; one was generated", source_ref=ir.source_ref, login=base)
    elif base != raw:
        ctx.warn("Login changed to the allowed characters", wanted=raw, login=base)

    candidate = base
    suffix = 2
    while await _exists(ctx.session, User.login, candidate):
        tail = f"-{suffix}"
        candidate = f"{base[: _MAX_LOGIN - len(tail)]}{tail}"
        suffix += 1

    if candidate != base:
        ctx.warn("Login already taken; imported under a suffixed login", wanted=base, login=candidate)
    return candidate


async def _group_name_taken(session: AsyncSession, name: str) -> bool:
    stmt = select(UserGroup.id).where(func.lower(UserGroup.name) == name.lower()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def _unique_group_name(ctx: PhaseContext, ir: IRGroup) -> str:
    """Return a group name that fits the column and is not already taken.

    ``user_groups`` is unique on the lowercased name and the source's may not be, so two
    source groups differing only in case, and a source group whose name matches
    one this instance already has, both land on the same row otherwise.

    A taken name is suffixed rather than reused. Adding the source group's
    members and grants to whichever group already holds the name would hand the
    people already in it access nobody asked to give them, which is the one
    outcome an import must not produce quietly.
    """
    base = (ir.name or "").strip()[:_MAX_GROUP_NAME]
    if not base:
        base = f"group-{ir.source_ref}"
        ctx.warn("Source group has no name; one was generated", source_ref=ir.source_ref, name=base)

    candidate = base
    suffix = 2
    while await _group_name_taken(ctx.session, candidate):
        tail = f"-{suffix}"
        candidate = f"{base[: _MAX_GROUP_NAME - len(tail)]}{tail}"
        suffix += 1

    if candidate != base:
        ctx.warn("Group name already taken; imported under a suffixed name", wanted=base, name=candidate)
    return candidate


async def _unique_email(ctx: PhaseContext, ir: IRUser, login: str) -> tuple[str, bool]:
    """Return an address for the account and whether it had to be invented.

    Specivo requires an address and a source does not always have one. A
    placeholder under the reserved ``.invalid`` domain keeps the account
    importable while guaranteeing no mail is ever sent to a real inbox.
    """
    synthesised = False
    raw = (ir.email or "").strip()
    # The stored form (domain in A-labels); a domain that cannot be encoded is kept as the source wrote it.
    base = (stored_email(raw) or raw)[:_MAX_EMAIL] if raw else ""
    if not base:
        base = f"{login}@{_PLACEHOLDER_EMAIL_DOMAIN}"
        synthesised = True

    candidate = base
    suffix = 2
    while await _exists(ctx.session, User.email, candidate):
        local, _, domain = base.partition("@")
        candidate = f"{local}+{suffix}@{domain}"[:_MAX_EMAIL]
        suffix += 1

    if candidate != base:
        ctx.warn("Email already taken; imported under a suffixed address", wanted=base, email=candidate)
    return candidate, synthesised
