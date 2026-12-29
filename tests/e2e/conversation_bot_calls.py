"""What a bot service and the workers do, for browser tests that start from the pages of an administrator."""

from __future__ import annotations

import os
import subprocess
import textwrap
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

DANA = {"external_user_id": "501", "display_name": "Dana Wong", "username": "dana"}
SAM = {"external_user_id": "777", "display_name": "Sam Lee"}


def in_worker(body: str) -> None:
    """Run *body* (statements that use ``session``) with the server's database, as a worker would, and commit."""
    script = textwrap.dedent(
        """
        import asyncio
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from specivo.conversations import api as conversations
        from specivo.core.config import get_settings
        from specivo.services import conversation_erasure

        async def main():
            engine = create_async_engine(get_settings().database_url)
            try:
                async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                    BODY
                    await session.commit()
            finally:
                await engine.dispose()

        asyncio.run(main())
        """
    ).replace("BODY", body)
    done = subprocess.run(
        ["uv", "run", "python", "-c", script], env={**os.environ}, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


def make_partitions() -> None:
    in_worker("await conversations.ensure_partitions(session)")


def run_erasures() -> None:
    in_worker("await conversation_erasure.run(session)")


class BotCalls:
    """The bot service, with the source id and the API key an administrator copied from the page."""

    def __init__(self, base_url: str, source_id: int, raw_key: str) -> None:
        self.http = httpx.Client(base_url=base_url, timeout=20, headers={"Authorization": f"Bearer {raw_key}"})
        self.source_id = source_id
        self.start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)

    def _chat(self, chat_id: str, tail: str = "") -> str:
        return f"/api/v1/conversation-sources/{self.source_id}/chats/{chat_id}/{tail}"

    def connect(self, code: str, title: str, chat_id: str = "-1002003004") -> dict[str, Any]:
        body = {"title": title, "type": "group", "connect_code": code}
        resp = self.http.put(self._chat(chat_id), json=body)
        assert resp.status_code == 201, resp.text
        return resp.json()

    def says(self, sender: dict[str, str], *texts: str, chat_id: str = "-1002003004") -> None:
        events = [
            {
                "type": "message",
                "external_id": f"{sender['external_user_id']}-{n}",
                "occurred_at": (self.start + timedelta(minutes=n)).isoformat(),
                "sender": sender,
                "text": text,
            }
            for n, text in enumerate(texts)
        ]
        resp = self.http.post(self._chat(chat_id, "events/"), json={"events": events})
        assert resp.status_code == 200, resp.text
        assert {row["result"] for row in resp.json()["results"]} == {"created"}, resp.text
