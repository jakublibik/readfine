"""Web routes for the admin panel."""
import asyncio
import json
import logging
from collections import Counter
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import require_admin
from app.auth.scopes import MCP_ACCESS_VALUES
from app.config import settings as app_config
from app.database import get_db
from app.fetcher import host_throttle
from app.fetcher.failure import has_failure_trail
from app.fetcher.interval import auto_interval_min
from app.fetcher.scrape import check_selector
from app.fetcher.scheduler import compute_next_fetch_at
from app.models.feed import Feed
from app.models.user import User
from app.services.host_rate_limit_service import flush as flush_host_rate_limits
from app.services.admin_service import (
    clear_feed_error,
    count_active_readers,
    create_invitation,
    delete_feed,
    delete_user,
    get_app_settings,
    get_dashboard_stats,
    get_feed,
    group_feeds_by_host,
    is_active_account,
    list_audit_logs,
    list_feeds_with_stats,
    list_fetch_logs,
    list_invitations,
    list_users,
    log_audit,
    revoke_invitation,
    toggle_feed_pause,
    toggle_user_active,
    update_app_settings,
    update_feed_admin,
    USERS_FILTERS,
)
from app.services import traffic_service
from app.services.feed import change_feed_url
from app.utils.crypto import encrypt
from app.utils.datetime_format import format_until
from app.utils.parsing import clamp, safe_int
from app.services.dormancy_service import (
    DORMANT_MAX_DAYS, DORMANT_MIN_DAYS, dormant_feeds_sql, policy_from_settings,
)
from app.utils.smtp import send_email
from app.utils.url_validator import redact_url

logger = logging.getLogger(__name__)

from app.templating import (
    landing_template_exists,
    set_ai_enabled,
    set_feedback_available,
    templates,
)

router = APIRouter(prefix="/admin", tags=["admin"])


def _quantize15(val: int | None, default: int) -> int:
    """Round val to the nearest multiple of 15, clamped to [15, 1440]."""
    v = val if val is not None else default
    return max(15, min(1440, round(v / 15) * 15))


# ── Dashboard ─────────────────────────────────────────────────────────────────

