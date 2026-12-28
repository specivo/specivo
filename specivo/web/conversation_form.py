"""The forms of a chat's pages: what was posted, as the service takes it, and what a refusal says.

A form that is refused comes back with what was typed and one message per
field (``errors``, by the field's name; "form" for the whole form).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import pydantic

from specivo.conversations.schemas.conversation import ConversationUpdate
from specivo.core.exceptions import AppError, ConflictError
from specivo.core.i18n import gettext as _
from specivo.web.meeting_form import posted_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from specivo.conversations.schemas.conversation import ConversationOut

#: The settings form's own names of the fields the service reports.
_FIELDS = {
    "title": "title",
    "access": "access",
    "status": "status",
    "client_id": "client_id",
    "conversation_retention_days": "days",
}


def text_of(form: Mapping[str, Any], name: str) -> str:
    value = form.get(name)
    return value.strip() if isinstance(value, str) else ""


@dataclass(slots=True)
class SettingsForm:
    """The settings of a chat as text; ``confirmed_days`` repeats ``days`` once the person has seen what expires."""

    title: str = ""
    access: str = ""
    status: str = ""
    client_id: str = ""
    days: str = ""
    lock_version: str = ""
    confirmed_days: str = ""


def settings_of(chat: ConversationOut) -> SettingsForm:
    days = chat.conversation_retention_days
    return SettingsForm(
        title=chat.title or "",
        access=chat.access,
        status=chat.status,
        client_id=str(chat.client.id) if chat.client is not None else "",
        days=str(days) if days is not None else "",
        lock_version=str(chat.lock_version),
    )


def read_settings(form: Mapping[str, Any]) -> SettingsForm:
    return SettingsForm(**{name: text_of(form, name) for name in SettingsForm.__dataclass_fields__})


def settings_update(form: SettingsForm, chat: ConversationOut) -> tuple[ConversationUpdate | None, dict[str, str]]:
    """What the form changes of *chat*, or the errors of its fields. Only what differs is sent."""
    errors: dict[str, str] = {}
    before = settings_of(chat)
    values: dict[str, Any] = {"lock_version": posted_id(form.lock_version)}
    if form.title != before.title:
        values["title"] = form.title
    if form.access != before.access:
        values["access"] = form.access
    if form.status and form.status != before.status:
        values["status"] = form.status
    if form.client_id != before.client_id:
        values["client_id"] = posted_id(form.client_id)
    if form.days != before.days:
        values["conversation_retention_days"] = int(form.days) if form.days.isdecimal() else (form.days or None)
    try:
        return ConversationUpdate(**values), {}
    except pydantic.ValidationError as exc:
        for problem in exc.errors():
            name = _FIELDS.get(str(problem["loc"][0]) if problem["loc"] else "", "form")
            errors[name] = _field_error(name)
        return None, errors


def _field_error(name: str) -> str:
    return {
        "title": _("Give the chat a title of at most 255 characters."),
        "days": _("Give a whole number of days from 1, or leave the field empty."),
    }.get(name, _("Check this value."))


def refusal(exc: AppError) -> dict[str, str]:
    """The service's refusal at the field it names, else on the whole form."""
    if isinstance(exc, ConflictError):
        return {"form": _("Somebody else changed this chat meanwhile. Reload the page and try again.")}
    return {_FIELDS.get(cast("str", exc.field) or "", "form"): exc.message}
