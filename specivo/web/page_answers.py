"""One request of a page with forms: who asks, the database session, and how the page answers.

The administration of conversations and the clients pages use it. Every answer
is ``private, no-store``. A ``POST`` that answers with the page (a refused
form, a key shown once) keeps the bell and the links of the sidebar
(:mod:`specivo.web.page_frame`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pydantic
from fastapi.responses import JSONResponse

from specivo.core.exceptions import AppError
from specivo.web import page_frame
from specivo.web.deps import get_templates, renders_full_page

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import Request
    from fastapi.responses import Response
    from sqlalchemy.ext.asyncio import AsyncSession
    from starlette.datastructures import FormData

    from specivo.models.user import User

HEADERS = {"Cache-Control": "private, no-store"}
#: Suggestions one call of a search field gets at most.
MAX_SUGGESTIONS = 50


@dataclass(frozen=True, slots=True)
class PageRequest:
    """The request of a signed-in person the route has let in."""

    request: Request
    db: AsyncSession
    user: User

    async def render(self, template: str, context: Mapping[str, Any], status_code: int = 200) -> Response:
        """The page *template*, with the frame of a page also when it answers a ``POST``."""
        if not renders_full_page(self.request) and not self.request.headers.get("hx-request"):
            await page_frame.load_for_answer(self.request, self.db, self.user)
        response = get_templates().TemplateResponse(
            self.request, template, context={"user": self.user, **context}, status_code=status_code
        )
        response.headers.update(HEADERS)
        return response

    async def attempt[T](self, run: Callable[[], Awaitable[T]], refused: Callable[[AppError], None]) -> T | None:
        """Run a change and commit it. None, with nothing changed and *refused* told why, when the service refuses.

        That the person may not do it (any more) is no matter of the form: the refusal goes on to the error page.
        """
        try:
            async with self.db.begin_nested():
                result = await run()
        except AppError as exc:
            if exc.status_code in (401, 403):
                raise
            refused(exc)
            return None
        await self.db.commit()
        return result


def suggestions(rows: Iterable[tuple[str, str, str]]) -> JSONResponse:
    """The rows (value, name, note) of a search field, as ``filterCombobox`` reads the kind ``choice``."""
    items = [{"id": value, "name": name, "note": note} for value, name, note in rows]
    return JSONResponse(items, headers=HEADERS)


def text_of(form: FormData, name: str, limit: int = 4000) -> str:
    """The field as typed, cut far above what any field takes; "" when it is missing or a file."""
    value = form.get(name)
    return value[:limit] if isinstance(value, str) else ""


def texts_of(form: FormData, name: str, limit: int = 250) -> list[str]:
    """Every value of a repeated field, each once and in order."""
    return list(dict.fromkeys(v[:200] for v in form.getlist(name) if isinstance(v, str) and v))[:limit]


def field_errors(exc: pydantic.ValidationError, messages: Mapping[str, str], other: str) -> dict[str, str]:
    """A message for each refused field, by its first name in *messages*; *other* on "form" for the rest."""
    errors: dict[str, str] = {}
    for problem in exc.errors():
        name = next((str(part) for part in problem["loc"] if str(part) in messages), "form")
        errors[name] = messages.get(name, other)
    return errors
