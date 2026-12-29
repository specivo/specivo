"""Administration → Conversations → Recording notice: what bots post in a chat before they record it.

- ``GET  /admin/conversations/notice/``: who records and where people ask
  (the two settings every text uses), and each language with its active
  version and how many chats were told an older one.
- ``POST .../notice/details/``: save the two; the texts that use a changed
  one become new versions.
- ``GET  .../notice/add/?language=``: to the text of another language.
- ``GET, POST .../notice/{language}/``: one language: its text, a preview with
  the placeholders filled, publishing, and the versions there were.

The logic is ``notice_texts`` of the conversations package and
``services/conversation_notice``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated

import pydantic
from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse, Response

from specivo.conversations import api as conversations
from specivo.conversations.schemas.notice import (
    DETAIL_MAX,
    TEXT_MAX,
    NoticeLanguage,
    NoticeSettings,
    NoticeTextCreate,
    NoticeTextOut,
)
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.services import conversation_notice
from specivo.web.deps import redirect_to
from specivo.web.page_answers import PageRequest, field_errors, text_of
from specivo.web.pages.admin_conversations import SECTION, AdminChange, AdminPage, render
from specivo.web.pagination import Paging, page_params

if TYPE_CHECKING:
    from specivo.core.exceptions import AppError

router = APIRouter(tags=["web-admin"], include_in_schema=False)

NOTICE = SECTION + "notice/"
#: Languages listed on the page; more than any instance writes texts in.
_LANGUAGES = 200
_VERSIONS = page_params(default=10, maximum=50)
_NOTICES = frozenset({"saved", "same", "published"})
_language = pydantic.TypeAdapter(NoticeLanguage)
_texts = conversations.notice_texts


@dataclass(slots=True)
class DetailsForm:
    """Who records and where people ask, as typed."""

    organisation: str = ""
    contact: str = ""
    errors: dict[str, str] = field(default_factory=dict)

    def refuse(self, exc: AppError) -> None:
        name = exc.field if exc.field in ("organisation", "contact") else "form"
        self.errors[name] = exc.message


def _language_code(value: str) -> str | None:
    """*value* as languages are stored (``pt-br``); None when it is no language code."""
    try:
        return _language.validate_python(value.strip().lower().replace("_", "-"))
    except pydantic.ValidationError:
        return None


async def _details(page: PageRequest) -> DetailsForm:
    stored = await conversation_notice.read_details(page.db)
    return DetailsForm(stored["organisation"] or "", stored["contact"] or "")


async def _notice_page(
    page: PageRequest,
    details: DetailsForm | None = None,
    language: str = "",
    notice: str = "",
    status_code: int = 200,
) -> Response:
    """The section's page; *language* is a code that was refused."""
    texts, _total = await _texts.list_texts(page.db, page.user, None, True, 0, _LANGUAGES)
    stored = await conversation_notice.read_details(page.db)
    context = {
        "details": details or await _details(page),
        "missing": [name for name, value in stored.items() if not value],
        "texts": texts,
        "counts": await conversations.notice_counts.count_chats(page.db),
        "refused_language": language,
        "notice": notice if notice in _NOTICES else "",
        "detail_max": DETAIL_MAX,
    }
    return await render(page, "conversations_notice.html", "notice", context, status_code)


@router.get(NOTICE, response_class=HTMLResponse)
async def notice_page(page: AdminPage, notice: Annotated[str, Query(max_length=20)] = "") -> Response:
    return await _notice_page(page, notice=notice)


