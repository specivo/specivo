"""A pause between two runs of the same thing, kept in Redis."""

from __future__ import annotations

from redis.exceptions import RedisError

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _


async def claim(key: str, seconds: int) -> int | None:
    """Take *key* for *seconds*: None when it was free, else how many seconds it is still taken.

    Without Redis it counts as free: a pause saves work, it guards nothing.
    """
    from specivo.core.redis import get_redis

    try:
        redis = await get_redis()
        if await redis.set(key, "1", nx=True, ex=seconds):
            return None
        left = await redis.ttl(key)
    except RedisError:
        return None
    return left if isinstance(left, int) and left > 0 else seconds


async def require(key: str, seconds: int, message: str | None = None) -> None:
    """:func:`claim`, or 429 ``rate_limited`` with ``Retry-After``."""
    left = await claim(key, seconds)
    if left is not None:
        raise AppError(
            code="rate_limited",
            message=message or _("This was started a short while ago; try again later"),
            status_code=429,
            headers={"Retry-After": str(left)},
        )


async def release(key: str) -> None:
    """Give *key* back early: what it was taken for did not start."""
    from specivo.core.redis import get_redis

    try:
        await (await get_redis()).delete(key)
    except RedisError:
        return
