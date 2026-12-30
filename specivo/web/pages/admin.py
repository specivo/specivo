"""Web admin pages: dashboard, workflows, trackers, settings, email, presets."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import prefixed
from specivo.core.config import get_settings
from specivo.core.database import DB_SESSION, replica_status
from specivo.core.email_address import readable_email
from specivo.core.utils import utcnow
from specivo.models.user import User
from specivo.models.user import User as UserModel
from specivo.services import audit_retention, conversation_partitions
from specivo.services.acting_principal import account_holds_admin
from specivo.services.ai_usage_rollup import rollup_status
from specivo.services.api_key_scope import is_global_admin, project_keys_by_api_key
from specivo.services.api_key_service import ApiKeyService
from specivo.services.db_preflight import PreflightReport, run_preflight
from specivo.services.security_audit_service import AuditCategory
from specivo.services.settings_service import SettingsService
from specivo.services.version_service import VersionService
from specivo.services.workflow_service import WorkflowService
from specivo.web.admin_inbound_mail_card import inbound_mail_card_context
from specivo.web.admin_media_card import media_card_context
from specivo.web.deps import get_current_user_optional, get_templates, redirect_to
from specivo.web.pages.admin_audit_view import user_audit_link, viewer_zone

router = APIRouter(tags=["web-admin"], include_in_schema=False)
logger = logging.getLogger(__name__)

_settings_svc = SettingsService()
_version_svc = VersionService()
_workflow_svc = WorkflowService()
_api_key_svc = ApiKeyService()


# ---------------------------------------------------------------------------
# Shared admin dependency
# ---------------------------------------------------------------------------


async def require_admin(
    request: Request,
    db: AsyncSession = DB_SESSION,
) -> User:
    """Dependency: return the admin user or abort with redirect/403.

    Uses HTTPException with headers trick for redirect; raises 403 for non-admins.
    """
    from fastapi import HTTPException

    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        raise HTTPException(status_code=307, headers={"Location": prefixed("/login/")})
    if not isinstance(user_obj, User) or not is_global_admin(user_obj):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user_obj


async def require_admin_session(
    user: Annotated[User, Depends(require_admin)],
) -> User:
    """An admin signed in with a browser session; an API key or a login token is refused (403).

    Web pages no longer accept ``Authorization: Bearer spv_...`` at all
    (``specivo.core.security.presents_api_key``), so the key part of the check
    is defence in depth: a request without a session cookie is not
    CSRF-checked, and a form that hands out a way to sign in (reactivating an
    account, the sign-in settings) must never become a side door around the
    session-only admin API routes (``specivo.api.v1.admin.require_admin_session_api``).
    The check is that one's (``specivo.services.browser_session``): a
    Bearer login token, or one replayed as the cookie without its browser
    binding, is refused too.
    """
    from specivo.services.browser_session import require_browser_session

    require_browser_session(user.id)
    return user


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


async def _database_report(db: AsyncSession) -> PreflightReport | None:
    """The database check, read only; None when it cannot run (the card says so)."""
    try:
        async with db.begin_nested():
            return await run_preflight(await db.connection())
    except DBAPIError:
        logger.warning("Admin dashboard: could not read the database versions", exc_info=True)
        return None


@router.get("/admin/", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the admin dashboard."""
    stats = await _settings_svc.get_dashboard_stats(db)
    database = await _database_report(db)
    partitions = await conversation_partitions.overview(db)
    usage_rollup = await rollup_status(db)
    retention_failures = await audit_retention.failure_streak(db)
    now = utcnow()
    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/dashboard.html",
        context={
            "user": user,
            "active_page": "admin",
            "stats": stats,
            "database": database,
            **await media_card_context(db, request),
            **await inbound_mail_card_context(db),
            "conversation_partitions": partitions,
            "replica_status": replica_status(),
            "usage_rollup": usage_rollup,
            "usage_rollup_age_minutes": usage_rollup.age_minutes(now) if usage_rollup else None,
            "usage_rollup_stale": usage_rollup is not None and usage_rollup.stale(now),
            "audit_retention_failures": retention_failures if retention_failures >= audit_retention.WARN_AFTER else 0,
        },
    )


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


