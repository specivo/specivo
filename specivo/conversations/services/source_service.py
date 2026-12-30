"""Sources: create, list, change and pause (administrators; the caller has checked that).

A source belongs to one service account, the only one that may send for it.
Audited as ``conversation_source_created``, ``_updated`` and ``_paused``
with ids and field names, never the source's name.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.models.source import SOURCE_PAUSED, Source
from specivo.conversations.policy import EVENT_SOURCE_CREATED, EVENT_SOURCE_PAUSED, EVENT_SOURCE_UPDATED
from specivo.conversations.schemas.source import SourceCreate, SourceOut, SourceSettings, SourceUpdate
from specivo.core.exceptions import ConflictError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

_FIELDS = ("name", "service_account_id", "status")


def settings_of(source: Source) -> SourceSettings:
    """The source's settings, with the defaults of those it does not name."""
    return SourceSettings.model_validate(source.settings)


class SourceService:
    """See the module docstring."""

    async def list_all(self, session: AsyncSession, offset: int, limit: int) -> tuple[list[Source], int]:
        total = int(await session.scalar(select(func.count()).select_from(Source)) or 0)
        rows = await session.scalars(select(Source).order_by(Source.id).offset(offset).limit(limit))
        return list(rows), total

    async def get(self, session: AsyncSession, source_id: int) -> Source:
        source = await session.get(Source, source_id)
        if source is None:
            raise NotFoundError(_("Source not found"))
        return source

    async def to_out(self, session: AsyncSession, sources: Sequence[Source], reader: User) -> list[SourceOut]:
        accounts = {s.service_account_id for s in sources if s.service_account_id is not None}
        people = await ports.people().people_out(session, reader, accounts)
        return [
            SourceOut(
                id=s.id,
                kind=s.kind,
                name=s.name,
                status=s.status,
                settings=settings_of(s),
                service_account_id=s.service_account_id,
                service_account=people.get(s.service_account_id) if s.service_account_id is not None else None,
                lock_version=s.lock_version,
                created_at=s.created_at,
                updated_at=s.updated_at,
            )
            for s in sources
        ]

    async def create(self, session: AsyncSession, data: SourceCreate, actor: User) -> Source:
        await self._usable_account(session, data.service_account_id, actor)
        actor = await access.recheck_instance_admin(session, actor)
        source = Source(
            kind=data.kind,
            name=data.name,
            settings=data.settings.model_dump(),
            service_account_id=data.service_account_id,
            created_by_id=actor.id,
        )
        session.add(source)
        await session.flush()
        await self._audit(session, source, actor, EVENT_SOURCE_CREATED)
        return source

    async def update(self, session: AsyncSession, source_id: int, data: SourceUpdate, actor: User) -> Source:
        """Change only what *data* names; 409 when it names an older version. A paused source takes only deletions."""
        if data.service_account_id is not None:
            await self._usable_account(session, data.service_account_id, actor)
        source, actor = await self._locked(session, source_id, actor)
        if source.lock_version != data.lock_version:
            raise ConflictError(_("The source was changed by someone else; reload it and try again"))
        wanted: dict[str, Any] = {name: getattr(data, name) for name in _FIELDS if name in data.model_fields_set}
        if data.settings is not None:
            sent = data.settings.model_dump(exclude_unset=True)
            wanted["settings"] = {**settings_of(source).model_dump(), **sent}
        changed = [name for name, value in wanted.items() if getattr(source, name) != value]
        if not changed:
            return source
        for name in changed:
            setattr(source, name, wanted[name])
        await session.flush()
        await session.refresh(source)
        paused = "status" in changed and source.status == SOURCE_PAUSED
        event = EVENT_SOURCE_PAUSED if paused else EVENT_SOURCE_UPDATED
        await self._audit(session, source, actor, event, changed=changed)
        return source

    async def lock_with_account(self, session: AsyncSession, source_id: int, actor: User) -> Source:
        """The source, for making its account a key: it keeps that account until the transaction ends.

        *actor* is asked again under the lock whether they still administer the instance.
        """
        account_id = (await self.get(session, source_id)).service_account_id
        # Users before the source, as everywhere: a delete of the account takes them in this order too.
        await ports.people().lock_users(session, {actor.id} | ({account_id} if account_id is not None else set()))
        source, _actor = await self._locked(session, source_id, actor)
        if source.service_account_id != account_id:
            raise ConflictError(_("The source was changed by someone else; reload it and try again"))
        return source

    async def _locked(self, session: AsyncSession, source_id: int, actor: User) -> tuple[Source, User]:
        """The source under its row lock, and *actor* as an administrator still.

        Waits for the calls being stored for it, which hold it shared: a pause is final once this returns.
        """
        source = await session.scalar(
            select(Source)
            .where(Source.id == source_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if source is None:
            raise NotFoundError(_("Source not found"))
        return source, await access.recheck_instance_admin(session, actor)

    async def _usable_account(self, session: AsyncSession, user_id: int, actor: User) -> None:
        """422 unless *user_id* can be a bot's account; it and *actor* stay until the transaction ends."""
        await ports.people().lock_users(session, {user_id, actor.id})
        if not await ports.people().may_be_bot(session, user_id):
            raise ValidationError(
                _("Choose an active service account that is not an administrator"), field="service_account_id"
            )

    async def _audit(self, session: AsyncSession, source: Source, actor: User, event: str, **details: Any) -> None:
        state = {
            "kind": source.kind,
            "status": source.status,
            "service_account_id": source.service_account_id,
            "settings": settings_of(source).model_dump(),
        }
        await ports.journal().audit_source(session, source.id, actor, event, {**state, **details})