@router.get("", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stats = await get_dashboard_stats(db)
    traffic_views_7d = (
        await traffic_service.get_recent_views(db, days=7)
        if traffic_service.get_enabled()
        else None
    )
    return templates.TemplateResponse(request, "admin/dashboard.html", {
        "stats": stats,
        "traffic_views_7d": traffic_views_7d,
    })


@router.get("/traffic", response_class=HTMLResponse)
async def admin_traffic(
    request: Request,
    days: int | None = None,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    # Not a 404 when the flag is off: the nav item is hidden but the URL stays in
    # browser history, and an empty state saying where to switch it on beats a
    # page that claims not to exist.
    # Telling one visitor from another needs the real client address. With no proxy
    # trusted, anything in front of the app (the Docker setup's own nginx included)
    # hands us its address for everyone and the count collapses to one, which looks
    # like a measured number rather than a misconfiguration. Views and bots are
    # unaffected, so the page is still worth showing, with the warning on it.
    client_ip_unreliable = (
        app_config.trusted_proxy_count == 0 and not app_config.trust_cloudflare
    )
    if not traffic_service.get_enabled():
        return templates.TemplateResponse(request, "admin/traffic.html", {
            "traffic": None,
            "client_ip_unreliable": client_ip_unreliable,
        })
    window = clamp(days, 7, 365, 30)
    data = await traffic_service.get_traffic_overview(db, days=window)
    # The funnel ends in a completed registration, so with registration closed every
    # row of it would read zero and look like a measurement fault.
    from app.services.app_settings_cache import get_registration_enabled
    registration_open = await get_registration_enabled(db)
    return templates.TemplateResponse(request, "admin/traffic.html", {
        "traffic": data,
        "show_funnel": registration_open,
        # "/" answers 200 only when registration is open and the operator's own
        # landing.html is there. Otherwise it redirects to sign-in and is never
        # counted, so the funnel has to start a step later instead of dividing by a
        # landing figure that is structurally zero.
        "landing_counted": registration_open and landing_template_exists(),
        "client_ip_unreliable": client_ip_unreliable,
    })


@router.get("/scoring-eval", response_class=HTMLResponse)
async def admin_scoring_eval(
    request: Request,
    days: int | None = None,
    user_id: str | None = None,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    from app.services.ai_eval_service import get_scoring_eval
    window = clamp(days, 7, 365, 90)
    eval_data = await get_scoring_eval(db, days=window, user_id=safe_int(user_id))
    return templates.TemplateResponse(request, "admin/scoring_eval.html", {
        "eval": eval_data,
    })


# ── Users ─────────────────────────────────────────────────────────────────────

# The users filter lives in the session, not a cookie of its own: the page renders
# with it straight away, and the toggle and delete buttons keep it without carrying it.
USERS_FILTER_SESSION_KEY = "admin_users_filter"


async def _users_ctx(db: AsyncSession, request: Request, user: User) -> dict:
    """The users table and the counts in its heading, which a toggle or a delete
    refreshes along with it."""
    now = datetime.now(timezone.utc)
    all_users = await list_users(db)
    active_rows = [item for item in all_users if is_active_account(item, now)]
    users_filter = request.session.get(USERS_FILTER_SESSION_KEY)
    if users_filter not in USERS_FILTERS:
        users_filter = "all"
    active = await count_active_readers(db, now)
    return {
        "users": active_rows if users_filter == "active" else all_users,
        "users_filter": users_filter,
        "total_count": len(all_users),
        "active_count": len(active_rows),
        "dormant_count": sum(1 for item in all_users if item["dormant"]),
        "current_user": user,
        "active_7d": active[7],
    }


@router.get("/users", response_class=HTMLResponse)
async def admin_users(
    request: Request,
    filter: str | None = Query(None),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if filter in USERS_FILTERS:
        request.session[USERS_FILTER_SESSION_KEY] = filter
    return templates.TemplateResponse(
        request, "admin/users.html", await _users_ctx(db, request, user),
    )


@router.post("/users/{user_id}/activate", response_class=HTMLResponse)
async def admin_toggle_active(
    user_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    target = await toggle_user_active(db, user_id, admin_id=user.id)
    if target:
        action = "user_activate" if target.is_active else "user_deactivate"
        await log_audit(db, user.id, action, target_type="user", target_id=target.id)
    return templates.TemplateResponse(
        request, "admin/partials/users_table.html", await _users_ctx(db, request, user),
    )


@router.delete("/users/{user_id}", response_class=HTMLResponse)
async def admin_delete_user(
    user_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    deleted = await delete_user(db, user_id, admin_id=user.id)
    if deleted:
        await log_audit(db, user.id, "user_delete", target_type="user", target_id=user_id)
    return templates.TemplateResponse(
        request, "admin/partials/users_table.html", await _users_ctx(db, request, user),
    )


# ── App Settings ──────────────────────────────────────────────────────────────

def _dormant_days(raw: str | None, current: int | None) -> int | None:
    """Empty = off. Below the minimum is raised to it (the field says so); anything
    unparseable keeps what was there."""
    if raw is None or not raw.strip():
        return None
    days = safe_int(raw)
    if days is None:
        return current
    return max(DORMANT_MIN_DAYS, min(days, DORMANT_MAX_DAYS))


@router.get("/settings", response_class=HTMLResponse)
async def admin_settings(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    s = await get_app_settings(db)
    legal_configured = bool(s.legal_operator_name and s.legal_contact_email and s.legal_jurisdiction)
    return templates.TemplateResponse(request, "admin/settings.html", {
        "s": s,
        "saved": False,
        "error": None,
        "legal_configured": legal_configured,
        "public_url_set": bool(app_config.public_url),
    })


@router.post("/settings", response_class=HTMLResponse)
async def admin_settings_save(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    form = await request.form()
    s = await get_app_settings(db)

    smtp_password_plain = form.get("smtp_password", "").strip()

    # Retention horizon: presets only (max 120 keeps the T1 < T2 invariant; T2 = 180).
    # Fall back to the current value on an out-of-range / tampered POST.
    _purge_days = safe_int(form.get("default_purge_after_days"))
    if _purge_days not in (30, 60, 90, 120):
        _purge_days = s.default_purge_after_days or 60

    data = {
        "registration_enabled": form.get("registration_enabled") == "true",
        "default_fetch_interval_min": _quantize15(safe_int(form.get("default_fetch_interval_min")), 60),
        "min_fetch_interval_min": _quantize15(safe_int(form.get("min_fetch_interval_min")), 15),
        # Cap for the adaptive interval; never below the minimum (else the read-time clamp inverts).
        "max_fetch_interval_min": max(
            _quantize15(safe_int(form.get("max_fetch_interval_min")), 360),
            _quantize15(safe_int(form.get("min_fetch_interval_min")), 15),
        ),
        "max_feeds_per_user": clamp(safe_int(form.get("max_feeds_per_user")), 1, 9999, 200),
        "dormant_after_days": _dormant_days(form.get("dormant_after_days"), s.dormant_after_days),
        # The checkbox is only on the page with SMTP set up; without it keep the
        # stored value rather than read the missing box as "off".
        "dormant_warning_enabled": (
            form.get("dormant_warning_enabled") == "true" if s.smtp_host
            else s.dormant_warning_enabled
        ),
        "default_purge_after_days": _purge_days,
        "smtp_host": form.get("smtp_host", "").strip() or None,
        "smtp_port": clamp(safe_int(form.get("smtp_port")), 1, 65535, 587),
        "smtp_user": form.get("smtp_user", "").strip() or None,
        "smtp_from_email": form.get("smtp_from_email", "").strip() or None,
        "smtp_use_tls": form.get("smtp_use_tls") == "true",
        "ai_enabled": form.get("ai_enabled") == "true",
        "feedback_enabled": form.get("feedback_enabled") == "true",
        "briefing_extra_recipients_enabled": form.get("briefing_extra_recipients_enabled") == "true",
        "traffic_stats_enabled": form.get("traffic_stats_enabled") == "true",
        # A value off the list (a tampered POST) keeps what was there.
        "mcp_access": (
            form.get("mcp_access") if form.get("mcp_access") in MCP_ACCESS_VALUES
            else s.mcp_access
        ),
        "legal_operator_name": form.get("legal_operator_name", "").strip() or None,
        "legal_contact_email": form.get("legal_contact_email", "").strip() or None,
        "legal_jurisdiction": form.get("legal_jurisdiction", "").strip() or None,
    }
    if (
        data["legal_operator_name"] != s.legal_operator_name
        or data["legal_contact_email"] != s.legal_contact_email
        or data["legal_jurisdiction"] != s.legal_jurisdiction
    ):
        data["legal_last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # Only update SMTP password if a new value was provided
    if smtp_password_plain:
        data["smtp_password_encrypted"] = encrypt(smtp_password_plain)

    try:
        s = await update_app_settings(db, data)
        set_ai_enabled(s.ai_enabled)
        set_feedback_available(bool(s.feedback_enabled and s.smtp_host and s.smtp_from_email))
        # update_app_settings only invalidates the registration cache, so without this
        # the toggle would look broken: counting wouldn't start until the next restart.
        # Switching it off also empties the process; the service owns that.
        await traffic_service.apply_enabled(db, s.traffic_stats_enabled)
        await log_audit(db, user.id, "app_settings_update", target_type="app_settings", target_id=1)
        legal_configured = bool(s.legal_operator_name and s.legal_contact_email and s.legal_jurisdiction)
        return templates.TemplateResponse(request, "admin/settings.html", {
            "s": s,
            "saved": True,
            "error": None,
            "legal_configured": legal_configured,
            "public_url_set": bool(app_config.public_url),
        })
    except Exception as e:
        logger.error("Failed to save app settings: %s", e)
        s = await get_app_settings(db)
        legal_configured = bool(s.legal_operator_name and s.legal_contact_email and s.legal_jurisdiction)
        return templates.TemplateResponse(request, "admin/settings.html", {
            "s": s,
            "saved": False,
            "error": "Failed to save settings.",
            "legal_configured": legal_configured,
            "public_url_set": bool(app_config.public_url),
        }, status_code=500)


# ── SMTP test ─────────────────────────────────────────────────────────────────

@router.post("/settings/test-smtp", response_class=HTMLResponse)
async def admin_test_smtp(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    form = await request.form()
    saved = await get_app_settings(db)

    # Build a temporary settings object from form values;
    # fall back to saved values for anything not in the form.
    s = SimpleNamespace(
        smtp_host=form.get("smtp_host", "").strip() or saved.smtp_host,
        smtp_port=safe_int(form.get("smtp_port"), saved.smtp_port or 587),
        smtp_user=form.get("smtp_user", "").strip() or saved.smtp_user,
        smtp_from_email=form.get("smtp_from_email", "").strip() or saved.smtp_from_email,
        smtp_use_tls=form.get("smtp_use_tls") == "true",
        # Use new password if provided, otherwise keep saved encrypted password
        smtp_password_encrypted=(
            encrypt(form["smtp_password"].strip())
            if form.get("smtp_password", "").strip()
            else saved.smtp_password_encrypted
        ),
    )

    try:
        await asyncio.to_thread(
            send_email, s, user.email,
            "Readfine SMTP test",
            f"This is a test email sent from Readfine admin panel to {user.email}.",
        )
        from html import escape
        return HTMLResponse(
            '<span class="text-green-600">Test email sent to ' + escape(user.email) + ".</span>"
        )
    except ValueError as e:
        logger.warning("SMTP test – not configured: %s", e)
        return HTMLResponse('<span class="text-red-600">SMTP not configured (missing host or from address).</span>')
    except Exception as e:
        logger.error("SMTP test failed: %s", e)
        from html import escape
        detail = escape(f"{type(e).__name__}: {e}".strip().rstrip(":").strip())
        return HTMLResponse(
            '<span class="text-red-600">Failed to send test email: ' + detail + "</span>"
        )


# ── Invitations ───────────────────────────────────────────────────────────────

@router.get("/invitations", response_class=HTMLResponse)
async def admin_invitations(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    invitations = await list_invitations(db)
    return templates.TemplateResponse(request, "admin/invitations.html", {
        "invitations": invitations,
        "base_url": str(request.base_url).rstrip("/"),
    })


@router.post("/invitations", response_class=HTMLResponse)
async def admin_create_invitation(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    form = await request.form()
    email = form.get("email", "").strip() or None
    expires_str = form.get("expires_at", "").strip()
    expires_at = None
    if expires_str:
        try:
            # Set to end of selected day (23:59:59 UTC) so the invitation stays valid all day
            expires_at = datetime.fromisoformat(expires_str).replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
        except ValueError:
            pass

    inv = await create_invitation(db, admin_id=user.id, email=email, expires_at=expires_at)
    await log_audit(db, user.id, "invitation_create", target_type="invitation", target_id=inv.id,
                    detail={"email": email})
    invitations = await list_invitations(db)
    return templates.TemplateResponse(request, "admin/partials/invitations_table.html", {
        "invitations": invitations,
        "base_url": str(request.base_url).rstrip("/"),
    })


@router.delete("/invitations/{invitation_id}", response_class=HTMLResponse)
async def admin_revoke_invitation(
    invitation_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    inv = await revoke_invitation(db, invitation_id)
    if inv:
        await log_audit(db, user.id, "invitation_revoke", target_type="invitation", target_id=invitation_id)
    invitations = await list_invitations(db)
    return templates.TemplateResponse(request, "admin/partials/invitations_table.html", {
        "invitations": invitations,
        "base_url": str(request.base_url).rstrip("/"),
    })


# ── Feeds ─────────────────────────────────────────────────────────────────────

def _norm_group(group: str | None) -> str:
    return "host" if group == "host" else "az"


async def _feeds_context(db, group: str = "az") -> dict:
    """Feeds list annotated for the admin table: predicted next fetch for errored
    feeds (mirrors settings) and the effective default interval for feeds without a
    per-feed override. When ``group == "host"`` the rows are also grouped by fetch
    host for the admin table's grouped view."""
    feeds = await list_feeds_with_stats(db)
    s = await get_app_settings(db)
    default_interval = (s.default_fetch_interval_min or 60)
    min_interval = (s.min_fetch_interval_min or 15)
    max_interval = (s.max_fetch_interval_min or 360)
    now = datetime.now(timezone.utc)
    # Feeds with subscribers, none of them awake: the scheduler skips them.
    dormant_ids = set((await db.scalars(
        select(Feed.id).where(dormant_feeds_sql(policy_from_settings(s), now))
    )).all())
    for item in feeds:
        f = item["feed"]
        f.dormant = f.id in dormant_ids
        # Predicted next fetch for every scheduled feed (None for paused/disabled/no-subs),
        # shown under "Last fetch" as a relative hint.
        f.next_fetch_at = None if f.dormant else compute_next_fetch_at(
            f, default_interval_min=default_interval,
            min_interval_min=min_interval, max_interval_min=max_interval, now=now,
        )
        f.next_fetch_rel = format_until(f.next_fetch_at, now)
        # Whether the row's menu offers "Reset errors". Same predicate the POST handler
        # gates on, so the menu cannot offer an action that would then do nothing.
        f.has_failure_trail = has_failure_trail(f)
        # Effective Auto interval the scheduler would use (capped derived value, or the
        # uncapped default fallback), so the table matches behaviour, not the raw stored value.
        f.auto_interval_min = auto_interval_min(
            f.derived_interval_min, default_interval_min=default_interval,
            min_interval_min=min_interval, max_interval_min=max_interval,
        )
    group = _norm_group(group)
    by_status = Counter(item["feed"].status for item in feeds)
    return {
        "feeds": feeds,
        "feed_counts": [
            (n, label) for n, label in (
                (by_status["error"], "error"),
                (by_status["disabled"], "disabled"),
                (by_status["paused"], "paused"),
                (len(dormant_ids), "dormant"),
            ) if n
        ],
        "feed_groups": group_feeds_by_host(feeds) if group == "host" else None,
        "group_mode": group,
        "default_interval_min": max(default_interval, min_interval),
        "has_rate_limits": bool(host_throttle.all_spacing()),
    }


@router.get("/feeds", response_class=HTMLResponse)
async def admin_feeds(
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return templates.TemplateResponse(request, "admin/feeds.html", await _feeds_context(db, group))


@router.get("/feeds/table", response_class=HTMLResponse)
async def admin_feeds_table(
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Feeds table partial only — used by the A–Z / By-host view toggle."""
    return templates.TemplateResponse(
        request, "admin/partials/feeds_table.html", await _feeds_context(db, group)
    )


# ── Learned per-host rate-limit spacing ───────────────────────────────────────

@router.get("/rate-limits", response_class=HTMLResponse)
async def admin_rate_limits(
    request: Request,
    user: User = Depends(require_admin),
):
    return templates.TemplateResponse(
        request, "admin/partials/rate_limits_modal.html",
        {"spacings": host_throttle.all_spacing(), "now": datetime.now(timezone.utc)},
    )


@router.post("/rate-limits/{host}/clear", response_class=HTMLResponse)
async def admin_clear_rate_limit(
    host: str,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if host_throttle.clear_spacing(host):
        await flush_host_rate_limits(db)
        await log_audit(db, user.id, "rate_limit_clear", target_type="host", detail={"host": host})
    return templates.TemplateResponse(
        request, "admin/partials/rate_limits_modal.html",
        {"spacings": host_throttle.all_spacing(), "now": datetime.now(timezone.utc)},
    )


# ── Feed actions ──────────────────────────────────────────────────────────────

async def _feeds_response(request: Request, db, user, group: str = "az") -> HTMLResponse:
    return templates.TemplateResponse(
        request, "admin/partials/feeds_table.html", await _feeds_context(db, group)
    )


@router.post("/feeds/{feed_id}/pause", response_class=HTMLResponse)
async def admin_toggle_feed_pause(
    feed_id: int,
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    feed = await toggle_feed_pause(db, feed_id)
    if feed:
        await log_audit(db, user.id, "feed_pause_toggle", target_type="feed", target_id=feed_id,
                        detail={"status": feed.status})
    return await _feeds_response(request, db, user, group)


@router.post("/feeds/{feed_id}/clear-error", response_class=HTMLResponse)
async def admin_clear_feed_error(
    feed_id: int,
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    cleared = await clear_feed_error(db, feed_id)
    if cleared:
        await log_audit(db, user.id, "feed_clear_error", target_type="feed", target_id=feed_id)
    return await _feeds_response(request, db, user, group)


@router.delete("/feeds/{feed_id}", response_class=HTMLResponse)
async def admin_delete_feed(
    feed_id: int,
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    deleted = await delete_feed(db, feed_id)
    if deleted:
        await log_audit(db, user.id, "feed_delete", target_type="feed", target_id=feed_id)
    return await _feeds_response(request, db, user, group)


@router.get("/feeds/{feed_id}/edit", response_class=HTMLResponse)
async def admin_feed_edit_form(
    feed_id: int,
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Feed-edit form for the admin modal — feed-wide fields only."""
    return await _feed_edit_form_response(request, db, feed_id, group)


async def _feed_edit_form_response(
    request: Request,
    db: AsyncSession,
    feed_id: int,
    group: str,
    *,
    url_error: str | None = None,
    selector_error: str | None = None,
) -> HTMLResponse:
    """Render the admin feed-edit form. Also the POST's error path, which redraws the
    form inside the open modal instead of swapping in the feeds table."""
    feed = await get_feed(db, feed_id)
    if not feed:
        return HTMLResponse("<p class='text-red-500 p-4'>Feed not found.</p>", status_code=404)
    s = await get_app_settings(db)
    default_interval = (s.default_fetch_interval_min or 60)
    min_interval = (s.min_fetch_interval_min or 15)
    max_interval = (s.max_fetch_interval_min or 360)
    return templates.TemplateResponse(request, "admin/partials/feed_edit_form.html", {
        "feed": feed,
        "group_mode": _norm_group(group),
        "default_interval_min": default_interval,
        # Effective Auto interval shown as the "Auto (~N min)" hint.
        "auto_interval_min": auto_interval_min(
            feed.derived_interval_min, default_interval_min=default_interval,
            min_interval_min=min_interval, max_interval_min=max_interval,
        ),
        "url_error": url_error,
        "selector_error": selector_error,
    })


def _back_into_modal(resp: HTMLResponse) -> HTMLResponse:
    """The form posts into the feeds table; a redrawn form has to go back into the
    modal it came from instead, or it would replace the table with itself."""
    resp.headers["HX-Retarget"] = "#feed-edit-content"
    resp.headers["HX-Reswap"] = "innerHTML"
    return resp


@router.post("/feeds/{feed_id}/edit", response_class=HTMLResponse)
async def admin_feed_update(
    feed_id: int,
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    form = await request.form()

    # Checked before the address, which saves on its own, so a bad selector leaves the
    # whole form unsaved.
    selector = (form.get("article_links_selector") or "").strip()
    if selector:
        try:
            check_selector(selector)
        except ValueError as exc:
            return _back_into_modal(await _feed_edit_form_response(
                request, db, feed_id, group, selector_error=str(exc),
            ))

    # The address before anything else: it fetches, and a rejected one has to come back
    # as a message on the field rather than as a silently unchanged feed. Blank means
    # "keep it" — the form never carries the current address, which can hold a token.
    new_url = (form.get("feed_url") or "").strip()
    if new_url:
        feed = await get_feed(db, feed_id)
        if not feed:
            return HTMLResponse("<p class='text-red-500 p-4'>Feed not found.</p>", status_code=404)
        old_url = feed.feed_url
        try:
            changed = await change_feed_url(
                db, feed, new_url, verify=form.get("skip_verify") != "1",
            )
        except ValueError as exc:
            await db.rollback()
            return _back_into_modal(await _feed_edit_form_response(
                request, db, feed_id, group, url_error=str(exc),
            ))
        if changed:
            await log_audit(
                db, user.id, "feed_url_change", target_type="feed", target_id=feed_id,
                detail={"from": redact_url(old_url), "to": redact_url(feed.feed_url),
                        "subscribers": feed.subscriber_count},
            )

    interval_raw = safe_int(form.get("fetch_interval_min"))
    fetch_interval_min = _quantize15(interval_raw, 60) if interval_raw else None
    feed = await update_feed_admin(
        db, feed_id,
        title=form.get("title", ""),
        fetch_interval_min=fetch_interval_min,
        status=form.get("status", ""),
        article_links_selector=form.get("article_links_selector"),
    )
    if not feed:
        return HTMLResponse("<p class='text-red-500 p-4'>Feed not found.</p>", status_code=404)
    await log_audit(db, user.id, "feed_edit", target_type="feed", target_id=feed_id,
                    detail={"title": feed.title, "status": feed.status,
                            "fetch_interval_min": feed.fetch_interval_min})
    resp = await _feeds_response(request, db, user, group)
    # Close the edit modal once the table has been re-rendered.
    resp.headers["HX-Trigger"] = json.dumps({"feedEditDone": True})
    return resp


@router.post("/feeds/{feed_id}/force-fetch", response_class=HTMLResponse)
async def admin_force_fetch(
    feed_id: int,
    request: Request,
    group: str = Query("az"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    feed = await get_feed(db, feed_id)
    if feed:
        from app.fetcher.rss import cooldown_until
        from app.utils.url_validator import format_retry_in
        now = datetime.now(timezone.utc)
        cd = cooldown_until(feed, now)
        if cd is not None:
            # Known rate-limit window — don't hammer into another 429; the admin
            # button is no override, so surface the wait instead of fetching.
            resp = await _feeds_response(request, db, user, group)
            resp.headers["HX-Trigger"] = json.dumps({"showToast": {
                "msg": f"Rate-limited — try again in {format_retry_in(cd, now)}.",
                "type": "warning",
            }})
            return resp
        # Read the admin id before fetching: a failing fetch rolls back inside
        # fetch_feed, which expires every ORM object in this session (user, feed).
        # Touching user.id afterwards would then trigger a sync lazy-load on the
        # async engine and raise MissingGreenlet.
        admin_id = user.id
        if feed.feed_type == "scrape":
            from app.fetcher.scrape import fetch_scrape_feed
            await fetch_scrape_feed(feed, db)
        else:
            from app.fetcher.rss import fetch_feed
            await fetch_feed(feed, db)
        # fetch_feed writes the feed's status/last_error via a Core UPDATE and may
        # have rolled back (expiring the ORM object), so reload the row to read its
        # true post-fetch state safely in async context.
        await db.refresh(feed)
        await log_audit(db, admin_id, "feed_force_fetch", target_type="feed", target_id=feed_id)
        # A live 429 during the fetch just armed a cooldown but stored the raw
        # httpx error — surface the timed message (only on failure).
        now2 = datetime.now(timezone.utc)
        cd2 = cooldown_until(feed, now2)
        if feed.last_error and cd2 is not None:
            resp = await _feeds_response(request, db, user, group)
            resp.headers["HX-Trigger"] = json.dumps({"showToast": {
                "msg": f"Rate-limited — try again in {format_retry_in(cd2, now2)}.",
                "type": "warning",
            }})
            return resp
    return await _feeds_response(request, db, user, group)


# ── Fetch logs ────────────────────────────────────────────────────────────────

@router.get("/fetch-logs", response_class=HTMLResponse)
async def admin_fetch_logs(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    logs = await list_fetch_logs(db)
    return templates.TemplateResponse(request, "admin/fetch_logs.html", {"logs": logs})


# ── Audit log ─────────────────────────────────────────────────────────────────

@router.get("/audit-log", response_class=HTMLResponse)
async def admin_audit_log(
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    logs = await list_audit_logs(db)
    return templates.TemplateResponse(request, "admin/audit_log.html", {"logs": logs})
