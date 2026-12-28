"""What administrators see of conversation retention."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class RetentionSettings(BaseModel):
    """Whole months the instance keeps besides the current one; 0 keeps everything."""

    chat_months: int
    email_months: int
    meeting_months: int


class ExpiringMonth(BaseModel):
    kind: str = Field(description="chat, email or meeting")
    month: str = Field(description="YYYY-MM, in UTC")
    action: str = Field(
        description=(
            "drop: the whole month goes; held: a conversation with a legal hold has messages in it, so only those "
            "of the others go, and they are counted here and under conversations; blocked: history rows of another "
            "month point into it, so it stays"
        )
    )
    messages: int


class ExpiringConversation(BaseModel):
    """A conversation that loses messages one by one: it keeps fewer days, or shares a month with a held one."""

    kind: str
    project_key: str | None
    number: int
    messages: int


class RetentionPreview(BaseModel):
    """``GET /admin/conversations/retention/``: the settings, and what the next run deletes."""

    settings: RetentionSettings
    next_run_at: datetime
    months: list[ExpiringMonth]
    conversations: list[ExpiringConversation] = Field(description="The first 500")
    conversation_count: int
    message_count: int = Field(description="Messages that go, in whole months and one by one")
    request_count: int = Field(description="Client requests that go with them")
