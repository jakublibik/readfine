"""Web routes for API token management in settings."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.auth.scopes import (
    TOKEN_TYPE_LABELS, TOKEN_TYPES, is_mcp_type, mcp_allowed_for, token_type_of,
)
from app.auth.security import generate_token, hash_token
from app.config import settings as app_settings_config
from app.database import get_db
from app.models.auth import ApiToken
from app.models.user import User
from app.rate_limit import limiter
from app.services.admin_service import get_app_settings
from app.templating import templates

router = APIRouter(prefix="/settings", tags=["settings"])


async def _list_tokens(user_id: int, db: AsyncSession) -> list[ApiToken]:
    result = await db.execute(
        select(ApiToken)
        .where(ApiToken.user_id == user_id, ApiToken.revoked_at == None)
        .order_by(ApiToken.created_at.desc())
    )
    return list(result.scalars().all())


def _type_label(token: ApiToken) -> str:
    return TOKEN_TYPE_LABELS.get(token_type_of(token.scopes) or "", "Custom")


async def _page_context(user: User, db: AsyncSession, **extra) -> dict:
    s = await get_app_settings(db)
    return {
        "tokens": await _list_tokens(user.id, db),
        "token_type_label": _type_label,
        # MCP token types are offered only to those the admin switch lets use MCP.
        "mcp_allowed": mcp_allowed_for(s.mcp_access, user.role),
        **extra,
    }


@router.get("/tokens", response_class=HTMLResponse)
async def settings_tokens(
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return templates.TemplateResponse(
        request, "settings/tokens.html", await _page_context(user, db))


@router.post("/tokens", response_class=HTMLResponse)
@limiter.limit(app_settings_config.rate_limit_api_tokens)
async def settings_tokens_create(
    request: Request,
    name: str = Form(...),
    token_type: str = Form("api"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    name = name.strip()
    if not name:
        return templates.TemplateResponse(request, "settings/tokens.html", await _page_context(
            user, db, error="Token name cannot be empty."))
    if token_type not in TOKEN_TYPES:
        return templates.TemplateResponse(request, "settings/tokens.html", await _page_context(
            user, db, error="Unknown token type."))
    # Checked here too, not only by hiding the option: the form is easy to post by hand.
    if is_mcp_type(token_type):
        s = await get_app_settings(db)
        if not mcp_allowed_for(s.mcp_access, user.role):
            return templates.TemplateResponse(request, "settings/tokens.html", await _page_context(
                user, db, error="MCP is not available on this instance."))

    raw_token = generate_token()
    token_prefix = raw_token[:8]
    token_hash = hash_token(raw_token)

    db.add(ApiToken(
        user_id=user.id,
        name=name,
        token_hash=token_hash,
        token_prefix=token_prefix,
        scopes=list(TOKEN_TYPES[token_type]),
    ))
    await db.commit()

    return templates.TemplateResponse(request, "settings/tokens.html", await _page_context(
        user, db, new_token=raw_token, new_token_name=name,
        new_token_is_mcp=is_mcp_type(token_type)))


@router.post("/tokens/{token_id}/revoke", response_class=HTMLResponse)
async def settings_tokens_revoke(
    token_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_id == user.id)
    )
    token = result.scalar_one_or_none()
    if token and token.revoked_at is None:
        token.revoked_at = datetime.now(timezone.utc)
        await db.commit()

    return templates.TemplateResponse(request, "settings/partials/tokens_list.html", {
        "tokens": await _list_tokens(user.id, db),
        "token_type_label": _type_label,
    })