@router.post(NOTICE + "details/", response_model=None)
async def save_notice_details(page: AdminChange) -> Response:
    """Save who records and where people ask."""
    data = await page.request.form()
    form = DetailsForm(text_of(data, "organisation", 500), text_of(data, "contact", 500))
    try:
        wanted = NoticeSettings(organisation=form.organisation, contact=form.contact)
    except pydantic.ValidationError as exc:
        messages = {
            "organisation": _("Say who records the chats, in at most %(count)s characters") % {"count": DETAIL_MAX},
            "contact": _("Say where people can ask, in at most %(count)s characters") % {"count": DETAIL_MAX},
        }
        form.errors = field_errors(exc, messages, _("Check this form"))
        return await _notice_page(page, form, status_code=422)
    saved = await page.attempt(lambda: conversation_notice.save_details(page.db, wanted, page.user), form.refuse)
    if saved is None:
        return await _notice_page(page, form, status_code=422)
    return redirect_to(NOTICE + "?notice=saved", 303)


@router.get(NOTICE + "add/", response_model=None)
async def add_notice_language(page: AdminPage, language: Annotated[str, Query(max_length=40)] = "") -> Response:
    """The page of the language typed, whether it has a text or not."""
    code = _language_code(language)
    if code is None:
        return await _notice_page(page, language=language or " ", status_code=422)
    return redirect_to(f"{NOTICE}{code}/", 303)


# ---------------------------------------------------------------------------
# One language
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TextForm:
    """The text of a language as typed, with its preview once somebody asked for it."""

    text: str = ""
    previewed: bool = False
    preview: str | None = None
    error: str = ""

    def refuse(self, exc: AppError) -> None:
        self.error = exc.message


def _known(language: str) -> str:
    code = _language_code(language)
    if code is None or code != language:
        raise NotFoundError(_("Notice text not found"))
    return code


async def _language_page(
    page: PageRequest, language: str, paging: Paging, form: TextForm | None = None, notice: str = ""
) -> Response:
    versions, total = await _texts.list_texts(page.db, page.user, language, None, paging.offset, paging.limit)
    active, _count = await _texts.list_texts(page.db, page.user, language, True, 0, 1)
    current: NoticeTextOut | None = active[0] if active else None
    context = {
        "language": language,
        "current": current,
        "versions": versions,
        "total": total,
        "paging": paging,
        "form": form or TextForm(text=current.text if current else ""),
        "count": (await conversations.notice_counts.count_chats(page.db)).of(language),
        "notice": notice if notice in _NOTICES else "",
        "text_max": TEXT_MAX,
        "crumb": language,
    }
    refused = form is not None and form.error != ""
    return await render(page, "conversations_notice_text.html", "notice", context, 422 if refused else 200)


@router.get(NOTICE + "{language}/", response_class=HTMLResponse)
async def notice_language_page(
    language: str,
    page: AdminPage,
    paging: Annotated[Paging, Depends(_VERSIONS)],
    notice: Annotated[str, Query(max_length=20)] = "",
) -> Response:
    return await _language_page(page, _known(language), paging, notice=notice)


@router.post(NOTICE + "{language}/", response_model=None)
async def change_notice_text(language: str, page: AdminChange) -> Response:
    """Preview the text as typed, or publish it as the language's next version."""
    code = _known(language)
    data = await page.request.form()
    form = TextForm(text=text_of(data, "text", 2 * TEXT_MAX).replace("\r\n", "\n"))
    first = Paging(per_page=10, default_per_page=10)
    if len(form.text) > TEXT_MAX:
        form.error = _("The text can have at most %(count)s characters") % {"count": TEXT_MAX}
        return await _language_page(page, code, first, form)
    if data.get("action") != "publish":
        filled = await page.attempt(lambda: _filled(page, form), form.refuse)
        form.previewed = filled is not None
        return await _language_page(page, code, first, form)
    wanted = NoticeTextCreate(language=code, text=form.text)
    published = await page.attempt(lambda: _texts.publish(page.db, wanted, page.user), form.refuse)
    if published is None:
        return await _language_page(page, code, first, form)
    return redirect_to(f"{NOTICE}{code}/?notice={'published' if published[1] else 'same'}", 303)


async def _filled(page: PageRequest, form: TextForm) -> TextForm:
    form.preview = await _texts.filled_in(page.db, form.text)
    return form
