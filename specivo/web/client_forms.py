"""The forms of the clients pages: what was typed, as the service takes it, and what a refusal says."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pydantic

from specivo.core.i18n import gettext as _
from specivo.models.client import NAME_MAX
from specivo.schemas.client import MAX_PROJECTS, ClientCreate, ClientProjectsReplace, ClientUpdate
from specivo.web.meeting_form import posted_id
from specivo.web.page_answers import field_errors, text_of, texts_of

if TYPE_CHECKING:
    from starlette.datastructures import FormData

    from specivo.core.exceptions import AppError
    from specivo.schemas.client import ClientOut


def _messages() -> dict[str, str]:
    return {
        "name": _("Give the client a name of at most %(count)s characters, on one line") % {"count": NAME_MAX},
        "notes": _("The notes are too long"),
        "projects": _("Link the client to 1 to %(count)s projects") % {"count": MAX_PROJECTS},
        "home_project": _("Choose the home project"),
    }


@dataclass(slots=True)
class ClientForm:
    """A client as typed. ``projects`` and ``dedicated`` are project keys, ``home_project`` is one of them."""

    name: str = ""
    notes: str = ""
    projects: list[str] = field(default_factory=list)
    dedicated: list[str] = field(default_factory=list)
    home_project: str = ""
    lock_version: str = ""
    errors: dict[str, str] = field(default_factory=dict)

    def refuse(self, exc: AppError) -> None:
        """The service's refusal at the field it names, else on the whole form."""
        self.errors[exc.field if exc.field in _messages() else "form"] = exc.message

    def _links(self) -> list[dict[str, Any]]:
        return [{"key": key, "dedicated": key in self.dedicated} for key in self.projects]

    def _parsed[M: pydantic.BaseModel](self, model: type[M], values: dict[str, Any]) -> M | None:
        try:
            return model.model_validate(values)
        except pydantic.ValidationError as exc:
            self.errors.update(field_errors(exc, _messages(), _("Check this form")))
            return None

    def new_client(self) -> ClientCreate | None:
        values = {"name": self.name, "notes": self.notes, "projects": self._links()}
        return self._parsed(ClientCreate, {**values, "home_project": self.home_project or None})

    def details(self) -> ClientUpdate | None:
        values = {"lock_version": posted_id(self.lock_version), "name": self.name, "notes": self.notes}
        return self._parsed(ClientUpdate, values)

    def links(self) -> ClientProjectsReplace | None:
        values = {"lock_version": posted_id(self.lock_version), "projects": self._links()}
        return self._parsed(ClientProjectsReplace, values)


def posted(data: FormData) -> ClientForm:
    return ClientForm(
        name=text_of(data, "name", 1000),
        notes=text_of(data, "notes", 50_000),
        projects=texts_of(data, "projects"),
        dedicated=texts_of(data, "dedicated"),
        home_project=text_of(data, "home_project", 200),
        lock_version=text_of(data, "lock_version", 20),
    )


def form_of(client: ClientOut) -> ClientForm:
    return ClientForm(
        name=client.name,
        notes=client.notes or "",
        projects=[project.key for project in client.projects],
        dedicated=[project.key for project in client.projects if project.dedicated],
        home_project=client.home_project or "",
        lock_version=str(client.lock_version),
    )


def rows_of(form: ClientForm, names: dict[str, str]) -> list[dict[str, Any]]:
    """The picked projects as the list shows them; *names* holds only what the reader may see."""
    return [
        {
            "id": key,
            "name": names.get(key.strip().upper(), key),
            "note": key,
            "checked": key in form.dedicated,
            "chosen": key == form.home_project,
        }
        for key in form.projects
    ]
