"""Users API — user autocomplete for @mention UI, user preferences."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import ACTIVITY_PER_PAGE_KEY, ACTIVITY_PER_PAGE_OPTIONS
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import ValidationError
from specivo.core.rate_limit import rate_limit
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.reaction import UserAutocompleteOut
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.user_listing import visible_users_clause
from specivo.services.user_preferences import set_preference_key
from specivo.services.version_service import VERSION_SORT_OPTIONS, VERSION_SORT_PREFERENCE

router = APIRouter(tags=["users"])


@router.get(
    "/users/autocomplete/",
    response_model=list[UserAutocompleteOut],
)
async def user_autocomplete(
    q: str = Query(min_length=1, max_length=100, description="Search prefix for login or display_name"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[UserAutocompleteOut]:
    """Search users by login or display name for @mention and member pickers.

    Limited to the users the caller may list (``visible_users_clause``): a
    caller whose roles all have ``users_visibility =
    'members_of_visible_projects'`` finds only themselves and members of the
    projects they can reach.
    """
    pattern = f"%{q}%"
    stmt = (
        select(User)
        .where(
            User.status == "active",
            real_users_clause(),
            or_(
                User.login.ilike(pattern),
                User.display_name.ilike(pattern),
            ),
        )
        .order_by(User.login)
        .limit(20)
    )
    visible = await visible_users_clause(db, current_user)
    if visible is not None:
        stmt = stmt.where(visible)
    result = await db.execute(stmt)
    users = list(result.scalars().all())
    return [
        UserAutocompleteOut(
            id=u.id,
            login=u.login,
            display_name=u.display_name,
            avatar_url=u.avatar_url,
        )
        for u in users
    ]


@router.patch(
    "/users/me/preferences/activity-per-page/",
    tags=["preferences"],
)
async def update_activity_per_page(
    per_page: int = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
    _rl: None = Depends(rate_limit("preference_update", max_requests=30, window_seconds=60)),
) -> dict:
    """Save the user's activity items-per-page preference."""
    if per_page not in ACTIVITY_PER_PAGE_OPTIONS:
        raise ValidationError(f"Invalid per_page. Allowed: {ACTIVITY_PER_PAGE_OPTIONS}")
    await set_preference_key(db, current_user, ACTIVITY_PER_PAGE_KEY, per_page)
    return {ACTIVITY_PER_PAGE_KEY: per_page}


@router.patch(
    "/users/me/preferences/version-sort/",
    tags=["preferences"],
)
async def update_version_sort(
    sort: str = Query(..., description="'<field>:<direction>', e.g. 'due:asc' or 'version:desc'"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
    _rl: None = Depends(rate_limit("preference_update", max_requests=30, window_seconds=60)),
) -> dict:
    """Save how the user sorts version lists (roadmap and project versions)."""
    if sort not in VERSION_SORT_OPTIONS:
        raise ValidationError(f"Invalid sort. Allowed: {list(VERSION_SORT_OPTIONS)}")
    await set_preference_key(db, current_user, VERSION_SORT_PREFERENCE, sort)
    return {VERSION_SORT_PREFERENCE: sort}
