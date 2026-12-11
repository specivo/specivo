"""Opening a project to everyone needs a person signed in: an API key cannot do it.

Three switches widen access for everybody at once:

- making a private project public (``PATCH /projects/{key}/`` with
  ``is_public: true``): every signed-in account then holds its Non member
  role there;
- adding to what anonymous visitors may read in a project
  (``PATCH /admin/projects/{key}/anonymous-permissions/``);
- turning the instance-wide anonymous access switch on
  (``PATCH /admin/settings/anonymous-access/``).

An administrator agent could otherwise open a private project to everyone
with its key while its person is an administrator, and keep reading it after
the person is demoted (its admin rights are then held back, but the project
stays open). So through an API key (REST or MCP; a person's own key included)
each of them is 403 ``api_key_not_allowed``, before anything changes. Taking
access away (making a project private, removing anonymous permissions, turning
the switch off) stays key-accessible, so incident automation keeps working.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError
from specivo.services import acting_principal

if TYPE_CHECKING:
    from collections.abc import Iterable

    from specivo.models.user import User

CODE = "api_key_not_allowed"


def refuse_key_widening_access(actor: User | None, *, widening: bool) -> None:
    """Raise 403 ``api_key_not_allowed`` when *actor* widens access for everyone through an API key."""
    if not widening or actor is None or not acting_principal.through_key(actor.id):
        return
    raise AppError(
        code=CODE,
        message="An API key cannot open access to everyone; sign in to make this change",
        status_code=403,
    )


def adds_permissions(old: Iterable[str] | None, new: Iterable[str]) -> bool:
    """Whether *new* holds a permission *old* does not."""
    return bool(set(new) - set(old or ()))
