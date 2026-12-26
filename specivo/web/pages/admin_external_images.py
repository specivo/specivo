"""The external images setting: block images from other sites, allow them from named sites, or copy them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.services.external_image_copies import copy_overview
from specivo.services.external_images import (
    MAX_SITES,
    ExternalImagesMode,
    ExternalImagesPolicy,
    keep_policy,
    parse_sites,
    policy_from_input,
    read_policy,
    set_policy,
)
from specivo.web.deps import get_templates, redirect_to
from specivo.web.pages.admin import require_admin, require_admin_session

router = APIRouter(tags=["web-admin"], include_in_schema=False)


@dataclass(frozen=True)
class _Form:
    """The form as shown: the chosen mode, the sites as typed, and why a save was refused."""

    mode: str
    sites_text: str
    errors: tuple[str, ...] = ()


async def _render(request: Request, db: AsyncSession, user: User, form: _Form, status_code: int = 200) -> Response:
    return get_templates().TemplateResponse(
        request,
        "pages/admin/external_images.html",
        context={
            "user": user,
            "active_page": "admin",
            "mode": form.mode,
            "sites_text": form.sites_text,
            "errors": form.errors,
            "warnings": parse_sites(form.sites_text).warnings if not form.errors else (),
            "max_sites": MAX_SITES,
            "copies": await copy_overview(db),
        },
        status_code=status_code,
    )


def _sites_text(policy: ExternalImagesPolicy) -> str:
    return "\n".join(site.source for site in policy.sites)


@router.get("/admin/settings/external-images/", response_class=HTMLResponse)
async def external_images_form(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The form for the policy, filled in with the stored one."""
    policy = await read_policy(db)
    return await _render(request, db, user, _Form(policy.mode.value, _sites_text(policy)))


@router.post("/admin/settings/external-images/", response_model=None)
async def external_images_save(
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
    mode: str = Form(ExternalImagesMode.BLOCKED.value),
    sites: str = Form(""),
) -> Response:
    """Save the policy (audited); the form comes back with the reasons (422) if the input is refused."""
    policy, parsed = policy_from_input(mode, sites)
    if policy is None:
        return await _render(request, db, user, _Form(mode, sites, parsed.errors), status_code=422)
    saved = await set_policy(db, policy.mode, policy.sites, user, request=request)
    await db.commit()
    keep_policy(saved)
    return redirect_to("/admin/settings/#external-images", status_code=303)
