"""The pages of chats as a browser asks for them, on top of the request world."""

from __future__ import annotations

import re
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from tests.integration.browser_session import browser_headers
from tests.integration.chat_people_world import CLIENT, STAFF
from tests.integration.ingest_world import message, sent
from tests.integration.meeting_world import World
from tests.integration.request_world import with_staff

SCRIPT = "<script>alert('x')</script> & <b>bold</b>"
VOICE = "Please move the delivery to Friday."
FIRST = "The gate code is 7731 for the night crew."


def pages(world: World, tail: str = "") -> str:
    return f"/projects/{world.project.key}/conversations/{tail}"


async def view(client: AsyncClient, world: World, who: str, tail: str = "", **kwargs: Any) -> Response:
    """A page as *who* sees it, signed in with a session cookie."""
    cookies = {"access_token": _make_access_token(world.user(who), get_settings())}
    return await client.get(pages(world, tail), cookies=cookies, follow_redirects=False, **kwargs)


async def submit(
    client: AsyncClient,
    world: World,
    who: str,
    tail: str,
    *,
    htmx: bool = False,
    session: dict[str, str] | None = None,
    **fields: Any,
) -> Response:
    """A form posted from a real browser session: a new sign-in, or *session* (sign-ins are rate limited)."""
    headers = dict(session or await browser_headers(client, world.user(who).login))
    if htmx:
        headers["HX-Request"] = "true"
    return await client.post(pages(world, tail), data=fields, headers=headers, follow_redirects=False)


async def busy_chat(client: AsyncClient, db: AsyncSession, world: World) -> dict:
    """Chat 1 of ``author``, with one message of every sort; the source."""
    source = await with_staff(client, db, world)
    dana = {"external_user_id": CLIENT, "display_name": "Dana Wong", "username": "dana"}
    staff = {"external_user_id": STAFF, "display_name": "Alex"}
    voice = {"kind": "voice", "duration_ms": 14_000, "size": 48_000, "text": VOICE}
    await sent(
        client,
        world,
        source,
        message("1", FIRST, sender=dana),
        message("2", SCRIPT, minute=1, sender=dana),
        message("3", "Noted, thank you.", minute=2, sender=staff, reply_to_external_id="1"),
        message("4", VOICE, minute=3, sender=dana, text_origin="transcription", attachments=[voice]),
        message("5", "The quote", minute=4, sender=dana, attachments=[{"kind": "document", "filename": "quote.pdf"}]),
        message("6", "About the quote", minute=5, sender=staff, thread={"external_id": "t1"}),
        message("7", "Yes, about it", minute=6, sender=dana, thread={"external_id": "t1"}),
        message("8", "Gone soon", minute=7, sender=dana),
        message("9", "Answers something older", minute=60 * 24, sender=dana, reply_to_external_id="0"),
    )
    await sent(client, world, source, message("5", "The new quote", minute=4, sender=dana, version=1))
    await sent(client, world, source, {"type": "delete", "external_id": "8"})
    return source


def items(html: str, testid: str) -> list[str]:
    """The text after each element with this test id, up to the next tag: enough to compare plain labels."""
    return [m.strip() for m in re.findall(rf'data-testid="{testid}"[^>]*>([^<]*)', html)]


def item(html: str, number: int) -> str:
    """The list item of message *number*."""
    found = re.search(rf'<li id="p{number}".*?\n</li>', html, re.S)
    assert found is not None, f"message {number} is not on the page"
    return found.group(0)


def numbers(html: str) -> list[int]:
    return [int(n) for n in re.findall(r'<li id="p(\d+)"', html)]
