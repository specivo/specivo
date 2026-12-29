"""A bot of a chat app for browser tests: it connects a chat and sends messages over the same REST routes."""

from __future__ import annotations

import os
import subprocess
import textwrap
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from playwright.sync_api import Page

from tests.e2e.e2e_helpers import db_value

#: The id an export file gives the chat, and the one bots see.
FILE_ID = 2003004005
CHAT_ID = f"-100{FILE_ID}"
DANA = {"external_user_id": "501", "display_name": "Dana Wong", "username": "dana"}
ALEX = {"external_user_id": "700", "display_name": "Alex Rivera"}


def _partitions() -> None:
    """The partitions of the months, which the workers make at start (none runs here)."""
    script = textwrap.dedent(
        """
        import asyncio
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from specivo.conversations import api as conversations
        from specivo.core.config import get_settings

        async def main():
            engine = create_async_engine(get_settings().database_url)
            try:
                async with async_sessionmaker(engine)() as session:
                    await conversations.ensure_partitions(session)
                    await session.commit()
            finally:
                await engine.dispose()

        asyncio.run(main())
        """
    )
    done = subprocess.run(
        ["uv", "run", "python", "-c", script], env={**os.environ}, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


def _notice(api: httpx.Client) -> None:
    """The recording notice an administrator writes, older than the messages of the tests."""
    text = "This chat is recorded for ACME. Questions: support@example.com"
    _ok(api.post("/api/v1/admin/conversations/notice-texts/", json={"language": "en", "text": text}))
    db_value("UPDATE conv.notice_texts SET created_at = now() - interval '30 days' RETURNING id")


def _ok(resp: httpx.Response) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


class ChatBot:
    """A service account with a source, in one project."""

    def __init__(self, api: httpx.Client, project_key: str, name: str = "ACME helper") -> None:
        _partitions()
        _notice(api)
        self.key = project_key
        login = f"bot-{project_key.lower()}"
        role = _ok(
            api.post(
                "/api/v1/admin/roles/",
                json={"name": f"Bot {project_key}", "permissions": ["ingest_conversations"]},
            )
        )
        user = _ok(
            api.post(
                "/api/v1/admin/users/",
                json={
                    "login": login,
                    "email": f"{login}@example.com",
                    "display_name": name,
                    "is_service_account": True,
                },
            )
        )
        _ok(
            api.post(f"/api/v1/projects/{project_key}/members/", json={"user_id": user["id"], "role_ids": [role["id"]]})
        )
        key = _ok(api.post(f"/api/v1/admin/users/{user['id']}/api-keys/", json={"name": "bot"}))
        body = {"kind": "telegram", "name": f"{name} {project_key}", "service_account_id": user["id"]}
        self.source = _ok(api.post("/api/v1/conversation-sources/", json=body))
        bearer = {"Authorization": f"Bearer {key['raw_key']}"}
        self.http = httpx.Client(base_url=api.base_url, timeout=20, headers=bearer)
        self.start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)

    def connect(self, code: str, title: str, chat_id: str = CHAT_ID) -> dict:
        body = {"title": title, "type": "group", "connect_code": code}
        chat = _ok(self.http.put(self._url(chat_id), json=body))
        # As a bot does: nothing is recorded before the people in the chat were told.
        notice = _ok(self.http.get(f"/api/v1/conversation-sources/{self.source['id']}/notice/", params={"lang": "en"}))
        posted = {"type": "notice", "external_id": "n1", "language": notice["language"], "version": notice["version"]}
        at = (self.start - timedelta(days=2)).isoformat()
        self.send({**posted, "occurred_at": at, "pinned": True}, chat_id=chat_id)
        return chat

    def send(self, *events: dict, chat_id: str = CHAT_ID) -> None:
        for at in range(0, len(events), 50):
            _ok(self.http.post(f"{self._url(chat_id)}events/", json={"events": events[at : at + 50]}))

    def says(self, external_id: str, text: str, *, minute: int = 0, sender: dict | None = None, **fields: Any) -> dict:
        return {
            "type": "message",
            "external_id": external_id,
            "occurred_at": (self.start + timedelta(minutes=minute)).isoformat(),
            "sender": sender or DANA,
            "text": text,
            **fields,
        }

    def links(self, page: Page, account: str) -> None:
        """The person signed in on *page* links their account of the chat app, so what it writes is staff's."""
        ask = """async () => {
            const made = await window.spFetch('/api/v1/users/me/chat-accounts/', {method: 'POST'});
            return (await made.json()).code;
        }"""
        body = {"external_user_id": account, "link_code": page.evaluate(ask)}
        _ok(self.http.post(f"/api/v1/conversation-sources/{self.source['id']}/links/", json=body))

    def brings(self, api: httpx.Client, key: str, *texts: str, minute: int = 140) -> None:
        """Somebody imports an export file with messages of Dana that the bot never sent."""
        at = int((self.start + timedelta(minutes=minute)).timestamp())
        dana = {"from": DANA["display_name"], "from_id": f"user{DANA['external_user_id']}"}
        messages = [
            {"id": 9000 + n, "type": "message", "date_unixtime": str(at + n), "text": text, **dana}
            for n, text in enumerate(texts)
        ]
        file = {"name": "Harbour", "type": "private_supergroup", "id": FILE_ID, "messages": messages}
        done = _ok(api.post(f"/api/v1/projects/{key}/conversations/chat/1/history/", json=file))
        assert (done["state"], done["counts"]) == ("done", {"stored": len(texts)}), done

    def _url(self, chat_id: str) -> str:
        return f"/api/v1/conversation-sources/{self.source['id']}/chats/{chat_id}/"


def connected(api: httpx.Client, key: str, title: str, **code: Any) -> ChatBot:
    """A bot with one chat of the project connected."""
    bot = ChatBot(api, key)
    made = _ok(api.post(f"/api/v1/projects/{key}/conversations/connect-codes/", json=code))
    bot.connect(made["code"], title)
    return bot
