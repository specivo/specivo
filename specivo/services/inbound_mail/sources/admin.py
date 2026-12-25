"""MailSourceService: list, create, change, rotate and delete mail sources (administrators).

Creating an HTTP source mints its URL token and bearer secret, shown once;
rotating the secret mints a new one and the old one stops working at once.
An IMAP source keeps its mailbox settings in ``config`` and its password,
encrypted, in ``secret``; the password is never read back. Changing where the
password goes (host, port, TLS mode, user name) needs the password again, so
the stored one is never sent to a server it was not entered for.
Deleting a source keeps its messages (their ``source_id`` is cleared). Every
change is audited (``mail_source_*``) with ids, name and kind only, never the
token or the secret. The routes decide who may call what
(``specivo.api.v1.admin.mail_sources``).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.inbound_mail import MailSource, MailSourceKind
from specivo.models.user import User
from specivo.services.inbound_mail.sources.http import SOURCE_SECRET_PURPOSE
from specivo.services.inbound_mail.sources.imap import (
    IMAP_PASSWORD_PURPOSE,
    ConnectionCheck,
    SourceConfigError,
    check_connection,
    config_of,
)
from specivo.services.inbound_mail.sources.imap_client import ImapConfig
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request

NAME_MAX = 100
PASSWORD_MAX = 1024

_audit = SecurityAuditService()


def clean_name(name: str) -> str:
    """*name* trimmed; ``ValidationError`` when empty or too long."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValidationError(_("Name must not be empty"), field="name")
    if len(cleaned) > NAME_MAX:
        raise ValidationError(_("Name must be at most %(count)d characters") % {"count": NAME_MAX}, field="name")
    return cleaned


def clean_password(password: str) -> str:
    """*password* as given; ``ValidationError`` when empty, too long or with control characters."""
    if not password:
        raise ValidationError(_("Password must not be empty"), field="password")
    if len(password) > PASSWORD_MAX:
        raise ValidationError(
            _("Password must be at most %(count)d characters") % {"count": PASSWORD_MAX}, field="password"
        )
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in password):
        raise ValidationError(_("Password must not contain control characters"), field="password")
    return password


@dataclass(frozen=True)
class MintedSource:
    """A source with the credentials that are shown once: its URL token and secret."""

    source: MailSource
    token: str
    secret: str


def _sends_password_elsewhere(source: MailSource, config: ImapConfig) -> bool:
    try:
        return config.needs_password_again(config_of(source))
    except SourceConfigError:
        return True