@router.get("/admin/users/", response_class=HTMLResponse)
async def admin_users(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the admin users page."""
    from specivo.models.role import Role
    from specivo.services.anonymous_user_service import real_users_clause

    result = await db.execute(select(UserModel).where(real_users_clause()).order_by(UserModel.id))
    users = list(result.scalars().all())

    roles_result = await db.execute(
        select(Role).where(Role.builtin == 0, Role.assignable.is_(True)).order_by(Role.position)
    )
    roles = [{"id": r.id, "name": r.name} for r in roles_result.scalars().all()]

    users_data = [
        {
            "id": u.id,
            "login": u.login,
            "email": u.email,
            "readable_email": readable_email(u.email),
            "display_name": u.display_name,
            "is_admin": u.is_admin,
            "is_service_account": u.is_service_account,
            "status": u.status,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            "avatar_color": u.preferences.get("avatar_color", "#c49a3c"),
        }
        for u in users
    ]

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/users.html",
        context={
            "user": user,
            "active_page": "admin",
            "users_data": users_data,
            "roles": roles,
        },
    )


@router.get("/admin/users/{user_id}/", response_class=HTMLResponse)
async def admin_user_detail(
    request: Request,
    user_id: int,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    account: str = "",
) -> Response:
    """Render the admin user detail page: account, status, connected SSO accounts, API keys.

    ``?account=`` only ever selects one of the fixed, translated messages of
    the deactivate / reactivate forms.
    """
    from fastapi import HTTPException

    result = await db.execute(select(UserModel).where(UserModel.id == user_id))
    target_user = result.scalar_one_or_none()
    # The anonymous user is not listed, so it has no page either.
    if target_user is None or target_user.is_anonymous:
        raise HTTPException(status_code=404, detail="User not found")

    api_keys = await _api_key_svc.list_keys(session=db, user_id=target_user.id)
    limits = await project_keys_by_api_key(db, api_keys)
    keys_data = [
        {
            "id": k.id,
            "name": k.name,
            "key_prefix": k.key_prefix,
            "project_keys": limits[k.id],
            "is_active": k.is_active,
            "created_at": k.created_at.isoformat() if k.created_at else None,
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
        }
        for k in api_keys
    ]

    target_data = {
        "id": target_user.id,
        "login": target_user.login,
        "email": target_user.email,
        "display_name": target_user.display_name,
        "is_admin": target_user.is_admin,
        "is_service_account": target_user.is_service_account,
        "is_system": target_user.is_system_principal,
        "must_change_password": target_user.must_change_password,
        "status": target_user.status,
        "created_at": target_user.created_at.isoformat() if target_user.created_at else None,
        "last_login_at": target_user.last_login_at.isoformat() if target_user.last_login_at else None,
        # A link only when there is a timestamp to land on.
        "last_login_url": (
            user_audit_link(
                target_user,
                target_user.last_login_at,
                user,
                # A person's time can come from a password or SSO sign-in or from a key: no category.
                category=AuditCategory.API_REQUESTS if target_user.is_service_account else None,
            )
            if target_user.last_login_at
            else None
        ),
        "last_login_title": _timestamp_title(target_user.last_login_at, user) if target_user.last_login_at else None,
        "activity_url": user_activity_link(target_user),
        "avatar_color": target_user.preferences.get("avatar_color", "#c49a3c"),
    }

    from specivo.services.sso.identity_service import IdentityService

    identities = [] if target_user.is_service_account else await IdentityService().list_for_user(db, target_user.id)
    works_for = await db.get(UserModel, target_user.works_for_id) if target_user.works_for_id is not None else None
    admin_held_back = await _admin_held_back(db, target_user)
    from specivo.services.agent_owner_service import AgentOwnerService
    from specivo.services.calendar_feed_revocation import count_active_feeds

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/user_detail.html",
        context={
            "user": user,
            "active_page": "admin",
            "target_user": target_data,
            "api_keys": keys_data,
            "identities": identities,
            "is_self": target_user.id == user.id,
            "works_for": works_for,
            "admin_held_back": admin_held_back,
            "hidden_issues": await AgentOwnerService.hidden_assigned_issues(db, target_user),
            "calendar_feeds": await count_active_feeds(db, target_user.id),
            "account_code": account or "",
            "account_message": _account_messages().get(account),
            "account_error": _account_errors().get(account),
        },
    )


async def _admin_held_back(db: AsyncSession, target: User) -> bool:
    """Whether administrator agent *target* acts with its own roles only: its person is not an active administrator."""
    return target.is_admin and target.works_for_id is not None and not await account_holds_admin(db, target)


def _account_messages() -> dict[str, str]:
    from specivo.core.i18n import gettext as _

    return {
        "deactivated": _(
            "Account deactivated. The user was signed out everywhere and their API keys were switched off."
        ),
        "reactivated": _(
            "Account reactivated. The user can sign in again. API keys stay inactive: "
            "activate them again or create new ones."
        ),
        "email_changed": _("Email address changed. A notice went to the old and the new address."),
        "email_changed_new_only": _(
            "Email address changed. A notice went to the new address; the old one cannot receive mail."
        ),
        "feeds_revoked": _(
            "Calendar feeds revoked. Their addresses stop working at once; the person can create new ones."
        ),
        "reply_revoked": _(
            "Reply addresses revoked. Replies to the notifications sent so far are refused; "
            "new notifications carry new ones."
        ),
        "signed_out": _(
            "Signed out everywhere. Every session of the person has ended and their calendar feeds are revoked."
        ),
        "works_for_set": _("Saved. The agent's AI usage is now billed through that person's accounts and plans."),
        "works_for_cleared": _("Saved. The agent's AI usage is billed through its own accounts again."),
        "works_for_unassigned": _("The agent is no longer assigned to the issues its person cannot see."),
    }


def _account_errors() -> dict[str, str]:
    from specivo.core.i18n import gettext as _

    return {
        "self": _("You cannot deactivate your own account."),
        "last_admin": _("This is the last active administrator. Make another user an administrator first."),
        "email_invalid": _("Enter a valid email address."),
        "email_same": _("This is already the user's email address."),
        "email_taken": _("A user with this email already exists"),
        "email_system": _("This system account is reserved and cannot be changed."),
        "works_for_invalid": _("Choose an active person (not a service account) for the agent to work for."),
        "works_for_admin_agent": _("An administrator agent can work only for an administrator."),
    }


async def _target_or_404(db: AsyncSession, user_id: int) -> User:
    from fastapi import HTTPException

    target = await db.scalar(select(UserModel).where(UserModel.id == user_id))
    if target is None or target.is_anonymous:
        raise HTTPException(status_code=404, detail="User not found")
    return target


async def _person_target_or_404(db: AsyncSession, user_id: int) -> User:
    """As :func:`_target_or_404`, and 404 for every system account (they own no feeds or sessions)."""
    from fastapi import HTTPException

    target = await _target_or_404(db, user_id)
    if target.is_system_principal:
        raise HTTPException(status_code=404, detail="User not found")
    return target


def _user_page_redirect(user_id: int, account: str) -> RedirectResponse:
    return redirect_to(prefixed(f"/admin/users/{user_id}/?account={account}"), status_code=303)


@router.post("/admin/users/{user_id}/deactivate/", response_model=None)
async def admin_deactivate_user(
    user_id: int,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> RedirectResponse:
    """Deactivate an account from its admin page: every session and API key ends."""
    from specivo.services.user_service import LastActiveAdminError, UserService

    target = await _target_or_404(db, user_id)
    if target.id == user.id:
        return _user_page_redirect(user_id, "self")
    try:
        await UserService().deactivate(db, target, reason="admin", actor_id=user.id)
    except LastActiveAdminError:
        return _user_page_redirect(user_id, "last_admin")
    await db.commit()
    return _user_page_redirect(user_id, "deactivated")


@router.post("/admin/users/{user_id}/reactivate/", response_model=None)
async def admin_reactivate_user(
    user_id: int,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> RedirectResponse:
    """Reactivate an account from its admin page; its API keys stay inactive."""
    from specivo.services.user_service import UserService

    target = await _target_or_404(db, user_id)
    await UserService().reactivate(db, target, actor_id=user.id)
    await db.commit()
    return _user_page_redirect(user_id, "reactivated")


@router.post("/admin/users/{user_id}/calendar-feeds/revoke/", response_model=None)
async def admin_revoke_calendar_feeds(
    user_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> RedirectResponse:
    """Revoke every calendar feed of the account (admin, signed-in session only); audited."""
    from specivo.services.calendar_feed_revocation import admin_revoke_feeds

    target = await _person_target_or_404(db, user_id)
    await admin_revoke_feeds(db, target, user, request=request)
    await db.commit()
    return _user_page_redirect(user_id, "feeds_revoked")


@router.post("/admin/users/{user_id}/sign-out-everywhere/", response_model=None)
async def admin_sign_out_everywhere(
    user_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> RedirectResponse:
    """End every session and calendar feed of the account (admin, signed-in session only); audited."""
    from specivo.services.user_service import UserService

    target = await _person_target_or_404(db, user_id)
    await UserService().admin_sign_out_everywhere(db, target, user, request=request)
    await db.commit()
    return _user_page_redirect(user_id, "signed_out")


@router.post("/admin/users/{user_id}/email/", response_model=None)
async def admin_change_user_email(
    user_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
    email: Annotated[str, Form(max_length=320)] = "",
) -> RedirectResponse:
    """Change an account's address directly (set and marked verified); audited, both addresses notified.

    Session-only like the API route: the address receives password reset links. The person's
    sessions and calendar feeds end; an administrator changing their own address stays signed in.
    """
    from specivo.core.access_tokens import request_session_id
    from specivo.core.exceptions import AppError, ConflictError
    from specivo.services.anonymous_user_service import AnonymousUserProtectedError
    from specivo.services.email_change_service import EmailChangeService, can_receive_mail

    target = await _target_or_404(db, user_id)
    try:
        old_email, _new_email = await EmailChangeService().admin_set_email(
            db, target, email, admin=user, caller_session_id=await request_session_id(request, db, user.id)
        )
    except ConflictError:
        return _user_page_redirect(user_id, "email_taken")
    except AnonymousUserProtectedError:
        return _user_page_redirect(user_id, "email_system")
    except AppError as exc:
        same = exc.code == "email_change_same_address"
        return _user_page_redirect(user_id, "email_same" if same else "email_invalid")
    await db.commit()
    # A service account often starts with a placeholder address that gets no notice.
    return _user_page_redirect(user_id, "email_changed" if can_receive_mail(old_email) else "email_changed_new_only")


@router.post("/admin/users/{user_id}/works-for/", response_model=None)
async def admin_set_works_for(
    user_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
    works_for_id: Annotated[str, Form(max_length=20)] = "",
    works_for_login: Annotated[str, Form(max_length=100)] = "",
    clear: Annotated[str, Form(max_length=5)] = "",
) -> RedirectResponse:
    """Set (a person picked by id, or typed by login) or clear the person a service account works for."""
    from specivo.core.exceptions import AppError
    from specivo.services.agent_owner_service import AgentOwnerService

    target = await _target_or_404(db, user_id)
    owner_id: int | None = None
    if not clear:
        if works_for_id.strip().isdecimal():
            owner_id = int(works_for_id)
        elif works_for_login.strip():
            owner_id = await db.scalar(
                select(UserModel.id).where(func.lower(UserModel.login) == works_for_login.strip().lower())
            )
        if owner_id is None:
            return _user_page_redirect(user_id, "works_for_invalid")
    try:
        await AgentOwnerService().set_works_for(db, target, owner_id, actor=user, request=request)
    except AppError as exc:
        code = "works_for_admin_agent" if exc.code == "works_for_admin_agent" else "works_for_invalid"
        return _user_page_redirect(user_id, code)
    await db.commit()
    return _user_page_redirect(user_id, "works_for_cleared" if owner_id is None else "works_for_set")


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------


@router.get("/admin/projects/", response_class=HTMLResponse)
async def admin_projects(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the admin projects management page."""
    from specivo.core.constants import DEFAULT_PROJECT_COLORS, project_color_names
    from specivo.services.project_purge import list_progress
    from specivo.services.project_service import ProjectService

    svc = ProjectService()
    # Load all projects including archived (status 9)
    all_projects = await svc.list_all_admin(db, user)
    project_ids = [p.id for p in all_projects]
    stats = await svc.load_project_stats(db, project_ids, reader=user) if project_ids else {}

    # Serialize for Alpine.js
    projects_data = []
    for p in all_projects:
        s = stats.get(p.id, {})
        issue_count = s.get("open_count", 0) + s.get("closed_count", 0)
        projects_data.append(
            {
                "id": p.id,
                "key": p.key,
                "identifier": p.identifier,
                "name": p.name,
                "description": p.description or "",
                "color": p.color or "#c49a3c",
                "status": p.status,
                "issue_count": issue_count,
                # People with access, direct or through a group — not the
                # number of membership rows. The table has a separate Groups
                # column so the two are never conflated.
                "people_count": s.get("member_count", 0),
                "group_count": s.get("group_count", 0),
                "has_issues": issue_count > 0,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
        )

    project_purges, purges_truncated = await list_progress(db)

    # For parent dropdown (active projects only)
    active_projects = [{"key": p.key, "name": p.name} for p in all_projects if p.status != 9]

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/projects.html",
        context={
            "user": user,
            "active_page": "admin",
            "projects_data": projects_data,
            "project_purges": project_purges,
            "purges_truncated": purges_truncated,
            "all_projects": active_projects,
            "project_colors": DEFAULT_PROJECT_COLORS,
            "project_color_names": project_color_names(),
        },
    )


# ---------------------------------------------------------------------------
# User groups
# ---------------------------------------------------------------------------

# Groups are an administrative concept and a self-hosted instance has tens of
# them, not thousands, so the list page renders them all and filters in the
# browser rather than paging the API. The cap exists only so a pathological
# instance degrades into a visible notice instead of an enormous page; the
# template says so when it is hit.
GROUP_LIST_CAP = 500


@router.get("/admin/groups/", response_class=HTMLResponse)
async def admin_groups(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the admin user groups page."""
    from specivo.services.user_group_service import UserGroupService

    svc = UserGroupService()
    rows, total = await svc.list_groups(db, limit=GROUP_LIST_CAP)

    groups_data = [
        {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"] or "",
            "user_count": row["user_count"],
            "project_count": row["project_count"],
        }
        for row in rows
    ]

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/groups.html",
        context={
            "user": user,
            "active_page": "admin",
            "groups_data": groups_data,
            "total_groups": total,
            "list_cap": GROUP_LIST_CAP,
        },
    )


@router.get("/admin/groups/{group_id}/", response_class=HTMLResponse)
async def admin_group_detail(
    request: Request,
    group_id: int,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render one group: the users in it, and the projects it grants access to."""
    from fastapi import HTTPException

    from specivo.core.exceptions import NotFoundError
    from specivo.services.user_group_service import UserGroupService

    svc = UserGroupService()
    try:
        group = await svc.get(db, group_id)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Group not found")  # noqa: B904

    users, user_total = await svc.list_users(db, group_id, limit=GROUP_LIST_CAP)
    projects = await svc.list_projects(db, group_id)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/group_detail.html",
        context={
            "user": user,
            "active_page": "admin",
            "group": {
                "id": group.id,
                "name": group.name,
                "description": group.description or "",
            },
            "group_users": users,
            "user_total": user_total,
            "group_projects": projects,
        },
    )


# ---------------------------------------------------------------------------
# Versions (cross-project)  # noqa: ERA001
# ---------------------------------------------------------------------------


@router.get("/admin/versions/", response_class=HTMLResponse)
async def admin_versions(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the admin versions page -- all versions across all projects."""
    versions_data = await _version_svc.list_all(db)

    # Extract unique projects for the filter dropdown
    seen_keys: set[str] = set()
    projects_data: list[dict[str, str]] = []
    for v in versions_data:
        if v["project_key"] not in seen_keys:
            seen_keys.add(v["project_key"])
            projects_data.append({"key": v["project_key"], "name": v["project_name"]})

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/versions.html",
        context={
            "user": user,
            "active_page": "admin",
            "versions_data": versions_data,
            "projects_data": projects_data,
        },
    )


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------


@router.get("/admin/workflows/", response_class=HTMLResponse)
async def admin_workflows(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the workflow management page."""
    from specivo.models.lookups import IssueStatus, Tracker
    from specivo.models.role import Role

    trackers = (await db.execute(select(Tracker).order_by(Tracker.position))).scalars().all()
    statuses = (await db.execute(select(IssueStatus).order_by(IssueStatus.position))).scalars().all()
    # Builtin roles are never held through a membership, so no transition could apply to them.
    roles = (await db.execute(select(Role).where(Role.builtin == 0).order_by(Role.position))).scalars().all()

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/workflows.html",
        context={
            "user": user,
            "active_page": "admin",
            "trackers": list(trackers),
            "statuses": list(statuses),
            "roles": list(roles),
        },
    )


# ---------------------------------------------------------------------------
# Trackers: private-by-default flag (roles live in ``admin_roles``)
# ---------------------------------------------------------------------------


@router.get("/admin/trackers/", response_class=HTMLResponse)
async def admin_trackers(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the trackers page: each tracker's private-by-default flag."""
    from specivo.models.lookups import Tracker

    trackers = (await db.execute(select(Tracker).order_by(Tracker.position, Tracker.id))).scalars().all()
    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/trackers.html",
        context={"user": user, "active_page": "admin", "trackers": list(trackers)},
    )


@router.post("/admin/trackers/{tracker_id}/", response_model=None)
async def admin_tracker_update(
    tracker_id: int,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    private_by_default: str = Form(""),
) -> Response:
    """Save a tracker's ``private_by_default``; an unticked checkbox sends nothing, meaning off."""
    from fastapi import HTTPException

    from specivo.core.lookup_cache import invalidate_lookups
    from specivo.models.lookups import Tracker

    tracker = await db.get(Tracker, tracker_id)
    if tracker is None:
        raise HTTPException(status_code=404, detail="Tracker not found")
    tracker.private_by_default = private_by_default == "1"
    await db.commit()
    # The issue form reads trackers from the process-local lookup cache.
    invalidate_lookups()
    return redirect_to("/admin/trackers/", status_code=303)


# ---------------------------------------------------------------------------
# Currencies and the reporting currency
# ---------------------------------------------------------------------------

_CURRENCY_FILTERS = ("all", "active", "inactive")
_CURRENCY_ERRORS = frozenset({"currency_unknown", "currency_inactive"})


@router.get("/admin/currencies/", response_class=HTMLResponse)
async def admin_currencies(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    show: str = Query("all"),
    q: str = Query(""),
    error: str = Query(""),
) -> Response:
    """Render the currencies page: the instance reporting currency and each currency's switch."""
    from specivo.core.i18n import get_locale
    from specivo.core.money import currency_display_name, currency_display_symbol
    from specivo.services.currency_service import CurrencyService

    service = CurrencyService()
    locale = get_locale()
    show = show if show in _CURRENCY_FILTERS else "all"
    needle = q.strip().lower()

    all_currencies = await service.list_currencies(db)
    reporting_currency = await service.get_instance_reporting_currency(db)
    rows = []
    for c in all_currencies:
        name = currency_display_name(c.code, locale, fallback=c.name)
        if show == "active" and not c.is_active:
            continue
        if show == "inactive" and c.is_active:
            continue
        if needle and needle not in c.code.lower() and needle not in name.lower() and needle not in c.name.lower():
            continue
        rows.append(
            {
                "code": c.code,
                "name": name,
                "iso_name": c.name,
                "symbol": currency_display_symbol(c.code, locale),
                "minor_units": c.minor_units,
                "kind": c.kind,
                "is_active": c.is_active,
                "is_reporting": c.code == reporting_currency,
            }
        )
    reporting_choices = [
        {"code": c.code, "name": currency_display_name(c.code, locale, fallback=c.name)}
        for c in all_currencies
        if c.is_active or c.code == reporting_currency
    ]
    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/currencies.html",
        context={
            "user": user,
            "active_page": "admin",
            "currencies": rows,
            "reporting_currency": reporting_currency,
            "reporting_choices": reporting_choices,
            "show": show,
            "q": q.strip(),
            "active_count": sum(1 for c in all_currencies if c.is_active),
            "total_count": len(all_currencies),
            "error": error if error in _CURRENCY_ERRORS else "",
        },
    )


