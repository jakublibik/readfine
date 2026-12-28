from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.scopes import SCOPE_API
from app.auth.security import decode_access_token, hash_token
from app.database import get_db
from app.models.user import User
from app.models.auth import ApiToken
from app.services.user import LAST_ACTIVE_RESOLUTION, touch_last_active
from app.utils.datetime_format import current_viewer_tz
from app.utils.formats import current_viewer_format
from app.utils.request_context import current_viewer_is_admin, current_viewer_ai_error

bearer_scheme = HTTPBearer(auto_error=False)


async def _get_user_by_id(user_id: int, db: AsyncSession) -> User | None:
    result = await db.execute(
        select(User)
        .options(selectinload(User.settings))
        .where(User.id == user_id, User.is_active == True)
    )
    user = result.scalar_one_or_none()
    if user is not None:
        # Carry the viewer's timezone for server-side date formatting.
        tz = user.settings.timezone if user.settings else None
        current_viewer_tz.set(tz or "UTC")
        # Carry the viewer's number/date format profile.
        fmt = user.settings.format_profile if user.settings else None
        current_viewer_format.set(fmt or "iso")
        # Carry admin status for template-level cross-navigation links.
        current_viewer_is_admin.set(user.role == "admin")
        # Carry unresolved-AI-error status for the nav badge.
        current_viewer_ai_error.set(bool(user.settings and user.settings.last_ai_error))
    return user


async def lookup_api_token(
    raw_token: str, db: AsyncSession
) -> tuple[ApiToken, User] | None:
    """Find a live API token and its active owner. Writes nothing.

    Kept apart from record_token_use so a caller can turn a token down (wrong
    scope, MCP switched off) without the refused request counting as use: a
    last_used_at bump is activity and would wake a paused account.
    """
    result = await db.execute(
        select(ApiToken).where(
            ApiToken.token_hash == hash_token(raw_token),
            ApiToken.revoked_at == None,
        )
    )
    api_token = result.scalar_one_or_none()
    if api_token is None:
        return None
    user = await _get_user_by_id(api_token.user_id, db)
    if user is None:
        return None
    return api_token, user


async def record_token_use(api_token: ApiToken, db: AsyncSession) -> None:
    """Stamp last_used_at for a token whose request was accepted.

    Hourly, like touch_last_active: a polling sync client would otherwise write and
    commit on every request. The settings page shows the date and dormancy counts
    days, and the first use after a gap is still written.
    """
    now = datetime.now(timezone.utc)
    if not api_token.last_used_at or api_token.last_used_at < now - LAST_ACTIVE_RESOLUTION:
        api_token.last_used_at = now
        await db.commit()


async def _auth_by_bearer(
    credentials: HTTPAuthorizationCredentials | None, db: AsyncSession
) -> User | None:
    """Resolve a user from a Bearer credential: JWT first, then a hashed API token.

    Returns None when there is no credential or it doesn't resolve to an active
    user. A live token without the api scope (an MCP token) raises 403 and is not
    recorded as used. Used by the API dependency only; the web takes a session and
    nothing else (see get_current_user).
    """
    if not credentials:
        return None
    token = credentials.credentials

    # Try JWT first
    payload = decode_access_token(token)
    if payload:
        user = await _get_user_by_id(int(payload["sub"]), db)
        if user and payload.get("tv", 0) == user.session_token_version:
            # A client signed in with a password has no API token whose last use
            # would count as activity, so it would fall dormant while syncing.
            await touch_last_active(user, db)
            return user

    # Then API token (hashed lookup)
    found = await lookup_api_token(token, db)
    if found is None:
        return None
    api_token, user = found
    if SCOPE_API not in api_token.scopes:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This token is not valid for the REST API")
    await record_token_use(api_token, db)
    return user


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Session-only auth for the web app. Bearer credentials are not accepted.

    The web used to fall back to the Bearer branch, which made an API token (meant
    for a feed client or a script) a full web session: the admin panel, minting more
    tokens. CSRF was no obstacle, since any GET hands out the cookie. Nothing in the
    frontend sends a Bearer header, so the API keeps its own dependency below.
    """
    user_id = request.session.get("user_id")
    if user_id:
        user = await _get_user_by_id(user_id, db)
        if user and request.session.get("tv", 0) == user.session_token_version:
            return user
        # A dead session (stale "tv" after a password change, a deleted account,
        # another instance's cookie on the same host) must not survive the 401:
        # /login only checks that user_id is set and would send it back to /app.
        request.session.clear()

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")


async def get_api_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Bearer-only auth for API endpoints. Session cookies are not accepted."""
    user = await _auth_by_bearer(credentials, db)
    if user is not None:
        return user

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")


async def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin required")
    return user


async def require_ai_enabled(db: AsyncSession = Depends(get_db)) -> None:
    from app.services.ai_jobs import ai_enabled_globally
    if not await ai_enabled_globally(db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="AI features are disabled by the administrator")