class MailSourceService:
    """Stateless service for mail sources."""

    async def list_all(self, session: AsyncSession) -> list[MailSource]:
        """Every source, oldest first."""
        return list((await session.execute(select(MailSource).order_by(MailSource.id))).scalars().all())

    async def get(self, session: AsyncSession, source_id: int) -> MailSource:
        """Source *source_id*, else ``NotFoundError``."""
        source = await session.get(MailSource, source_id)
        if source is None:
            raise NotFoundError(_("Mail source not found"))
        return source

    async def find_by_name(self, session: AsyncSession, name: str) -> list[MailSource]:
        """The sources named *name* (names are not unique)."""
        stmt = select(MailSource).where(MailSource.name == name.strip()).order_by(MailSource.id)
        return list((await session.execute(stmt)).scalars().all())

    async def create_http(
        self, session: AsyncSession, *, name: str, actor: User | None, request: Request | None = None
    ) -> MintedSource:
        """Create an active HTTP source; returns it with its token and secret (shown once)."""
        token = secrets.token_urlsafe(32)
        secret = secrets.token_urlsafe(32)
        source = MailSource(
            name=clean_name(name),
            kind=MailSourceKind.HTTP.value,
            is_active=True,
            token=token,
            secret=secret_box.encrypt(secret, SOURCE_SECRET_PURPOSE),
            config={},
            state={},
            created_by_id=actor.id if actor is not None else None,
        )
        session.add(source)
        await session.flush()
        await session.refresh(source)  # the server-set timestamps
        await self._audit(session, AuditEvent.MAIL_SOURCE_CREATED, source, actor, request)
        return MintedSource(source=source, token=token, secret=secret)

    async def create_imap(
        self,
        session: AsyncSession,
        *,
        name: str,
        config: ImapConfig,
        password: str,
        actor: User | None,
        request: Request | None = None,
    ) -> MailSource:
        """Create an active IMAP source polling *config*'s mailbox with *password*."""
        source = MailSource(
            name=clean_name(name),
            kind=MailSourceKind.IMAP.value,
            is_active=True,
            token=None,
            secret=secret_box.encrypt(clean_password(password), IMAP_PASSWORD_PURPOSE),
            config=config.model_dump(mode="json"),
            state={},
            created_by_id=actor.id if actor is not None else None,
        )
        session.add(source)
        await session.flush()
        await session.refresh(source)
        await self._audit(session, AuditEvent.MAIL_SOURCE_CREATED, source, actor, request)
        return source

    async def update_imap(
        self,
        session: AsyncSession,
        source: MailSource,
        *,
        actor: User | None,
        config: ImapConfig | None = None,
        password: str | None = None,
        request: Request | None = None,
    ) -> None:
        """Change an IMAP *source*'s mailbox settings or password; audited when something changed.

        A new host, port, TLS mode or user name needs *password* too.
        """
        if source.kind != MailSourceKind.IMAP.value:
            raise ValidationError(_("Only an IMAP source has mailbox settings"), field="kind")
        changes: list[str] = []
        if config is not None:
            new = config.model_dump(mode="json")
            if new != source.config:
                if password is None and _sends_password_elsewhere(source, config):
                    raise ValidationError(
                        _("Enter the password again: the host, port, TLS mode or user name changed"),
                        field="password",
                    )
                source.config = new
                changes.append("config")
        if password is not None:
            source.secret = secret_box.encrypt(clean_password(password), IMAP_PASSWORD_PURPOSE)
            changes.append("password")
        if not changes:
            return
        await session.flush()
        await self._audit(session, AuditEvent.MAIL_SOURCE_UPDATED, source, actor, request, {"changes": changes})

    async def check_connection(self, session: AsyncSession, source: MailSource) -> ConnectionCheck:
        """Log in to an IMAP *source*'s mailbox and select its folder, fetching nothing and writing nothing.

        Ends the session's transaction first: the check can take a while.
        """
        if source.kind != MailSourceKind.IMAP.value:
            raise ValidationError(_("Only an IMAP source has a mailbox to test"), field="kind")
        await session.commit()
        return await check_connection(source)

    async def update(
        self,
        session: AsyncSession,
        source: MailSource,
        *,
        actor: User | None,
        name: str | None = None,
        is_active: bool | None = None,
        request: Request | None = None,
    ) -> None:
        """Rename *source* or switch it on or off; audited when something changed."""
        changes: list[str] = []
        if name is not None:
            cleaned = clean_name(name)
            if cleaned != source.name:
                source.name = cleaned
                changes.append("name")
        if is_active is not None and is_active != source.is_active:
            source.is_active = is_active
            changes.append("is_active")
        if not changes:
            return
        await session.flush()
        extra: dict[str, object] = {"changes": changes}
        if "is_active" in changes:
            extra["is_active"] = source.is_active
        await self._audit(session, AuditEvent.MAIL_SOURCE_UPDATED, source, actor, request, extra)

    async def rotate_secret(
        self, session: AsyncSession, source: MailSource, *, actor: User | None, request: Request | None = None
    ) -> str:
        """Mint a new secret for an HTTP *source* and return it (shown once); the old one stops at once."""
        if source.kind != MailSourceKind.HTTP.value:
            raise ValidationError(_("Only an HTTP source has a bearer secret to rotate"), field="kind")
        secret = secrets.token_urlsafe(32)
        source.secret = secret_box.encrypt(secret, SOURCE_SECRET_PURPOSE)
        await session.flush()
        await self._audit(session, AuditEvent.MAIL_SOURCE_SECRET_ROTATED, source, actor, request)
        return secret

    async def delete(
        self, session: AsyncSession, source: MailSource, *, actor: User | None, request: Request | None = None
    ) -> None:
        """Delete *source*; its messages stay, without a source."""
        await self._audit(session, AuditEvent.MAIL_SOURCE_DELETED, source, actor, request)
        await session.execute(delete(MailSource).where(MailSource.id == source.id))
        await session.flush()

    @staticmethod
    async def _audit(
        session: AsyncSession,
        event: AuditEvent,
        source: MailSource,
        actor: User | None,
        request: Request | None,
        extra: dict[str, object] | None = None,
    ) -> None:
        details: dict[str, object] = {"source_id": source.id, "name": source.name, "kind": source.kind}
        if extra:
            details.update(extra)
        await _audit.log_event(
            session,
            event,
            user_id=actor.id if actor is not None else None,
            resource_type="mail_source",
            resource_id=source.id,
            details=details,
            request=request,
        )