def _currencies_redirect(show: str, q: str, error: str = "") -> RedirectResponse:
    params = {k: v for k, v in (("show", show), ("q", q.strip()), ("error", error)) if v and v != "all"}
    url = "/admin/currencies/" + (f"?{urlencode(params)}" if params else "")
    return redirect_to(url, status_code=303)


@router.post("/admin/currencies/reporting/", response_model=None)
async def admin_currencies_reporting(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    code: str = Form(""),
) -> Response:
    """Set the instance reporting currency; an unknown or disabled code is refused with a notice."""
    from specivo.core.exceptions import AppError
    from specivo.services.currency_service import CurrencyService

    try:
        await CurrencyService().set_instance_reporting_currency(db, code, user, request=request)
    except AppError as exc:
        return _currencies_redirect("all", "", exc.code)
    await db.commit()
    return _currencies_redirect("all", "")


@router.post("/admin/currencies/{code}/", response_model=None)
async def admin_currency_toggle(
    code: str,
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    is_active: str = Form(""),
    show: str = Form("all"),
    q: str = Form(""),
) -> Response:
    """Enable (``is_active=1``) or disable a currency in pickers, then return to the same view."""
    from fastapi import HTTPException

    from specivo.core.exceptions import NotFoundError
    from specivo.services.currency_service import CurrencyService

    try:
        await CurrencyService().set_active(db, code, is_active == "1", user, request=request)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Currency not found")  # noqa: B904
    await db.commit()
    return _currencies_redirect(show if show in _CURRENCY_FILTERS else "all", q)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------


