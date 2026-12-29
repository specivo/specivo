"""Why an import of a chat's older history stopped, in a sentence with what to do next.

The job stores a code (``specivo.services.chat_history_import``): the code of
the refusal that ended it, or the name of an unexpected error. Every code it
can store has a sentence here; the rest, such as those names, read as one
general sentence without the code.
"""

from __future__ import annotations

from specivo.core.i18n import gettext as _


def _account_reasons() -> dict[str, str]:
    """Whoever started the import may not go on with it."""
    key = _("The API key that started the import cannot be used any more. Import the file again with a valid key.")
    person = _(
        "The person the agent works for may not change this chat any more. Ask somebody who may to import the file."
    )
    rights = _("Whoever started the import may not change this chat any more. Ask somebody who may to import the file.")
    return {
        "account_missing": _("The account that started the import was deleted. Import the file again."),
        "password_changed": _("The password of whoever started the import was changed. Import the file again."),
        "api_key_invalid": key,
        "api_key_inactive": key,
        "api_key_expired": key,
        "api_keys_not_allowed_for_sso_users": _(
            "API keys are turned off for the account that started the import. Ask an administrator."
        ),
        "on_behalf_of_changed": _(
            "The agent that started the import works for somebody else now. Import the file again."
        ),
        "on_behalf_of_inactive": _(
            "The person the agent works for is not active any more. Ask somebody else to import the file."
        ),
        "on_behalf_of_not_permitted": person,
        "permission_denied": rights,
        "not_found": rights,
    }


def _chat_reasons() -> dict[str, str]:
    """The chat takes no older messages now."""
    return {
        "source_paused": _("The bot is paused. When it is active again, import the file again."),
        "conversation_paused": _("The chat was paused. Set its recording to active, then import the file again."),
        "conversation_archived": _("The chat was archived. Set its recording to active, then import the file again."),
        "notice_required": _(
            "The recording notice is missing in the chat. Let the bot post it, then import the file again."
        ),
        "history_import_unsupported": _("No Telegram bot is connected to the chat any more. Connect one first."),
        "erasure_running": _("A person is being erased from the chat. When that is done, export the chat again."),
    }


def _job_reasons() -> dict[str, str]:
    """The job itself could not go on."""
    return {
        "file_missing": _("The file is gone. Import it again."),
        "expired": _("The import took too long. Import the file again: it goes on with what is missing."),
        "interrupted": _(
            "The import was interrupted too often. Import the file again: it goes on with what is missing."
        ),
        "transcript_busy": _("The server was busy with other large files. Import the file again later."),
    }


def import_reason(code: str) -> str | None:
    """The sentence for *code*, None for one that has none."""
    return {**_account_reasons(), **_chat_reasons(), **_job_reasons()}.get(code)


def import_problem(state: str, code: str | None) -> str:
    """What to say of the import's last error; "" without one."""
    if not code:
        return ""
    if state != "failed":
        return _("The last try failed. Specivo tries again by itself.")
    return import_reason(code) or _(
        "Something went wrong on the server. Import the file again; if it stops again, ask an administrator to look "
        "in the server log."
    )
