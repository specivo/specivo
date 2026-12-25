"""Helpers for the HTTP mail source tests: create a source and post raw mail to it."""

from __future__ import annotations

from collections.abc import Sequence

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.inbound_mail.sources.admin import MailSourceService, MintedSource
from specivo.services.inbound_mail.sources.http import inbound_path


async def http_source(db: AsyncSession, name: str = "Postfix pipe") -> MintedSource:
    """A committed active HTTP source, with its token and secret."""
    minted = await MailSourceService().create_http(db, name=name, actor=None)
    await db.commit()
    return minted


async def post_mail(
    client: AsyncClient,
    token: str,
    raw: bytes,
    secret: str | None,
    *,
    envelope_from: str | None = None,
    envelope_to: Sequence[str] = (),
    bare: bool = False,
    authorization: str | None = None,
) -> Response:
    """POST *raw* to the source *token* with the bearer *secret* (``None``: no ``Authorization``)."""
    headers: list[tuple[str, str]] = [("Content-Type", "message/rfc822")]
    if authorization is not None:
        headers.append(("Authorization", authorization))
    elif secret is not None:
        headers.append(("Authorization", f"Bearer {secret}"))
    if envelope_from is not None:
        headers.append(("X-Specivo-Envelope-From", envelope_from))
    headers.extend(("X-Specivo-Envelope-To", value) for value in envelope_to)
    path = inbound_path(token)
    return await client.post(path.rstrip("/") if bare else path, content=raw, headers=headers)