def mask_smtp_host(host: str) -> str:
    """Mask SMTP hostname, keeping first char and domain parts visible."""
    parts = host.split(".")
    if len(parts) <= 1:
        return host[0] + "*" * (len(host) - 1) if host else host
    first = parts[0]
    masked_first = first[0] + "*" * (len(first) - 1) if first else first
    return ".".join([masked_first, *parts[1:]])


def mask_smtp_user(user: str) -> str:
    """Mask SMTP username, showing first 4 and last 3 chars."""
    if len(user) <= 7:
        return user[:1] + "*" * (len(user) - 1)
    return user[:4] + "*" * (len(user) - 7) + user[-3:]


@router.get("/admin/email/", response_class=HTMLResponse)
async def admin_email(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
) -> Response:
    """Render the admin email configuration and test page."""
    settings = get_settings()

    smtp_configured = settings.smtp_host != "localhost" and bool(settings.smtp_user)

    smtp_info = {
        "host": mask_smtp_host(settings.smtp_host) if smtp_configured else settings.smtp_host,
        "port": settings.smtp_port,
        "user": mask_smtp_user(settings.smtp_user) if smtp_configured else "",
        "from": settings.smtp_from,
        "tls": settings.smtp_tls,
        "configured": smtp_configured,
    }

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/email.html",
        context={
            "user": user,
            "active_page": "admin",
            "smtp": smtp_info,
        },
    )


