"""Why an occurrence of a recurring pattern was skipped, as text for people and for agents.

A skip a person or agent saved has no ``reason``. One the generator recorded
because the person a pattern's agent works for was refused carries the refusal
code (``on_behalf_of_not_permitted`` or ``on_behalf_of_inactive``) and, for
``on_behalf_of_not_permitted``, the permission the person lacks
(``add_issues`` or ``set_issues_private``; NULL on rows older than that column
whose cause is unknown). See :mod:`specivo.services.recurring_generation`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.core.i18n import LazyString
from specivo.core.i18n import gettext_lazy as _l
from specivo.services.acting_principal import CODE_INACTIVE, CODE_NOT_PERMITTED

if TYPE_CHECKING:
    from specivo.models.recurrence_exception import RecurrenceException

_SAVED = _l("Skipped by a person or agent")
_UNKNOWN = _l("Skipped by the generator")

#: (reason, missing permission) -> the text the web occurrence list shows.
_LABELS: dict[tuple[str, str | None], LazyString] = {
    (CODE_INACTIVE, None): _l("The person the agent works for is not active"),
    (CODE_NOT_PERMITTED, "add_issues"): _l("The person the agent works for may not add issues"),
    (CODE_NOT_PERMITTED, "set_issues_private"): _l("The person the agent works for may not make issues private"),
    (CODE_NOT_PERMITTED, None): _l("The person the agent works for lacks a permission"),
}


def skip_reason_label(skip: RecurrenceException) -> LazyString:
    """The translatable text saying why *skip* was skipped (rendered in the active locale)."""
    if skip.reason is None:
        return _SAVED
    return _LABELS.get((skip.reason, skip.missing_permission), _UNKNOWN)


def skip_reason_text(skip: RecurrenceException) -> str:
    """The reason of *skip* for an agent: the refusal code and the missing permission, or ``saved``."""
    if skip.reason is None:
        return "saved"
    if skip.missing_permission is None:
        return skip.reason
    return f"{skip.reason}, missing {skip.missing_permission}"
