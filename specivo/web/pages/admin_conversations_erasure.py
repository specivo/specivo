"""Administration → Conversations → Erasure requests: delete what a person wrote and said, for good.

- ``GET  /admin/conversations/erasure/``: the requests there were.
- ``GET  .../erasure/new/`` and ``POST .../erasure/``: pick the person's
  accounts and entries, and store the request as a preview.
- ``GET  .../erasure/people/``: what the search field suggests.
- ``GET  .../erasure/{id}/``: a preview with the phrase to type; once it is
  confirmed, how far it is and then its report. ``?part=report`` answers the
  report alone, which the page asks for while the job runs.
- ``POST .../erasure/{id}/confirm/``: start it.

Only for a global administrator signed in with a browser. The preview names
the person so that the administrator can recognise them. The list and the
report hold ids, refs and counts; no page shows a word of a message. The logic
is ``services/conversation_erasure``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import HTMLResponse, Response

from specivo.core.exceptions import AppError
from specivo.schemas.conversation_erasure import (
    MAX_FINGERPRINT,
    ErasureConfirmIn,
    ErasurePreviewOut,
    ErasureReportOut,
)
from specivo.services import conversation_erasure, conversation_erasure_people
from specivo.web.deps import redirect_to
from specivo.web.page_answers import HEADERS, MAX_SUGGESTIONS, PageRequest, suggestions, text_of, texts_of
from specivo.web.pages.admin_conversations import SECTION, AdminPage, render
from specivo.web.pagination import LIST_PAGING, Paging

router = APIRouter(tags=["web-admin"], include_in_schema=False)

ERASURE = SECTION + "erasure/"
#: How often the page asks how far a running erasure is.
POLL_SECONDS = 5
RequestId = Annotated[int, Path(gt=0, le=9_223_372_036_854_775_807)]


@router.get(ERASURE, response_class=HTMLResponse)
async def erasure_requests_page(page: AdminPage, paging: Annotated[Paging, Depends(LIST_PAGING)]) -> Response:
    rows, total = await conversation_erasure_people.requests(page.db, paging.offset, paging.limit)
    context = {"rows": rows, "total": total, "paging": paging}
    return await render(page, "conversations_erasure.html", "erasure", context)


@router.get(ERASURE + "people/", response_model=None)
async def suggest_people(
    page: AdminPage,
    q: Annotated[str, Query(max_length=100)] = "",
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_SUGGESTIONS)] = 20,
) -> Response:
    """Accounts of chat sources and external participants, by name or id."""
    found = await conversation_erasure_people.search(page.db, q, offset, limit)
    return suggestions((person.id, person.name, person.note) for person in found)


# ---------------------------------------------------------------------------
# A new request
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class PeopleForm:
    """Whom somebody picked, as tokens of the search field."""

    people: list[str] = field(default_factory=list)
    block: bool = False
    error: str = ""

    def refuse(self, exc: AppError) -> None:
        self.error = exc.message


async def _new_page(page: PageRequest, form: PeopleForm, status_code: int = 200) -> Response:
    picked = await conversation_erasure_people.picked(page.db, form.people)
    chosen = [{"id": person.id, "name": person.name, "note": person.note} for person in picked]
    context = {"form": form, "chosen": chosen}
    return await render(page, "conversations_erasure_new.html", "erasure", context, status_code)


@router.get(ERASURE + "new/", response_class=HTMLResponse)
async def new_erasure_page(
    page: AdminPage,
    people: Annotated[list[str] | None, Query(max_length=100)] = None,
    block: bool = False,
) -> Response:
    """The form, with *people* picked already (an older request made again)."""
    return await _new_page(page, PeopleForm(people or [], block))


@router.post(ERASURE, response_model=None)
async def create_erasure(page: AdminPage) -> Response:
    """Store the request; its page shows whom it means and what it would change. Nothing is erased."""
    data = await page.request.form()
    form = PeopleForm(texts_of(data, "people"), data.get("block") == "1")

    async def store() -> int:
        wanted = await conversation_erasure_people.request_of(page.db, form.people, block=form.block)
        return (await conversation_erasure.store(page.db, wanted, page.user, page.request)).id

    request_id = await page.attempt(store, form.refuse)
    if request_id is None:
        return await _new_page(page, form, 422)
    return redirect_to(f"{ERASURE}{request_id}/", 303)


# ---------------------------------------------------------------------------
# One request
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Refusal:
    """Why the erasure did not start: at the phrase or for the whole request, with the holds in the way.

    The page keeps a phrase that has to be corrected. After any other refusal it asks for it anew: what
    the page shows then may be something else, and one click must not erase it.
    """

    phrase: str = ""
    problem: str = ""
    held: list[dict[str, Any]] = field(default_factory=list)
    held_total: int = 0
    typed: str = ""

    def refuse(self, exc: AppError) -> None:
        if exc.field == "phrase":
            self.phrase = exc.message
            return
        self.problem, self.typed = exc.message, ""
        details = exc.details or {}
        self.held, self.held_total = details.get("held", []), details.get("total", 0)


async def _shown(page: PageRequest, request_id: int, refusal: Refusal) -> ErasurePreviewOut | None:
    """The preview as of now; None, and *refusal* says why, when it cannot be confirmed as it is."""
    try:
        return await conversation_erasure.shown(page.db, request_id)
    except AppError as exc:
        if exc.status_code == 404:
            raise
        refusal.problem = exc.message
        return None


async def _preview_page(page: PageRequest, request_id: int, refusal: Refusal, status_code: int = 200) -> Response:
    preview = await _shown(page, request_id, refusal)
    tokens = await conversation_erasure_people.tokens_of(page.db, request_id)
    kept = [("people", token) for token in tokens] + ([("block", "true")] if preview and preview.block else [])
    context = {
        "request_id": request_id,
        "preview": preview,
        "expired": preview is not None and preview.expires_at <= datetime.now(UTC),
        "again_href": f"{ERASURE}new/?{urlencode(kept)}",
        "refusal": refusal,
        "crumb": f"#{request_id}",
    }
    return await render(page, "conversations_erasure_preview.html", "erasure", context, status_code)


async def _report_context(page: PageRequest, report: ErasureReportOut, refusal: Refusal) -> dict[str, Any]:
    """The report; of one that failed also whom and what it has left, for who confirms it again."""
    finished = sum(1 for one in report.conversations if one.finished)
    return {
        "report": report,
        "finished": finished,
        "poll_seconds": POLL_SECONDS,
        "to_check": [(one, copy) for one in report.conversations for copy in one.copies if copy.outcome == "check"],
        "crumb": f"#{report.id}",
        "request_id": report.id,
        "preview": await _shown(page, report.id, refusal) if report.status == "failed" else None,
        "refusal": refusal,
    }


@router.get(ERASURE + "{request_id}/", response_class=HTMLResponse)
async def erasure_page(
    request_id: RequestId,
    page: AdminPage,
    part: Annotated[str, Query(max_length=10)] = "",
    finished: Annotated[int, Query(ge=-1)] = -1,
) -> Response:
    """The preview, or how far the erasure is and its report.

    *part* asks for the report alone; 204 while no more than *finished*
    conversations are, so that the page is left as somebody reads it.
    """
    report = await conversation_erasure.report(page.db, request_id)
    if report.status == "preview":
        return await _preview_page(page, request_id, Refusal())
    if part == "report":
        context = {**await _report_context(page, report, Refusal()), "section": SECTION, "part": True}
        if report.status == "running" and context["finished"] == finished:
            return Response(status_code=204, headers=HEADERS)
        return await page.render("pages/admin/_conversations_erasure_report.html", context)
    return await render(
        page, "conversations_erasure_report.html", "erasure", await _report_context(page, report, Refusal())
    )


@router.post(ERASURE + "{request_id}/confirm/", response_model=None)
async def confirm_erasure(request_id: RequestId, page: AdminPage) -> Response:
    """Start the erasure once the phrase is typed exactly; the page again when it cannot start.

    Also when it would erase something else than the page showed: then the page has it as it is now.
    """
    data = await page.request.form()
    answer = ErasureConfirmIn(
        phrase=text_of(data, "phrase", 100), fingerprint=text_of(data, "fingerprint", MAX_FINGERPRINT)
    )
    refusal = Refusal(typed=answer.phrase)
    started = await page.attempt(
        lambda: conversation_erasure.confirm(page.db, request_id, answer, page.user, page.request), refusal.refuse
    )
    if started is not None:
        return redirect_to(f"{ERASURE}{request_id}/", 303)
    report = await conversation_erasure.report(page.db, request_id)
    status_code = 422 if refusal.phrase else 409
    if report.status == "preview":
        return await _preview_page(page, request_id, refusal, status_code)
    context = await _report_context(page, report, refusal)
    return await render(page, "conversations_erasure_report.html", "erasure", context, status_code)