# ---------------------------------------------------------------------------
# Metadata Presets
# ---------------------------------------------------------------------------


@router.get("/admin/metadata-presets/", response_class=HTMLResponse)
async def admin_metadata_presets(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the admin metadata presets page."""
    from specivo.schemas.metadata_schema import MetadataPresetOut
    from specivo.services.metadata_preset_service import MetadataPresetService

    svc = MetadataPresetService()
    presets = await svc.list_presets(db)
    presets_data = [MetadataPresetOut.model_validate(p).model_dump(mode="json") for p in presets]

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/metadata_presets.html",
        context={
            "user": user,
            "active_page": "admin",
            "presets_data": presets_data,
        },
    )


# ---------------------------------------------------------------------------
# Account helpers (the audit log page itself is in ``admin_audit``)
# ---------------------------------------------------------------------------


def user_activity_link(target: User) -> str:
    """The dashboard's activity feed narrowed to one account (agents' feed for a service account)."""
    who = "agents" if target.is_service_account else "all"
    return prefixed("/?" + urlencode({"who": who, "actor": target.login}) + "#sp-dash-activity")


def _timestamp_title(at: datetime, viewer: User) -> str:
    """Full time of *at* in the viewer's timezone, with the zone name and the UTC time."""
    zone = viewer_zone(viewer)
    local = at.astimezone(zone)
    utc = at.astimezone(ZoneInfo("UTC"))
    return f"{local:%Y-%m-%d %H:%M:%S} {zone.key} ({utc:%H:%M:%S} UTC)"
