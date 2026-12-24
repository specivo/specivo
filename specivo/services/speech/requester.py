"""Act, in a worker, as whoever asked for a speech job: the person, or the agent with its key.

A job's result is imported long after the request, outside it. The import
must then pass the checks it would have passed in the request: the requester
(an active account), and for a job started through an API key, that key still
active and unexpired, its project limit, and the person the agent worked for
(``acting_principal.require_active_person``). :func:`as_requester` restores
that principal and limit for a block, or yields None when the requester can no
longer act; the result then waits for someone to import it by hand. A job sent
through a key whose key is gone acts for nobody: ``submitted_via_key`` is fixed
at the submit, so a deleted key never falls back to the account's own rights.
A service account signed in without a key must still work for the recorded
person, who must be active.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services import acting_principal, api_key_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.speech_job import SpeechJob


def _usable_key(key: ApiKey | None, user_id: int) -> bool:
    if key is None or not key.is_active or key.user_id != user_id:
        return False
    return key.expires_at is None or key.expires_at > utcnow()


@asynccontextmanager
async def as_requester(session: AsyncSession, job: SpeechJob) -> AsyncIterator[User | None]:
    """Run a block as the job's requester (see the module docstring); yields the user, or None."""
    user = await session.get(User, job.created_by_id) if job.created_by_id else None
    if user is None or user.status != "active":
        yield None
        return
    if not job.submitted_via_key:
        principal = acting_principal.account_principal(user)
        if principal is not None and not await _account_may_act(session, user, principal, job):
            yield None
            return
        with acting_principal.as_account(user):
            yield user
        return
    # Through a key: a key deleted since (its id cleared) acts for nobody, never with the account's own rights.
    key = await session.get(ApiKey, job.created_via_api_key_id) if job.created_via_api_key_id else None
    if key is None or not _usable_key(key, user.id):
        yield None
        return
    tokens = acting_principal.start_context()
    scope_token = api_key_scope.start_scope_context()
    try:
        allowed = await _restore(session, user, key, job)
        yield user if allowed else None
    finally:
        api_key_scope.end_scope_context(scope_token)
        acting_principal.end_context(tokens)


async def _account_may_act(
    session: AsyncSession, user: User, principal: acting_principal.ActingPrincipal, job: SpeechJob
) -> bool:
    """A service account signed in without a key: still working for the recorded person, who is active."""
    if principal.on_behalf_of_id != job.created_on_behalf_of_id:
        return False
    try:
        await acting_principal.require_active_person(session, user, principal)
    except AppError:
        return False
    return True


async def _restore(session: AsyncSession, user: User, key: ApiKey, job: SpeechJob) -> bool:
    """Make the job's key principal and project limit current; whether it may still act for the recorded person."""
    principal = acting_principal.activate(user, key, job.created_agent_session_id)
    try:
        await acting_principal.require_active_person(session, user, principal)
    except AppError:
        return False
    if principal.on_behalf_of_id != job.created_on_behalf_of_id:
        return False  # the agent works for someone else now: not on the recorded person's behalf
    await api_key_scope.activate_api_key_scope(session, key)
    return True
